"""Require verified Google profiles and explicit manual sign-in confirmation."""
from __future__ import annotations

import re
import sys
import time
from urllib.parse import urlsplit, urlencode


class GoogleSignInRequired(RuntimeError):
    pass


SIGNED_OUT_MARKERS = ("use your google account", "forgot email", "sign in to continue")
SIGNED_IN_MARKERS = ("manage your google account", "personal info", "welcome to your google account", "privacy & personalization")


def classify_google_page(url="", text="", has_account_control=None):
    host = (urlsplit(str(url or "")).hostname or "").casefold()
    body = str(text or "").casefold()
    if host == "accounts.google.com":
        return False
    if host not in {"myaccount.google.com", "www.google.com", "google.com", "gemini.google.com"}:
        return None
    if any(marker in body for marker in SIGNED_OUT_MARKERS):
        return False
    if has_account_control or any(marker in body for marker in SIGNED_IN_MARKERS):
        return True
    return None


def signin_banner(label, email=""):
    return "\n".join((
        "", "=" * 64,
        f"[signin] {label}: Google sign-in is NOT verified.",
        f"[signin] Sign in manually in this browser{f' as {email}' if email else ''}.",
        "[signin] The bot will never type your Google password.",
        "[signin] Press ENTER in this terminal after completing sign-in.",
        "[signin] Automation stays paused until ENTER and successful verification.",
        "=" * 64,
    ))


def _read_probe_state(driver, email=""):
    try:
        state = driver.execute_script(r"""
            const primary=Array.from(document.querySelectorAll(
                'a[aria-label*="Google Account"],button[aria-label*="Google Account"]'
            ));
            const controls=primary.length ? primary : Array.from(document.querySelectorAll(
                'a[aria-label*="Google Account"],button[aria-label*="Google Account"],'
                +'[data-email],[data-identifier]'
            ));
            return {text:document.body?.innerText||'',account:controls.length>0,
                accounts:controls.map(e=>[e.getAttribute('aria-label'),e.getAttribute('data-email'),
                    e.getAttribute('data-identifier')].filter(Boolean).join(' ')).join('\n')};
        """)
        if not isinstance(state, dict):
            return None
        signed = classify_google_page(driver.current_url or "", state.get("text", ""), state.get("account", False))
        if signed is not True or not email:
            return signed
        accounts = re.findall(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", str(state.get("accounts", "")), re.I)
        if not accounts:
            return None
        return email.strip().casefold() in {account.casefold() for account in accounts}
    except Exception:
        return None


def _open_tab(driver):
    try:
        driver.switch_to.new_window("tab")
        return driver.current_window_handle
    except Exception:
        return None


def _cleanup_probe(driver, original, probe_tab):
    if probe_tab is not None:
        try:
            driver.switch_to.window(probe_tab)
            driver.close()
        except Exception:
            pass
    if original is not None:
        try:
            driver.switch_to.window(original)
        except Exception:
            pass


def _is_interactive():
    return bool(sys.stdin is not None and sys.stdin.isatty())


def ensure_google_signed_in(driver, label, email="", *, interactive=None, probe=None,
                            wait_seconds=0, poll_seconds=1, enter_timeout=None,
                            auto_login=False, login_fn=None, sleep=time.sleep,
                            input_fn=None, max_manual_attempts=None):
    """Return True only after verification; manual recovery requires ENTER.

    Legacy timing/auto_login arguments never authorize credential entry or
    continuing after an unknown result.
    """
    check = probe or (lambda current: _read_probe_state(current, email))
    input_fn = input_fn or input
    original = driver.current_window_handle
    probe_tab = _open_tab(driver)
    if probe_tab is None:
        print(f"[signin] {label}: cannot open an isolated account-check tab; paused.")
        return False
    try:
        driver.get("https://accounts.google.com/" + ('?' + urlencode({'authuser': email}) if email else ''))
        sleep(1.0)
        state = check(driver)
        if probe is None:
            for _ in range(6):
                if state is not None:
                    break
                sleep(0.5)
                state = check(driver)
        if state is True:
            print(f"[signin] {label}: verified Google session{f' for {email}' if email else ''}.")
            return True
        if interactive is None:
            interactive = _is_interactive()
        print(signin_banner(label, email))
        if not interactive:
            return False
        attempts = 0
        while max_manual_attempts is None or attempts < max_manual_attempts:
            try:
                input_fn("[signin] Press ENTER after signing in: ")
            except (EOFError, OSError):
                return False
            attempts += 1
            sleep(0.5)
            driver.get("https://myaccount.google.com/" + ('?' + urlencode({'authuser': email}) if email else ''))
            sleep(1.0)
            if check(driver) is True:
                print(f"[signin] {label}: manual sign-in verified.")
                return True
            print(f"[signin] {label}: sign-in is still unverified. Finish it and press ENTER again.")
        return False
    finally:
        _cleanup_probe(driver, original, probe_tab)


def require_google_profile(driver, label, email="", *, headless=False, reopen=None,
                           interactive=None, probe=None, sleep=time.sleep, input_fn=None,
                           max_manual_attempts=None):
    """Return a signed-in driver, showing its persistent profile if necessary."""
    if driver is None:
        raise GoogleSignInRequired(f"{label}: a dedicated persistent Google browser is required.")
    if interactive is None:
        interactive = _is_interactive()
    options = dict(probe=probe, sleep=sleep, input_fn=input_fn,
                   max_manual_attempts=max_manual_attempts)
    if ensure_google_signed_in(driver, label, email, interactive=False, **options):
        return driver
    if not interactive:
        raise GoogleSignInRequired(f"{label}: sign-in required. Start in an interactive terminal to sign in and press ENTER.")
    current, finished = driver, False
    try:
        if headless:
            if reopen is None:
                raise GoogleSignInRequired(f"{label}: cannot show its profile for manual sign-in; start headed.")
            print(f"[signin] {label}: opening the SAME persistent profile visibly for manual sign-in.")
            current = reopen(current, False)
        first = True
        actual_check = probe or (lambda browser: _read_probe_state(browser, email))
        def require_enter(browser):
            nonlocal first
            if first:
                first = False
                return False
            return actual_check(browser)
        if not ensure_google_signed_in(current, label, email, interactive=True,
                **{**options, "probe": require_enter}):
            raise GoogleSignInRequired(f"{label}: manual sign-in was not verified; automation stopped.")
        if headless:
            current = reopen(current, True)
            if not ensure_google_signed_in(current, label, email, interactive=False, **options):
                raise GoogleSignInRequired(f"{label}: profile did not remain signed in after returning to headless mode.")
        finished = True
        return current
    finally:
        if not finished and current is not driver:
            try:
                current.quit()
            except Exception:
                pass


def check_configured(driver, label, email="", *, interactive=None, wait_seconds=0):
    """Strict compatibility entry point; no skip flag or warning-only bypass."""
    if not ensure_google_signed_in(driver, label, email, interactive=interactive):
        raise GoogleSignInRequired(f"{label}: Google sign-in was not verified; automation stopped.")
    return True

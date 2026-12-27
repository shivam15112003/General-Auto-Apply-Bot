#!/usr/bin/env python3
"""One-time MANUAL Google sign-in for the bot's Gemini browser.

Why this exists
---------------
undetected-chromedriver gets past Google's browser check (navigator.webdriver
is patched away), but the bot's Gemini profile is signed OUT, and Google then
demands "Verify that it's you" — password + 2FA. That step cannot be automated
without tripping "This browser or app may not be secure".

So: this script opens the EXACT profile the bot uses, navigates to Gemini,
clicks "Sign in", and then WAITS while you finish the verification yourself.
It only treats the sign-in as done when you press ENTER, re-checks the page at
that moment, closes Chrome, and (by default) copies the fresh cookies back to
the source profile so a later `AUTO_APPLY_GEMINI_REFRESH_PROFILE=1` copy does
not throw the session away.

Usage
-----
    python _gemini_manual_signin.py                # normal run
    python _gemini_manual_signin.py --status       # report only, no waiting
    python _gemini_manual_signin.py --keep-cookies # do not clear stale Google cookies
    python _gemini_manual_signin.py --no-sync      # do not touch the source profile
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
GEMINI_URL = "https://gemini.google.com/app"
SOURCE_PROFILE = HOME / ".gemini_selenium_profile"
WORKING_PROFILE = HOME / ".gemini_selenium_profile_autobot"

# Text that means "this page wants you to authenticate".
SIGNED_OUT_MARKERS = (
    "sign in to save activity",
    "sign in to continue",
    "to help keep your account secure",
    "verify that it's you",
    "verify that it’s you",
    "choose an account",
)
# Text that means Google refused outright.
BLOCK_MARKERS = (
    "this browser or app may not be secure",
    "couldn't sign you in",
    "could not sign you in",
    "browser or app may not be secure",
)


def chrome_major_version() -> int | None:
    """Installed Chrome major version (needed so uc picks the right driver)."""
    try:
        r = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-Item (Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows"
                "\\CurrentVersion\\App Paths\\chrome.exe' '(Default)' -ErrorAction"
                " SilentlyContinue).'(Default)').VersionInfo.ProductMajorPart",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        v = (r.stdout or "").strip()
        return int(v) if v.isdigit() else None
    except Exception:
        return None


def free_profile(profile: Path) -> None:
    """Kill Chrome on THIS profile only and drop stale singleton locks."""
    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                f"ForEach-Object {{ if ([string]$_.CommandLine -like '*{profile}*') "
                "{{ Stop-Process -Id $_.ProcessId -Force }}}",
            ],
            capture_output=True,
            timeout=30,
        )
    except Exception:
        pass
    time.sleep(1.0)
    for name in (
        "lockfile",
        "SingletonLock",
        "SingletonCookie",
        "SingletonSocket",
        "DevToolsActivePort",
    ):
        try:
            (profile / name).unlink(missing_ok=True)
        except Exception:
            pass


def ensure_working_profile() -> Path:
    """Mirror general_auto_apply.py: work on a copy of the signed source."""
    import os

    override = os.environ.get("AUTO_APPLY_GEMINI_PROFILE")
    if override:
        return Path(override).resolve()
    if not WORKING_PROFILE.exists() and SOURCE_PROFILE.exists():
        print(f"[signin] seeding working profile from {SOURCE_PROFILE}")
        shutil.copytree(SOURCE_PROFILE, WORKING_PROFILE, dirs_exist_ok=True)
    return WORKING_PROFILE


def clear_google_cookies(profile: Path) -> str:
    """Drop stale/invalid google.com cookies from the WORKING profile only.

    A half-dead session (cookies Google already rejected) makes the next
    attempt bounce straight to "Couldn't sign you in". Clearing them first
    gives the manual sign-in a clean start. Run after Chrome has been freed.
    """
    db = profile / "Default" / "Network" / "Cookies"
    if not db.exists():
        return "no Cookies db — skipped"
    try:
        con = sqlite3.connect(db)
        try:
            cur = con.execute(
                "DELETE FROM cookies WHERE host_key LIKE '%google.com' "
                "OR host_key LIKE '%youtube.com'"
            )
            n = cur.rowcount
            con.commit()
        finally:
            con.close()
    except Exception as exc:
        return f"cookie reset failed ({exc})"
    return f"cleared {max(n, 0)} stale Google cookies"


def page_text(driver) -> str:
    try:
        return (
            driver.execute_script(
                "return (document.body ? document.body.innerText : '') || '';"
            )
            or ""
        )
    except Exception:
        return ""


def find_marker(text: str, markers: tuple[str, ...]) -> str:
    low = (text or "").lower()
    return next((m for m in markers if m in low), "")


def visible_sign_in_button(driver) -> bool:
    try:
        return bool(
            driver.execute_script(
                """
                var els = document.querySelectorAll('button, a, div[role="button"]');
                for (var i = 0; i < els.length; i++) {
                  var e = els[i];
                  if (!e.offsetParent && e.tagName !== 'BODY') continue;
                  var r = e.getBoundingClientRect();
                  if (r.width < 20 || r.height < 12) continue;
                  var t = (e.innerText || e.textContent || '').trim().toLowerCase();
                  if (t === 'sign in' || t === 'sign in to gemini') return true;
                }
                return false;
                """
            )
        )
    except Exception:
        return False


def assess(driver) -> tuple[str, str]:
    """Return (state, detail). state is one of: signed-in | blocked | needs-auth | unknown."""
    url = (driver.current_url or "").lower()
    text = page_text(driver)

    blk = find_marker(text, BLOCK_MARKERS)
    if blk:
        return "blocked", blk

    if "password" in [f.get_attribute("type") for f in _pw(driver)]:
        return "needs-auth", "password field visible"

    needs = find_marker(text, SIGNED_OUT_MARKERS)
    if needs:
        return "needs-auth", needs

    if not url.startswith("https://gemini.google.com"):
        # accounts.google.com in ANY form is still an auth step — never success.
        return "needs-auth", f"on {url.split('?')[0][:70]}"

    if len(text.strip()) < 120:
        return "unknown", "page still loading"

    if visible_sign_in_button(driver):
        return "needs-auth", "Sign in button still visible"

    return "signed-in", "Gemini loaded with an account session"


def _pw(driver):
    try:
        return driver.find_elements("css selector", "input[type=password]")
    except Exception:
        return []


def sync_cookies_to_source(working: Path) -> str:
    """Copy the refreshed Google cookies back to the source profile."""
    if not SOURCE_PROFILE.exists():
        return "source profile missing — skipped"
    if working.resolve() == SOURCE_PROFILE.resolve():
        return "working profile IS the source — nothing to copy"
    src_cookies = working / "Default" / "Network" / "Cookies"
    dst_dir = SOURCE_PROFILE / "Default" / "Network"
    if not src_cookies.exists():
        return "no Cookies file in working profile — skipped"
    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src_cookies, dst_dir / "Cookies")
    except Exception as exc:
        return f"copy failed ({exc}) — close Chrome and re-run"
    local_state = working / "Local State"
    if local_state.exists():
        try:
            shutil.copyfile(local_state, SOURCE_PROFILE / "Local State")
        except Exception:
            pass  # non-fatal: the DPAPI key is per-user, not per-profile
    return f"cookies synced to {SOURCE_PROFILE}"


def launch(working: Path):
    import undetected_chromedriver as uc

    opts = uc.ChromeOptions()
    opts.page_load_strategy = "eager"
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-notifications")
    opts.add_argument("--window-size=1100,1000")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.add_argument("--no-sandbox")
    opts.add_argument(f"--user-data-dir={working}")
    kwargs: dict = {"options": opts, "use_subprocess": True}
    ver = chrome_major_version()
    if ver:
        kwargs["version_main"] = ver
    else:
        print("[signin] WARNING: Chrome version unknown — uc may mismatch.")
    print(f"[signin] launching UC Chrome on {working} (v{ver or '?'})...")
    return uc.Chrome(**kwargs)


def click_sign_in(driver) -> str | None:
    return driver.execute_script(
        """
        var els = document.querySelectorAll('button, a, div[role="button"]');
        for (var i = 0; i < els.length; i++) {
          var e = els[i];
          var r = e.getBoundingClientRect();
          if (r.width < 30 || r.height < 15) continue;
          var t = (e.innerText || e.textContent || '').trim().toLowerCase();
          if (t === 'sign in' || t === 'sign in to gemini' || t === 'try gemini') {
            e.click(); return t;
          }
        }
        return null;
        """
    )


def focus_newest_window(driver) -> None:
    try:
        hs = driver.window_handles
        if len(hs) > 1:
            driver.switch_to.window(hs[-1])
    except Exception:
        pass


def wait_for_enter(prompt: str) -> None:
    try:
        input(prompt)
    except EOFError:
        # Non-interactive stdin: block forever rather than exiting early.
        while True:
            time.sleep(1.0)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--status", action="store_true", help="report only, no waiting")
    ap.add_argument(
        "--keep-cookies",
        action="store_true",
        help="do not clear stale google.com cookies before launching",
    )
    ap.add_argument(
        "--no-sync",
        action="store_true",
        help="do not copy cookies back to the source profile",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=900,
        help="max seconds to wait for you to finish signing in (default 900)",
    )
    args = ap.parse_args()

    working = ensure_working_profile()
    if not working.exists():
        print(f"[signin] profile missing: {working}")
        return 2

    free_profile(working)
    if args.keep_cookies:
        print("[signin] --keep-cookies: keeping existing Google cookies.")
    else:
        print(f"[signin] {clear_google_cookies(working)}")

    driver = None
    try:
        driver = launch(working)
        driver.implicitly_wait(3)
        driver.get(GEMINI_URL)
        time.sleep(4.0)

        state, detail = assess(driver)
        print(f"[signin] initial state: {state} ({detail})")
        if state != "signed-in":
            clicked = click_sign_in(driver)
            if clicked:
                print(f"[signin] clicked Sign in button: {clicked}")
                time.sleep(4.0)
            focus_newest_window(driver)

        state, detail = assess(driver)
        print(f"[signin] now: {state} — {detail}")
        print(f"[signin] url: {driver.current_url.split('?')[0]}")

        if args.status:
            return 0 if state == "signed-in" else 1

        print()
        print("=" * 66)
        print("FINISH THE SIGN-IN IN THE OPEN GEMINI WINDOW.")
        print("  * password / 2FA / 'Verify that it's you' -> do it there")
        print("  * if Google shows 'Couldn't sign you in', click Try again")
        print("This script keeps watching the page and will NOT close Chrome")
        print("until YOU press ENTER after the sign-in actually worked.")
        print("=" * 66)

        deadline = time.time() + args.timeout
        last = (state, detail)
        while time.time() < deadline:
            focus_newest_window(driver)
            state, detail = assess(driver)
            if (state, detail) != last:
                print(f"[signin] {state} — {detail}")
                last = (state, detail)
            if state == "signed-in":
                break
            time.sleep(3.0)

        if state != "signed-in":
            print()
            print(
                f"[signin] auto-detection did NOT confirm sign-in ({state}: {detail})."
            )
            print("[signin] You can still confirm manually if you know it worked.")

        # The user is the authority: wait for ENTER, then re-verify.
        while True:
            wait_for_enter(
                "\n[signin] Press ENTER here once you have signed in "
                "successfully (CTRL+C to abort)... "
            )
            focus_newest_window(driver)
            state, detail = assess(driver)
            if state == "signed-in":
                print("[signin] CONFIRMED signed in.")
                break
            print(f"[signin] NOT signed in yet — {state}: {detail}")
            if state == "blocked":
                print(
                    "[signin] Google is refusing this browser. Fix it in the "
                    "window (Try again), or sign in from your normal Chrome "
                    "and re-run with --no-sync disabled to copy cookies."
                )
            again = ""
            try:
                again = input("[signin] Close Chrome anyway? [y/N] ").strip().lower()
            except EOFError:
                again = "n"
            if again in ("y", "yes"):
                print("[signin] closing anyway WITHOUT a verified session.")
                return 1
            print("[signin] still waiting...")

        # Land back on Gemini so the session is exercised before we quit.
        try:
            driver.get(GEMINI_URL)
            time.sleep(3.0)
            state, detail = assess(driver)
            print(f"[signin] post-check: {state} — {detail}")
        except Exception as exc:
            print(f"[signin] post-check failed: {exc}")

        print("[signin] closing Chrome so the profile can be read...")
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        free_profile(working)

    if args.no_sync:
        print("[signin] --no-sync: source profile left untouched.")
    else:
        print(f"[signin] {sync_cookies_to_source(working)}")
    print("[signin] done — the bot's Gemini browser will now start signed in.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Report the bot's Gemini browser sign-in state without any manual input.

Launches the same UC + working-profile combo general_auto_apply.py uses,
opens gemini.google.com, then prints:
  - current URL / page title
  - whether Google's "not secure" block page is showing
  - whether the Gemini composer (signed in) is visible
  - navigator.webdriver / automation fingerprints
Exits and quits the browser on its own.
"""

from __future__ import annotations

import shutil
import sys
import time
from pathlib import Path

HOME = Path.home()
PROFILE = HOME / ".gemini_selenium_profile_autobot"
SOURCE = HOME / ".gemini_selenium_profile"
GEMINI_URL = "https://gemini.google.com/app"


def free_profile(profile: Path) -> None:
    import subprocess

    try:
        subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                f"ForEach-Object {{ if ([string]$_.CommandLine -like '*{profile}*') "
                f"{{ Stop-Process -Id $_.ProcessId -Force }} }}",
            ],
            capture_output=True,
            timeout=30,
        )
    except Exception as exc:
        print(f"[probe] kill skipped: {exc}")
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


def main() -> int:
    if not PROFILE.exists():
        print(f"[probe] working profile missing: {PROFILE}")
        if SOURCE.exists():
            shutil.copytree(SOURCE, PROFILE, dirs_exist_ok=True)
            print("[probe] copied source profile -> working profile")
        else:
            print(f"[probe] source profile missing: {SOURCE}")
            return 2

    import undetected_chromedriver as uc

    free_profile(PROFILE)

    chrome_ver = None
    try:
        import subprocess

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
            timeout=30,
        )
        v = (r.stdout or "").strip()
        if v.isdigit():
            chrome_ver = int(v)
    except Exception:
        pass
    print(f"[probe] chrome version = {chrome_ver}")

    opts = uc.ChromeOptions()
    opts.page_load_strategy = "eager"
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-notifications")
    opts.add_argument("--window-size=960,1080")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.add_argument("--no-sandbox")
    opts.add_argument(f"--user-data-dir={PROFILE}")

    print("[probe] launching UC Chrome...")
    kwargs = {"options": opts, "use_subprocess": True}
    if chrome_ver:
        kwargs["version_main"] = chrome_ver
    driver = uc.Chrome(**kwargs)
    try:
        driver.implicitly_wait(3)
        driver.get(GEMINI_URL)
        time.sleep(4.0)

        url = driver.current_url
        title = driver.title
        body = (
            driver.execute_script(
                "return (document.body ? document.body.innerText : '') || '';"
            )
            or ""
        )
        lower = body.lower()
        fp = driver.execute_script(
            "return {webdriver: !!navigator.webdriver, "
            "plugins: navigator.plugins.length, "
            "languages: (navigator.languages||[]).join(','), "
            "ua: navigator.userAgent};"
        )

        blocked = next(
            (
                s
                for s in (
                    "this browser or app may not be secure",
                    "couldn't sign you in",
                    "browser or app may not be secure",
                )
                if s in lower
            ),
            "",
        )
        composer = bool(
            driver.find_elements(
                "css selector",
                "rich-textarea div[contenteditable='true'], "
                "div[contenteditable='true'], textarea",
            )
        )
        signed_in_hint = "sign in" in lower or "try gemini" in lower

        print("---- PROBE RESULT ----")
        print(f"url           : {url}")
        print(f"title         : {title}")
        print(f"block page    : {blocked or 'NONE'}")
        print(f"composer      : {composer}")
        print(f"signin hint   : {signed_in_hint}")
        print(f"fingerprint   : {fp}")
        print(f"body snippet  : {body[:300]!r}")

        # Is the Google WEB session actually valid? mail.google.com is a
        # decisive test: valid cookies -> inbox, invalid -> sign-in form.
        try:
            driver.get("https://mail.google.com/")
            time.sleep(6.0)
            mu = driver.current_url
            mt = driver.title
            mb = (
                driver.execute_script(
                    "return (document.body ? document.body.innerText : '') || '';"
                )
                or ""
            ).lower()
            mblocked = "may not be secure" in mb or "couldn't sign you in" in mb
            print("---- GOOGLE SESSION ----")
            print(f"mail url      : {mu}")
            print(f"mail title    : {mt}")
            print(
                f"signin form   : {'input[type=password]' if driver.find_elements('css selector', 'input[type=password]') else 'no'}"
            )
            print(f"blocked       : {mblocked}")
        except Exception as exc:
            print(f"---- GOOGLE SESSION ---- error: {exc}")

        # Optional: actually start the sign-in flow and see whether Google
        # shows the "not secure" block or a normal account/password page.
        # Nothing is typed — this only observes the first screen.
        if "--click-signin" in sys.argv:
            try:
                driver.get(GEMINI_URL)
                time.sleep(4.0)
                clicked = driver.execute_script("""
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
                """)
                time.sleep(6.0)
                hs = driver.window_handles
                if len(hs) > 1:
                    driver.switch_to.window(hs[-1])
                    print(f"new window    : {driver.current_url}")
                mb = (
                    driver.execute_script(
                        "return (document.body ? document.body.innerText : '') || '';"
                    )
                    or ""
                )
                mbl = mb.lower()
                blk = next(
                    (
                        s
                        for s in (
                            "this browser or app may not be secure",
                            "couldn't sign you in",
                            "browser or app may not be secure",
                        )
                        if s in mbl
                    ),
                    "",
                )
                pw = driver.find_elements("css selector", "input[type=password]")
                print("---- SIGN-IN FLOW ----")
                print(f"clicked       : {clicked}")
                print(f"url           : {driver.current_url}")
                print(f"title         : {driver.title}")
                print(f"block page    : {blk or 'NONE'}")
                print(f"password box  : {'yes' if pw else 'no'}")
                print(f"body snippet  : {mb[:300]!r}")
            except Exception as exc:
                print(f"---- SIGN-IN FLOW ---- error: {exc}")

        return 1 if blocked else 0
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        free_profile(PROFILE)


if __name__ == "__main__":
    sys.exit(main())

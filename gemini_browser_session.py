"""Minimal RestartableGeminiBrowser wrapper (assistant-written 2026-11-16).

v11's resume_and_cover_maker.py imports RestartableGeminiBrowser from this
module, but the file was not uploaded with v11. The user asked for a dummy
module instead of removing the dependency from his code, so this file
provides the class v11 expects. It is a real, working wrapper (not a no-op
stub): it proxies every attribute/method call to the wrapped Selenium
driver, and reopen() swaps in a fresh driver by calling the reopen
function v11 passes in. If the user later uploads his own
gemini_browser_session.py, it can replace this file as-is.
"""

import os
import sys


def configure_gemini_window(options, requested_headless):
    """Keep Gemini off-screen on Windows during a headless bot run."""
    if not requested_headless:
        return
    if sys.platform != "win32":
        options.add_argument("--headless=new")
        return
    position = os.environ.get("GEMINI_WINDOW_POSITION", "").strip() or "9999,9999"
    options.arguments[:] = [
        arg for arg in options.arguments
        if not arg.startswith("--window-position=") and arg != "--start-maximized"
    ]
    options.add_argument(f"--window-position={position}")
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-renderer-backgrounding")
    print(f"[gemini] Using a headed Chrome window at ({position}).", flush=True)


class RestartableGeminiBrowser:
    """Wraps a Selenium WebDriver so the engine can restart it in place."""
    def __init__(self, driver, reopen_fn):
        object.__setattr__(self, "_driver", driver)
        object.__setattr__(self, "_reopen_fn", reopen_fn)
    def reopen(self):
        old = object.__getattribute__(self, "_driver")
        url = None
        try:
            url = old.current_url or None
        except Exception:
            url = None
        new = object.__getattribute__(self, "_reopen_fn")(
            old, url or "https://gemini.google.com/app"
        )
        object.__setattr__(self, "_driver", new)
        return new
    def __getattr__(self, name):
        try:
            driver = object.__getattribute__(self, "_driver")
        except AttributeError:
            raise AttributeError(name)
        return getattr(driver, name)
    def __setattr__(self, name, value):
        if name in ("_driver", "_reopen_fn"):
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_driver"), name, value)

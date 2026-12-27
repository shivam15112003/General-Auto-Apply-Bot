"""Headless execution never uses the desktop, even as a fallback."""

from functools import wraps
import inspect
import os

TRUE = {"1", "true", "yes", "on"}


def browser_scoped_only(driver=None):
    if any(os.environ.get(key, "").strip().lower() in TRUE for key in (
        "AUTO_APPLY_BROWSER_ONLY", "AUTO_APPLY_GEMINI_HEADLESS", "AUTO_APPLY_HEADLESS",
    )):
        return True
    if driver is None:
        return False
    for name in ("headless", "_auto_apply_headless"):
        if getattr(driver, name, False) is True:
            return True
    capabilities = getattr(driver, "capabilities", {})
    if isinstance(capabilities, dict):
        if "headless" in str(capabilities.get("userAgent", "")).lower():
            return True
        for key in ("goog:chromeOptions", "ms:edgeOptions", "moz:firefoxOptions"):
            options = capabilities.get(key, {})
            if isinstance(options, dict) and any("headless" in str(arg).lower() for arg in (options.get("args") or [])):
                return True
    return False


def requires_desktop(function):
    first = next(iter(inspect.signature(function).parameters), "")

    @wraps(function)
    def guarded(*args, **kwargs):
        driver = (args[0] if args else kwargs.get(first)) if first in {"driver", "mcp_driver"} else None
        if browser_scoped_only(driver):
            raise RuntimeError(f"{function.__name__}: desktop input/capture disabled in headless mode")
        return function(*args, **kwargs)

    return guarded

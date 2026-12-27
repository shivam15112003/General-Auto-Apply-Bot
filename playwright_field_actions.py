"""Run element actions through Playwright in the bot's existing Chrome session."""

import atexit
import re
import threading
from uuid import uuid4


_local = threading.local()


def _chrome_browser(driver):
    capabilities = getattr(driver, "capabilities", {})
    address = (capabilities.get("goog:chromeOptions") or {}).get("debuggerAddress", "")
    if not isinstance(address, str) or not re.fullmatch(r"(?:localhost|127\.0\.0\.1):\d+", address):
        return None
    browser = getattr(_local, "browser", None)
    if browser is not None and _local.address == address and browser.is_connected():
        return browser
    runtime = getattr(_local, "runtime", None)
    if runtime is None:
        from playwright.sync_api import sync_playwright

        runtime = _local.runtime = sync_playwright().start()
        atexit.register(runtime.stop)
    _local.address = address
    _local.browser = runtime.chromium.connect_over_cdp("http://" + address, timeout=3000)
    return _local.browser


def run_element_action(driver, element, operation, value=""):
    """Return None if Playwright cannot attach or locate the grounded element."""
    try:
        browser = _chrome_browser(driver)
    except Exception:
        return None
    if browser is None:
        return None
    marker = uuid4().hex
    attr = "data-job-tailor-playwright"
    marked = False
    located = False
    try:
        marked = driver.execute_script(
            "const [el, attr, token] = arguments; if (!el.isConnected) return false;"
            "el.setAttribute(attr, token); return {role: el.getAttribute('role'),"
            "label: el.getAttribute('aria-label')};",
            element, attr, marker,
        )
        if not marked:
            return False
        selector = f'[{attr}="{marker}"]'
        matches = [
            (frame, locator) for context in browser.contexts for page in context.pages
            for frame in page.frames if (locator := frame.locator(selector)).count() == 1
        ]
        if len(matches) != 1:
            return None
        located = True
        frame, locator = matches[0]
        from playwright.sync_api import expect

        if operation == "click":
            if marked["role"] in {"button", "link", "tab", "checkbox", "radio"} and marked["label"]:
                locator = locator.and_(frame.get_by_role(marked["role"], name=marked["label"], exact=True))
            locator.click(timeout=1800, no_wait_after=True)
            return True
        if operation == "fill":
            locator.fill(value, timeout=1800)
            expect(locator).to_have_value(value, timeout=1000)
            return True
        if operation == "set_checked":
            locator.set_checked(value, timeout=1800)
            expect(locator).to_be_checked(checked=value, timeout=1000)
            return True
        if operation == "upload":
            locator.set_input_files(value, timeout=1800)
            return True
        if operation == "select":
            option = locator.evaluate(
                """(el, wanted) => {
                  const normalized = wanted.trim().toLowerCase();
                  const matches = [...el.options].filter(o => !o.disabled &&
                    (o.textContent.trim().toLowerCase() === normalized || o.value.toLowerCase() === normalized));
                  return matches.length === 1 ? matches[0].value : null;
                }""", value, timeout=1000,
            )
            if option is None:
                return False
            locator.select_option(value=option, timeout=1800)
            expect(locator).to_have_value(option, timeout=1000)
            return True
        return None
    except Exception:
        return False if located else None
    finally:
        if marked:
            try:
                driver.execute_script(
                    "const [el, attr, token] = arguments;"
                    "if (el.getAttribute(attr) === token) el.removeAttribute(attr);",
                    element, attr, marker,
                )
            except Exception:
                pass

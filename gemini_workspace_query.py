"""Connected @Gmail requests through the existing Gemini session."""

import time
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.common.exceptions import StaleElementReferenceException


def ask_workspace(driver, prompt, log=print, screenshot_b64=''):
    import general_auto_apply as gaa
    import gemini_visual_fallback as images

    editor = WebDriverWait(driver, 30, ignored_exceptions=(StaleElementReferenceException,)).until(lambda d: next((e for e in d.find_elements(
        By.CSS_SELECTOR, 'rich-textarea [contenteditable=true],div[contenteditable=true],textarea') if e.is_displayed()), None))
    before = driver.execute_script("return document.querySelectorAll('model-response').length")
    images.clear_composer_attachments(driver, editor)
    if screenshot_b64:
        import base64
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(prefix='application_verification_') as folder:
            frame = Path(folder) / 'application.png'
            frame.write_bytes(base64.b64decode(screenshot_b64))
            if images._js_paste_images(driver, editor, [frame]) != 1:
                log('[workspace] Application screenshot attachment failed; no OS-input fallback attempted.')
                return '{"status":"query_failed"}'
    driver.execute_script("arguments[0].focus();arguments[0].textContent='';arguments[0].dispatchEvent(new Event('input',{bubbles:true}));", editor)
    driver.execute_cdp_cmd('Input.insertText', {'text':'@'})
    time.sleep(0.5)
    apps = [e for e in driver.find_elements(By.XPATH,
        "//*[not(*) and normalize-space(text())='Gmail']") if e.is_displayed()]
    if not apps:
        driver.execute_cdp_cmd('Input.dispatchKeyEvent', {'type':'keyDown','key':'Escape','code':'Escape','windowsVirtualKeyCode':27})
        driver.execute_cdp_cmd('Input.dispatchKeyEvent', {'type':'keyUp','key':'Escape','code':'Escape','windowsVirtualKeyCode':27})
        driver.execute_script("arguments[0].textContent='';arguments[0].dispatchEvent(new Event('input',{bubbles:true}));", editor)
        log('[workspace] @Gmail picker entry unavailable; no mailbox search or fallback attempted.')
        return '{"status":"connector_unavailable"}'
    apps[0].click()
    log('[workspace] Selected @Gmail inside Gemini; no Gmail tab, IMAP or model switching.')
    driver.execute_cdp_cmd('Input.insertText', {'text':prompt})
    if not gaa._gemini_click_send_fast(driver, timeout_s=20):
        raise RuntimeError('Workspace request could not be sent')
    deadline, last, changed = time.monotonic()+120, '', time.monotonic()
    while time.monotonic() < deadline:
        reply = driver.execute_script("const a=Array.from(document.querySelectorAll('model-response'));return {count:a.length,text:a.at(-1)?.innerText||''};") or {}
        text = str(reply.get('text') or '').strip()
        if reply.get('count', 0)>before and '"status"' in text:
            if text != last:
                last, changed = text, time.monotonic()
            if not gaa._gemini_status(driver)['generating'] and time.monotonic()-changed>=3:
                return text
        time.sleep(0.5)
    log('[workspace] Connected-app request timed out; no verification assumed.')
    return '{"status":"query_failed"}'

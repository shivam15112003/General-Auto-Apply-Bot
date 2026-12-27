import os
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from playwright_field_actions import run_element_action
from external_form_controls import focused_field_owns_option, progress_state


@unittest.skipUnless(os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in")
class PlaywrightFieldActionTests(unittest.TestCase):
    def test_playwright_targets_the_exact_selenium_element(self):
        from selenium import webdriver

        options = webdriver.ChromeOptions()
        if os.environ.get("RUN_LOCAL_BROWSER_TESTS_HEADED") != "1":
            options.add_argument("--headless=new")
        for root in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)")):
            if root and (chrome := Path(root) / "Google/Chrome/Application/chrome.exe").is_file():
                options.binary_location = str(chrome)
                break
        with webdriver.Chrome(options=options) as driver:
            driver.get("data:text/html," + quote("""
              <input id=first aria-label=Name><input id=second aria-label=Name>
              <select id=degree><option>Choose</option><option value=ms>MS</option></select>
              <button id=next onclick="window.clicked=(window.clicked||0)+1">Next</button>
              <a href="#header">Sign In</a>
              <div id=shown role=button aria-label="Sign In" onclick="window.signedIn=true">Sign In</div>
              <div id=hidden role=button aria-label="Sign In" aria-hidden=true>Sign In</div>
              <input id=choice type=checkbox aria-label="Choice">
              <input id=resume type=file hidden>
              <div data-automation-id=multiSelectContainer>
                <input id=source data-automation-id=searchBox aria-describedby=source-status>
                <span id=source-status>Minimized</span>
                <div role=listbox><div id=career role=option>Career Website</div></div>
              </div>
              <input id=other aria-controls=other-options>
              <div id=other-options role=listbox><div id=referral role=option>Career Website</div></div>
              <div data-automation-id=responsiveMonikerPrompt>
                <div id=portal-menu data-automation-id=activeListContainer role=listbox tabindex=-1>
                  <div id=portal-option role=option>Career Website</div>
                </div>
              </div>
              <label for=dial-code>Country Phone Code *</label>
              <div data-automation-id=multiSelectContainer>
                <div data-automation-id=selectedItemList>
                  <div data-automation-id=selectedItem>United States (+1)</div>
                </div>
                <input id=dial-code required>
              </div>
            """))
            first = driver.find_element("id", "first")
            second = driver.find_element("id", "second")
            degree = driver.find_element("id", "degree")
            button = driver.find_element("id", "next")
            self.assertIs(run_element_action(driver, second, "fill", "Verified name"), True)
            self.assertIs(run_element_action(driver, degree, "select", "MS"), True)
            self.assertIs(run_element_action(driver, button, "click"), True)
            self.assertIs(run_element_action(driver, driver.find_element("id", "hidden"), "click"), False)
            self.assertIs(run_element_action(driver, driver.find_element("id", "shown"), "click"), True)
            self.assertTrue(driver.execute_script("return window.signedIn"))
            driver.execute_script("""
                window.__jobTailorGroundedTargets = {
                    career: document.getElementById('career'),
                    referral: document.getElementById('referral'),
                    portal: document.getElementById('portal-option')
                };
            """)
            self.assertTrue(focused_field_owns_option(driver, {"id": "source"}, "career"))
            self.assertFalse(focused_field_owns_option(driver, {"id": "source"}, "referral"))
            self.assertTrue(focused_field_owns_option(driver, {"id": "other"}, "referral"))
            self.assertFalse(focused_field_owns_option(driver, {"id": "source"}, "portal"))
            driver.execute_script("document.getElementById('source').focus();")
            self.assertTrue(focused_field_owns_option(driver, {"id": "source"}, "portal"))
            self.assertFalse(focused_field_owns_option(driver, {"id": "other"}, "portal"))
            driver.execute_script("""
                document.getElementById('source-status').textContent = 'Expanded';
                document.getElementById('portal-menu').focus();
            """)
            self.assertTrue(focused_field_owns_option(driver, {"id": "source"}, "portal"))
            self.assertFalse(focused_field_owns_option(driver, {"id": "other"}, "portal"))
            fields = {row["id"]: row for row in progress_state(driver)["fields"]}
            self.assertEqual(fields["dial-code"]["value"], "United States (+1)")
            self.assertFalse(fields["dial-code"]["invalid"])
            driver.execute_script("document.querySelector('#dial-code').value='uncommitted search';")
            driver.execute_script("document.querySelector('[data-automation-id=selectedItem]').remove();")
            fields = {row["id"]: row for row in progress_state(driver)["fields"]}
            self.assertEqual(fields["dial-code"]["value"], "")
            choice = driver.find_element("id", "choice")
            for checked in (True, False):
                self.assertIs(run_element_action(driver, choice, "set_checked", checked), True)
                self.assertEqual(choice.is_selected(), checked)
            with tempfile.TemporaryDirectory() as directory:
                sample = Path(directory) / "resume.pdf"
                sample.write_bytes(b"test document")
                upload = driver.find_element("id", "resume")
                self.assertIs(run_element_action(driver, upload, "upload", str(sample)), True)
                self.assertEqual(
                    driver.execute_script("return arguments[0].files[0].name;", upload),
                    sample.name,
                )
            self.assertEqual(first.get_property("value"), "")
            self.assertEqual(second.get_property("value"), "Verified name")
            self.assertEqual(degree.get_property("value"), "ms")
            self.assertEqual(driver.execute_script("return window.clicked"), 1)
            self.assertFalse(driver.find_elements("css selector", "[data-job-tailor-playwright]"))

import os
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from external_agent_controller import rebind_captured_refs
import visual_apply_driver as vad


QUESTION = "Our primary office location for this role is Houston, TX. Would you be able to work onsite at Houston, TX office location?"


def field(node, name=QUESTION):
    return dict(
        backend_node_id=node,
        name=name,
        role="textbox",
        dom_id="onsite",
        dom_name="onsite",
        input_type="text",
        tag="input",
    )


class ReferenceIdentityTests(unittest.TestCase):
    def test_profile_gpa_and_graduation_season_are_field_specific(self):
        from external_deterministic import desired_value
        from external_form_controls import numeric_input_value

        facts = {"gpa": "3.9/4.0", "graduation month": 5, "graduation year": 2027}
        assert desired_value({"label": "What is your GPA?", "input_type": "number"}, facts, []) == "3.9"
        assert desired_value({"label": "GPA", "input_type": "text"}, facts, []) == "3.9/4.0"
        assert desired_value({"label": "What is your ancitipated graduation season?"}, facts, []) == "Spring 2027"
        assert desired_value({"label": "Graduation season", "education": True}, facts, []) is None
        assert desired_value({"label": "Graduation season"}, {"graduation year": 2027}, []) is None
        assert desired_value({"label": "GPA", "input_type": "number", "education": True}, facts, [{"gpa": "3.89/4"}]) == "3.89"
        assert numeric_input_value("3.9/4.0") is None

    @unittest.skipUnless(os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in")
    def test_headless_gpa_and_graduation_season_commit_without_planner(self):
        from selenium import webdriver
        from external_deterministic import first_pass
        from external_form_controls import fill_element, next_required_field, progress_state
        from visual_apply_driver import _form_stall_review_reason, stuck_is_terminal

        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        driver = webdriver.Chrome(options=options)
        try:
            driver.get("data:text/html," + quote("""
              <label for=gpa>What is your GPA?</label>
              <input id=gpa type=number min=0 max=4 required>
              <fieldset><legend>What is your ancitipated graduation season?</legend>
                <label><input type=radio name=season value=other required>Fall 2027</label>
                <label><input type=radio name=season value=spring required>Spring 2027</label>
              </fieldset>
              <form><input id=native type=number min=0 max=4></form>"""))
            facts = {"gpa": "3.9/4.0", "graduation month": 5, "graduation year": 2027}
            attempted = set()
            focus = next_required_field(progress_state(driver))
            assert first_pass(driver, facts, [], attempted, focus=focus, single=True)["changed"]
            gpa = driver.find_element("id", "gpa")
            assert gpa.get_property("value") == "3.9"
            assert not driver.find_element("css selector", "input[value=spring]").is_selected()
            focus = next_required_field(progress_state(driver))
            assert first_pass(driver, facts, [], attempted, focus=focus, single=True)["changed"]
            assert driver.find_element("css selector", "input[value=spring]").is_selected()
            assert not fill_element(driver, gpa, "4.5")
            assert not fill_element(driver, driver.find_element("id", "native"), "3.9")
            assert gpa.get_property("value") == "3.9"
            assert progress_state(driver)["missing"] == []
            assert progress_state(driver)["invalid"] == []
            assert not first_pass(driver, facts, [], attempted)["changed"]
            assert stuck_is_terminal(_form_stall_review_reason(["What is your GPA?"]))
        finally:
            driver.quit()

    def test_workday_button_display_text_counts_as_committed(self):
        from unittest.mock import MagicMock

        from external_form_controls import select_option

        driver = MagicMock()
        driver.execute_script.return_value = {
            "selected": "",
            "displayText": "Bachelors",
            "selectedValues": [],
        }
        ok, message = select_option(driver, object(), "Bachelors")
        self.assertTrue(ok)
        self.assertIn("already selected", message)

    def test_empty_select_value_is_refused(self):
        from unittest.mock import MagicMock

        from external_form_controls import select_option

        driver = MagicMock()
        driver.execute_script.return_value = {
            "selected": "",
            "displayText": "",
            "selectedValues": [],
        }
        ok, message = select_option(driver, object(), "")
        self.assertFalse(ok)
        self.assertIn("no option value", message)

    def test_graduation_date_range_matches_only_the_named_question(self):
        from external_form_controls import _graduation_range_matches

        label = "Please provide your anticipated graduation date."
        self.assertTrue(_graduation_range_matches(label, "Between April 2027 - December 2027", "2027-05-10"))
        self.assertFalse(_graduation_range_matches(label, "Between January 2027 - March 2027", "2027-05-10"))
        self.assertFalse(_graduation_range_matches("Availability", "Between April 2027 - December 2027", "2027-05-10"))

    def test_specific_visa_choice_requires_an_explicit_answer(self):
        from external_deterministic import norm, saved_boolean_choice_issue

        question = "Are you eligible for a TN, H-1B1, E-3, or F-1 EAD visa?"
        target = {"name": question, "role": "combobox"}
        action = {"action": "select", "text": "No"}
        assert saved_boolean_choice_issue(action, target, {"current visa status": "F-1 student"})
        assert not saved_boolean_choice_issue(action, target, {norm(question): "No"})

    def test_sponsorship_choice_prefers_the_qualified_yes_in_the_same_group(self):
        from external_deterministic import preferred_sponsorship_option, saved_boolean_choice_issue

        question = "Are you authorized to work in the United States?"
        preferred = "Yes, but I will need visa sponsorship in the future"
        options = ["Yes", preferred, "Yes, but I will need a visa transfer", "No"]
        facts = {"authorized to work in us": "Yes", "future sponsorship required": True}
        assert preferred_sponsorship_option(question, options, facts) == preferred
        assert saved_boolean_choice_issue(
            {"action": "click"}, {"group_name": question, "option_name": "Yes"}, facts, options
        )
        assert preferred_sponsorship_option(question, ["Yes", "No"], facts) is None
        assert preferred_sponsorship_option("Can you work onsite?", options, facts) is None
        assert preferred_sponsorship_option(question, options, {**facts, "authorized to work in us": "No"}) is None

    def test_url_fields_strip_prose_and_reject_incomplete_or_multiple_urls(self):
        from external_form_controls import canonical_form_url

        assert canonical_form_url("https://example.org/portfolio — my work") == "https://example.org/portfolio"
        assert canonical_form_url("https://portfolio") is None
        assert canonical_form_url("https://example.org and https://example.com") is None

    def test_company_website_source_maps_to_linked_category_and_detail(self):
        from external_deterministic import company_website_source_option as select_source

        assert select_source("How Did You Hear About Us?*", ["Job Boards", "Example Source"], "example.com") == "Example Source"
        assert select_source("Source*", ["Someone at the company", "Example.com"], "example.com", "Example Source") == "Example.com"
        assert select_source("Source*", ["Example.com"], "example.com", "Job Boards") is None
        assert select_source("How Did You Hear About Us?", ["LinkedIn", "Referral"], "example.com") is None

    def test_required_privacy_certification_and_marketing_remain_separate(self):
        from external_agent_controller import manual_review_reason
        from external_form_controls import required_application_agreements

        labels = [
            "You may keep me informed with personalized emails.",
            "I consent to the processing of my information.",
            "I hereby certify that my application is accurate.",
        ]
        state = {"fields": [dict(label=label, type="checkbox", required=True, value=False) for label in labels]}
        assert required_application_agreements(state) == labels
        for label in labels:
            action = {"action": "click", "target_desc": "Toggle box", "_application_agreement": label}
            assert manual_review_reason(action)[0] == "needs_user"

    def test_only_resume_upload_success_alert_is_acknowledged(self):
        from selenium.common.exceptions import UnexpectedAlertPresentException
        from external_form_controls import acknowledge_upload_confirmation
        from unittest.mock import MagicMock

        driver = MagicMock()
        alert = driver.switch_to.alert
        alert.text = "You have uploaded your resume successfully."
        assert acknowledge_upload_confirmation(driver, UnexpectedAlertPresentException(alert_text=alert.text))
        assert not acknowledge_upload_confirmation(
            driver, UnexpectedAlertPresentException(alert_text="Accept the privacy policy?")
        )
        alert.accept.assert_called_once_with()

    @unittest.skipUnless(os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in")
    def test_required_portfolio_and_optional_url_are_repaired_on_the_form(self):
        from selenium import webdriver
        from external_deterministic import first_pass
        from external_form_controls import progress_state

        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        driver = webdriver.Chrome(options=options)
        try:
            html = """<form><label for=sample>Work sample</label>
              <input id=sample type=url required value="https://example.org/old and notes">
              <label for=other>Employer name</label>
              <input id=other name="urls[Other]" value="https://portfolio"></form>"""
            driver.get("data:text/html," + quote(html))
            assert progress_state(driver)["invalid"] == ["Work sample", "Employer name"]
            first_pass(driver, {"portfolio url": "https://example.org/work"}, [], set())
            state = progress_state(driver)
            assert not state["invalid"]
            assert [row["value"] for row in state["fields"]] == ["https://example.org/work", ""]
        finally:
            driver.quit()

    @unittest.skipUnless(
        os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in"
    )
    def test_owned_dropdown_option_below_viewport_with_smooth_page_scroll(self):
        from selenium import webdriver
        from external_form_controls import select_option

        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(options=opts)
        try:
            html = """<style>html{scroll-behavior:smooth}</style><div style="height:1700px"></div>
              <input id=choice role=combobox readonly aria-controls=options aria-expanded=false
                onclick="document.querySelector('#options').style.display='block';this.setAttribute('aria-expanded','true')">
              <div id=options role=listbox style="display:none"><div role=option style="height:50px"
                onclick="const e=document.querySelector('#choice');e.value='Yes';e.setAttribute('aria-expanded','false');this.parentElement.style.display='none'">Yes</div></div>
              <div style="height:700px"></div>"""
            driver.get("data:text/html," + quote(html))
            driver.execute_script(
                "window.scrollTo({top:document.querySelector('#choice').offsetTop-innerHeight+30,behavior:'instant'});"
            )
            target = driver.find_element("id", "choice")
            ok, reason = select_option(driver, target, "Yes")
            self.assertTrue(ok, reason)
            self.assertEqual(target.get_attribute("value"), "Yes")
        finally:
            driver.quit()

    @unittest.skipUnless(
        os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in"
    )
    def test_noneditable_combobox_verifies_committed_display_text(self):
        from selenium import webdriver
        from external_form_controls import progress_state, select_option

        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(options=opts)
        try:
            html = """<label for=choice>Availability*</label>
              <div id=choice role=combobox aria-required=true aria-expanded=false
                aria-controls=menu onclick="menu.hidden=false;this.setAttribute('aria-expanded','true')">Select</div>
              <div id=menu role=listbox hidden><div role=option
                onclick="choice.textContent='Yes';choice.setAttribute('aria-expanded','false');
                menu.hidden=true">Yes</div></div>"""
            driver.get("data:text/html," + quote(html))
            self.assertTrue(progress_state(driver)["missing"])
            ok, message = select_option(driver, driver.find_element("id", "choice"), "Yes")
            self.assertTrue(ok, message)
            self.assertFalse(progress_state(driver)["missing"])
        finally:
            driver.quit()

    @unittest.skipUnless(
        os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in"
    )
    def test_neighboring_combobox_does_not_supply_a_committed_value(self):
        from selenium import webdriver
        from external_form_controls import progress_state

        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(options=opts)
        try:
            html = """<div class=multi-control>
              <div class=select__control>
                <label for=country>Country</label>
                <input id=country role=combobox aria-required=true>
                <span class=select__single-value>United States</span>
              </div>
              <label for=school>School</label>
              <input id=school role=combobox aria-required=true>
            </div>"""
            driver.get("data:text/html," + quote(html))
            self.assertEqual(progress_state(driver)["missing"], ["School"])
        finally:
            driver.quit()

    @unittest.skipUnless(
        os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in"
    )
    def test_existing_documents_attach_once_without_planner(self):
        from selenium import webdriver
        from external_form_controls import attach_missing_documents, progress_state

        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(options=opts)
        try:
            html = """<label for=resume>Resume</label><input id=resume type=file>
              <div id=cover-heading>Cover letter</div>
              <label aria-labelledby=cover-heading><input type=file data-testid=input-cover_letter>Drop a PDF</label>
              <script>window.uploads=0;document.querySelectorAll('input').forEach(e=>e.onchange=()=>{
                window.uploads++;const p=document.createElement('p');p.textContent=e.files[0].name;document.body.append(p);
                if(e.matches('[data-testid=input-cover_letter]')){
                  const chip=document.createElement('div');
                  chip.setAttribute('aria-label','Preview file: test_c...pdf');
                  e.parentElement.append(chip);
                  p.remove();
                  e.replaceWith(e.cloneNode());
                }
              });</script>"""
            driver.get("data:text/html," + quote(html))
            with tempfile.TemporaryDirectory() as folder:
                paths = {
                    kind: str(Path(folder) / f"test_{kind}.pdf")
                    for kind in ("resume", "cover")
                }
                for path in paths.values():
                    Path(path).write_bytes(b"%PDF-1.4\n%%EOF")
                attempts = set()
                self.assertTrue(
                    attach_missing_documents(
                        driver, progress_state(driver), paths, attempts
                    )[0]
                )
                state = progress_state(driver)
                self.assertTrue(
                    all(
                        Path(path).name in state["attached_files"]
                        for path in paths.values()
                    )
                )
                self.assertFalse(
                    attach_missing_documents(driver, state, paths, attempts)[0]
                )
                self.assertEqual(driver.execute_script("return window.uploads"), 2)
        finally:
            driver.quit()

    @unittest.skipUnless(os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in")
    def test_long_pdf_uses_short_upload_name_and_keeps_identical_bytes_available(self):
        from selenium import webdriver
        from external_form_controls import attach_missing_documents, attachment_present, cleanup_upload_staging, progress_state

        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(options=opts)
        try:
            html = """<label for=resume>Resume</label><input id=resume type=file
              onchange="if(this.files[0].name.length>20){this.value='';alert('File name is too long');}">"""
            driver.get("data:text/html," + quote(html))
            with tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / "Applicant_Company_Very_Long_Job_Title_resume.pdf"
                original = b"%PDF-1.4\n%%EOF"
                source.write_bytes(original)
                paths = {"resume": str(source)}
                self.assertTrue(attach_missing_documents(driver, progress_state(driver), paths, set())[0])
                state = progress_state(driver)
                self.assertTrue(attachment_present(source, "resume", state["attached_files"]))
                self.assertNotIn(source.name, state["attached_files"])
                self.assertFalse(attach_missing_documents(driver, state, paths, set())[0])
                staged = Path(driver._external_upload_staging.name)
                self.assertEqual(driver.execute_async_script(
                    "document.getElementById('resume').files[0].text().then(arguments[0]);"
                ), original.decode())
                self.assertEqual(source.read_bytes(), original)
        finally:
            driver.quit()
            cleanup_upload_staging(driver)
        self.assertFalse(staged.exists())

    def test_new_snapshot_numbers_do_not_reassign_old_refs(self):
        result = rebind_captured_refs(
            {"s1ax4": field(1)}, {"s1ax4": field(2, "Salary"), "s1ax7": field(1)}
        )
        self.assertEqual(result["s1ax4"]["backend_node_id"], 1)
        self.assertEqual(set(result), {"s1ax4"})

    def test_react_replacement_preserves_unique_semantic_identity(self):
        result = rebind_captured_refs({"s1ax4": field(1)}, {"s1ax7": field(8)})
        self.assertEqual(result["s1ax4"]["backend_node_id"], 8)

    def test_changed_question_on_same_node_is_invalid(self):
        result = rebind_captured_refs(
            {"s1ax4": field(1)}, {"s1ax4": field(1, "Salary")}
        )
        self.assertIn("invalid_reason", result["s1ax4"])

    def test_repeated_choice_never_rebinds_to_a_different_question(self):
        choice = dict(role="radio", name="Yes", option_name="Yes",
                      group_name="Authorized to work?", backend_node_id=1)
        for backend_node in (1, 2):
            replacement = dict(choice, group_name="Require sponsorship?",
                               backend_node_id=backend_node)
            result = rebind_captured_refs({"s1ax4": choice}, {"s1ax7": replacement})
            self.assertIn("invalid_reason", result["s1ax4"])

    def test_duplicate_replacements_and_tombstones_cannot_be_reused(self):
        result = rebind_captured_refs(
            {"s1ax4": field(1)}, {"s1ax2": field(2), "s1ax3": field(3)}
        )
        self.assertIn("invalid_reason", result["s1ax4"])
        self.assertIn(
            "invalid_reason", rebind_captured_refs(result, {"new": field(1)})["s1ax4"]
        )

    def test_headed_and_headless_external_use_same_verified_executor(self):
        for headless in (True, False):
            with (
                patch.object(
                    vad, "execute_background_action", return_value=(True, "verified")
                ) as execute,
                patch.object(vad, "_execute_paste") as legacy,
            ):
                self.assertTrue(
                    vad._dispatch_hand_action(
                        None,
                        {"action": "paste"},
                        lambda _: None,
                        {
                            "external_observation_broker": True,
                            "background_only": headless,
                        },
                    )[0]
                )
                execute.assert_called_once()
                legacy.assert_not_called()

    @unittest.skipUnless(
        os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in"
    )
    def test_paraphrased_ref_fills_original_node_and_refuses_stale_handle(self):
        from selenium import webdriver
        from external_form_controls import execute_background_action

        opts = webdriver.ChromeOptions()
        opts.add_argument("--headless=new")
        driver = webdriver.Chrome(options=opts)
        try:
            driver.get(
                "data:text/html,"
                + quote(
                    f'<label for="onsite">{QUESTION}</label><input id="onsite"><label for="salary">Salary</label><input id="salary">'
                )
            )
            _, captured = vad._cdp_accessibility_snapshot(driver, log=lambda _: None)
            ref = next(
                key for key, item in captured.items() if item["name"] == QUESTION
            )
            # Change DOM order and replace React's original input before executing the plan.
            driver.execute_script(
                "const e=document.querySelector('#onsite');e.replaceWith(e.cloneNode());document.body.prepend(document.querySelector('#salary'));"
            )
            _, live = vad._cdp_accessibility_snapshot(driver, log=lambda _: None)
            refs = rebind_captured_refs(captured, live)
            action = dict(
                action="paste",
                ref=ref,
                target_desc="Onsite work ability textbox",
                text="Available onsite from December 1, 2026.",
            )
            ok, reason = vad._ground_external_action(
                driver, action, refs, lambda _: None
            )
            self.assertTrue(ok, reason)
            ok, reason = execute_background_action(driver, action, {})
            self.assertTrue(ok, reason)
            self.assertEqual(
                driver.execute_script("return document.querySelector('#onsite').value"),
                action["text"],
            )
            self.assertEqual(
                driver.execute_script("return document.querySelector('#salary').value"),
                "",
            )
            driver.execute_script(
                "const e=document.querySelector('#onsite');e.replaceWith(e.cloneNode());"
            )
            self.assertFalse(execute_background_action(driver, action, {})[0])
        finally:
            driver.quit()

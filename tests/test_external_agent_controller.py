import inspect
import json
import os
import re
from contextlib import ExitStack
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import external_agent_controller as broker
import visual_apply_driver as vad


class BrokerTests(unittest.TestCase):
    def test_workday_screen_context_preserves_exact_password_identity(self):
        self.assertEqual(vad._external_target_label("Password input field on Sign In screen"), "password")
        self.assertEqual(vad._external_target_label("Verify New Password input field on Create Account page"),
                         "verify new password")

    def test_auth_modal_suffix_preserves_exact_button_identity(self):
        self.assertEqual(vad._external_target_label("Sign In button inside modal"), "sign in")
        self.assertEqual(vad._external_target_label("Create Account link in the dialog"), "create account")
        self.assertEqual(vad._external_target_label("Create Account button on Workday registration page"), "create account")

    def test_structured_call_rejects_stale_ids_batches_and_private_arguments(self):
        self.agent.tool_request()
        call = {"tool": "browser_action", "call_id": self.agent.call_id,
                "actions": [{"action": "click", "ref": "s1ax3", "target_desc": "Next"}]}
        self.assertEqual(self.agent.receive_tool_call(call, required=True), (call["actions"][0], ""))
        for invalid in (
            dict(call, call_id="old"),
            dict(call, actions=call["actions"] * 2),
            dict(call, actions=[dict(call["actions"][0], allow_password=True)]),
            dict(call, actions=[dict(call["actions"][0], x="50")]),
            {"actions": call["actions"]},
        ):
            action, error = self.agent.receive_tool_call(invalid, required=True)
            self.assertIsNone(action)
            self.assertTrue(error)

    def test_only_fresh_browser_legacy_call_can_be_associated_locally(self):
        self.agent.tool_request()
        action = {"action": "paste", "target_desc": "Phone", "text": "12345"}
        payload = {"actions": [action]}
        self.assertEqual(self.agent.receive_tool_call(
            payload, required=True, fresh=True
        ), (action, ""))
        for rejected in (dict(payload, call_id="stale", tool="browser_action"),
                         {"actions": [action, action]}):
            self.assertIsNone(self.agent.receive_tool_call(
                rejected, required=True, fresh=True
            )[0])
        self.assertIsNone(self.agent.receive_tool_call(payload, required=True)[0])

    def test_prompt_requests_verbatim_labels_and_one_action(self):
        rules = self.agent.prompt_rules()
        self.assertIn("copy its exact label into target_desc", rules)
        self.assertIn("copy that ref's label verbatim", rules)
        self.assertIn("Return one action.", rules)

    def test_manual_mode_allows_filling_and_navigation_but_not_final_submit(self):
        for action in ({"action": "paste", "target_desc": "Phone", "text": "123"},
                       {"action": "upload", "file": "resume"},
                       {"action": "click", "target_desc": "Apply now button"},
                       {"action": "click", "target_desc": "Create account link"},
                       {"action": "click", "target_desc": "Next"}):
            self.assertEqual(broker.manual_review_reason(action), ("", ""))
        for name in ("Submit application", "Finish", "Send application", "Complete my application"):
            self.assertEqual(broker.manual_review_reason({"action": "click", "target_desc": name})[0], "paused_before_submit")

    def test_manual_mode_hands_off_new_credentials_and_legal_consent(self):
        for action in ({"action": "paste", "text": "{{NEW_ACCOUNT_PASSWORD}}"},
                       {"action": "click", "target_desc": "I agree to the terms"},
                       {"action": "key", "key": "Enter"}):
            self.assertEqual(broker.manual_review_reason(action)[0], "needs_user")

    def test_authorized_configured_password_does_not_authorize_submit(self):
        action = {"action": "paste", "text": "{{NEW_ACCOUNT_PASSWORD}}", "_preflight_info": {"input_type": "password"}}
        self.assertEqual(broker.manual_review_reason(action, configured_password_authorized=True), ('', ''))
        self.assertEqual(broker.manual_review_reason({'action': 'click', 'target_desc': 'Submit application'}, configured_password_authorized=True)[0], 'paused_before_submit')

    def setUp(self):
        self.agent = broker.ExternalAgentController()
        self.state = broker.Observation("form-state", "job-tab")
        self.agent.bind(self.state, self.state)

    def test_capture_must_be_consistent(self):
        self.assertFalse(self.agent.bind(self.state, broker.Observation("changed", "job-tab")))
        self.assertIsNone(self.agent.expected)

    def test_capture_ignores_noninteractive_text_but_not_control_or_view_changes(self):
        parts = tuple((key,key) for key in ('url','document','title','viewport','tabs','controls'))
        before = broker.Observation('before','job-tab',parts + (('elements','old status'),))
        after = broker.Observation('after','job-tab',parts + (('elements','new status'),))
        self.assertTrue(self.agent.bind(before,after))
        for key in ('url','document','title','viewport','tabs','controls'):
            changed=tuple((k,'changed' if k==key else v) for k,v in after.components)
            self.assertFalse(self.agent.bind(before,broker.Observation('changed','job-tab',changed)))

    def test_missing_observation_fails_closed_and_is_bounded(self):
        for _ in range(6):
            self.assertFalse(self.agent.bind(None, None))
        self.assertTrue(self.agent.exhausted)

    def test_changed_tab_or_state_invalidates_plan(self):
        for state in (None, broker.Observation("form-state", "gemini-tab"),
                      broker.Observation("changed-fields", "job-tab")):
            self.assertFalse(self.agent.current(state))

    def test_independent_verified_fills_can_continue(self):
        for i in range(12):
            self.assertTrue(self.agent.current(self.agent.expected))
            self.assertFalse(broker.action_boundary({"action": "paste"}))
            self.agent.after_action(broker.Observation(str(i), "job-tab"))
        self.assertEqual(self.agent.expected.digest, "11")

    def test_mutation_after_a_fill_cancels_remaining_plan(self):
        self.agent.after_action(broker.Observation("filled", "job-tab"))
        self.assertFalse(self.agent.current(broker.Observation("popup", "job-tab")))

    def test_same_document_can_refresh_targets_but_navigation_cannot(self):
        parts = (("url", "url-a"), ("document", "doc-a"), ("title", "title-a"), ("elements", "old"))
        self.agent.expected = broker.Observation("old", "job-tab", parts)
        current = broker.Observation("new", "job-tab", parts[:-1] + (("elements", "new"),))
        self.assertTrue(self.agent.can_retarget(current))
        for key in ('url', 'document', 'title'):
            changed = tuple((k, 'different' if k == key else v) for k, v in parts)
            self.assertFalse(self.agent.can_retarget(broker.Observation('new', 'job-tab', changed)))
        self.assertFalse(self.agent.can_retarget(broker.Observation('new', 'other-tab', parts)))

    def test_repeated_noop_plan_ignores_ref_churn_but_allows_os_recovery(self):
        for i, expected in enumerate(("execute", "execute", "replan", "stop")):
            action = {"action": "click", "target_desc": "Next", "ref": f"s1ax{i}",
                      "method": "cdp", "x": i * 100}
            self.assertEqual(self.agent.accept_plan([action]), expected)
        self.assertEqual(self.agent.accept_plan([dict(action, method='os')]), 'execute')

    def test_actual_progress_allows_same_action_on_new_step(self):
        for i in range(10):
            self.agent.after_action(broker.Observation(str(i), "job-tab"))
            self.assertEqual(self.agent.accept_plan([{"action": "click", "target_desc": "Next"}]), "execute")

    def test_noop_budget_survives_layout_changes(self):
        action = {"action": "click", "target_desc": "Next"}
        states = [
            broker.Observation(str(i), "job-tab",
                               (("control_state", "same-form"), ("viewport", str(i))))
            for i in range(4)
        ]
        self.agent.bind(states[0], states[0])
        for state in states[1:3]:
            self.assertEqual(self.agent.accept_plan([action]), "execute")
            self.assertIn("no change", self.agent.after_action(state, verb="click"))
        self.assertEqual(self.agent.accept_plan([action]), "replan")

    def test_failed_and_unobservable_actions_feed_next_prompt(self):
        self.assertIn("failed verification", self.agent.after_action(self.state, verb="type", ok=False))
        self.assertIn("failed verification", self.agent.prompt_rules())
        self.assertIn("could not be observed", self.agent.after_action(None, verb="click"))
        self.assertEqual(self.agent.replans, 2)

    def test_only_field_fills_and_checks_are_batchable(self):
        for verb in ("select", "upload", "key", "switch_tab", "browser_autofill", "scroll"):
            self.assertTrue(broker.action_boundary({"action": verb}))
        self.assertTrue(broker.action_boundary({"action": "click", "target_desc": "Dropdown"}))
        self.assertFalse(broker.action_boundary({"action": "click", "_preflight_info": {"role": "checkbox"}}))

    def test_rejects_code_local_urls_arbitrary_uploads_and_system_keys(self):
        for action in ({"action": "execute_js", "text": "alert(1)"},
                       {"action": "navigate", "url": "javascript:alert(1)"},
                       {"action": "url", "text": "file:///C:/private.txt"},
                       {"action": "open_tab", "url": "https://[invalid"},
                       {"action": "upload", "file": "C:/private.txt"},
                       {"action": "key", "key": "Alt+F4"}):
            self.assertFalse(broker.permitted_action(action)[0], action)
        self.assertTrue(broker.permitted_action({"action": "upload", "file": "resume"})[0])
        self.assertTrue(broker.permitted_action({"action": "open_tab", "url": "https://example.test/apply"})[0])

    def test_observer_returns_only_digest_and_tab(self):
        driver = MagicMock(current_window_handle="tab")
        driver.execute_script.return_value = {"viewport": [960, 800], "elements": ["private-value"]}
        observation = broker.observe(driver)
        self.assertNotIn("private-value", repr(observation))
        self.assertEqual(len(observation.digest), 64)

    def test_external_capture_uses_browser_pixels_not_desktop_crop(self):
        driver = MagicMock()
        driver.get_screenshot_as_png.return_value = b"test-png-bytes"
        import base64
        self.assertEqual(base64.b64decode(vad._grab_external_viewport_screenshot(driver)), b"test-png-bytes")
        driver.get_screenshot_as_png.assert_called_once()

    def test_cdp_tab_verifies_focus_change(self):
        driver = MagicMock()
        driver.execute_script.side_effect = ["email", "phone"]
        self.assertTrue(broker.execute_browser_key(driver, {"key": "Tab"})[0])
        events = driver.execute_cdp_cmd.call_args_list
        self.assertEqual([x.args[1]["type"] for x in events], ["keyDown", "keyUp"])

    def test_tab_navigation_does_not_use_global_keyboard(self):
        driver = MagicMock(current_window_handle="job")
        driver.window_handles = ["job", "other"]
        self.assertTrue(broker.execute_browser_navigation(driver, {"action": "open_tab", "url": "https://example.test/apply"})[0])
        driver.switch_to.new_window.assert_called_once_with("tab")
        driver.get.assert_called_once_with("https://example.test/apply")
        self.assertFalse(broker.execute_browser_navigation(driver, {"action": "switch_tab", "tab": 9})[0])

    def test_last_tab_cannot_be_closed(self):
        driver = MagicMock(current_window_handle="job")
        driver.window_handles = ["job"]
        self.assertFalse(broker.execute_browser_navigation(driver, {"action": "close_tab"})[0])
        driver.close.assert_not_called()

    def test_external_dispatch_does_not_use_legacy_os_navigation(self):
        with (patch.object(vad, "_execute_open_tab") as legacy,
              patch.object(vad, "execute_browser_navigation", return_value=(True, "browser")) as browser):
            action = {"action": "open_tab", "url": "https://example.test/apply"}
            self.assertTrue(vad._dispatch_hand_action(None, action, print, {"external_observation_broker": True})[0])
            browser.assert_called_once()
            legacy.assert_not_called()

    def test_uncertain_enter_is_not_replayed(self):
        driver = MagicMock()
        driver.execute_cdp_cmd.side_effect = RuntimeError("connection dropped")
        self.assertFalse(broker.execute_browser_key(driver, {"key": "Enter"})[0])
        self.assertEqual(driver.execute_cdp_cmd.call_count, 2)

    def test_easy_apply_key_dispatch_is_unchanged(self):
        with (patch.object(vad, "_execute_key", return_value=(True, "OS")) as os_key,
              patch.object(vad, "execute_browser_key", return_value=(True, "CDP")) as cdp_key):
            self.assertEqual(vad._dispatch_hand_action(None, {"action": "key", "key": "Tab"}, print,
                                                      {"easy_apply": True}), (True, "OS"))
            os_key.assert_called_once()
            cdp_key.assert_not_called()

    def test_production_loop_installs_external_only_guard_before_executor(self):
        source = inspect.getsource(vad.run_visual_apply)
        self.assertIn("None if easy_apply else ExternalAgentController()", source)
        self.assertLess(source.index("_controller.current(_live_observation)"), source.index("_execute_hand_action(driver, action"))
        self.assertIn("_controller.accept_plan(actions)", source)
        self.assertIn("and easy_apply\n                and _nav_kind", source)


@unittest.skipUnless(os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in")
class LocalChromeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from selenium import webdriver
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        options.add_argument("--window-size=960,900")
        cls.driver = webdriver.Chrome(options=options)

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()

    def load(self):
        self.driver.get("data:text/html;charset=utf-8," + quote("""
            <title>Local Application</title><label for=email>Email</label><input id=email>
            <label for=phone>Phone</label><input id=phone>
            <select aria-label=Country><option>USA</option><option>India</option></select>
            <button onclick="document.querySelector('input').disabled=true">Next</button>
            <div id=popup></div><input type=password value=secret-test-only>
        """))

    def test_real_focus_and_checked_state_count_as_progress(self):
        self.load()
        self.driver.execute_script("document.getElementById('phone').type='checkbox';")
        agent = broker.ExternalAgentController()
        before = broker.observe(self.driver)
        self.assertTrue(agent.bind(before, before))
        self.driver.find_element("id", "email").click()
        self.assertEqual(agent.after_action(broker.observe(self.driver), verb="click"), "")
        self.driver.find_element("id", "phone").click()
        self.assertEqual(agent.after_action(broker.observe(self.driver), verb="click"), "")
        self.driver.find_element("id", "phone").click()
        self.assertEqual(agent.after_action(broker.observe(self.driver), verb="click"), "")

    def test_real_capture_detects_value_label_popup_zoom_and_tab_changes(self):
        self.load()
        before = broker.observe(self.driver)
        self.assertIsNotNone(before)
        for script in ("document.getElementById('email').value='local@example.test'",
                       "document.querySelector('label').textContent='Legal name'",
                       "document.getElementById('popup').innerHTML='<div role=dialog>Consent</div>'",
                       "document.body.style.zoom='0.8'"):
            self.driver.execute_script(script)
            after = broker.observe(self.driver)
            self.assertNotEqual(before, after)
            before = after
        tab = self.driver.current_window_handle
        self.driver.switch_to.new_window("tab")
        try:
            self.assertNotEqual(before, broker.observe(self.driver))
        finally:
            self.driver.close()
            self.driver.switch_to.window(tab)

    def test_real_browser_keys_target_correct_focused_field(self):
        self.load()
        self.driver.execute_script("document.getElementById('email').focus()")
        self.assertTrue(broker.execute_browser_key(self.driver, {"key": "Tab"})[0])
        self.assertEqual(self.driver.execute_script("return document.activeElement.id"), "phone")
        self.assertTrue(broker.execute_browser_key(self.driver, {"key": "Shift+Tab"})[0])
        self.assertEqual(self.driver.execute_script("return document.activeElement.id"), "email")

    def test_focus_only_changes_do_not_discard_named_target_plan(self):
        self.load()
        self.driver.execute_script("document.getElementById('email').focus()")
        before = broker.observe(self.driver)
        self.driver.execute_script("document.getElementById('phone').focus()")
        self.assertEqual(before, broker.observe(self.driver))
        self.driver.execute_script("document.getElementById('phone').value='changed'")
        self.assertNotEqual(before, broker.observe(self.driver))

    def test_password_presence_changes_without_exposing_secret(self):
        self.load()
        before = broker.observe(self.driver)
        self.driver.execute_script("document.querySelector('[type=password]').value=''")
        self.assertNotEqual(before, broker.observe(self.driver))
        self.assertNotIn('secret-test-only', repr(before))

    def test_browser_switch_uses_explicit_tab_not_desktop_focus(self):
        self.load()
        first = self.driver.current_window_handle
        self.driver.switch_to.new_window("tab")
        second = self.driver.current_window_handle
        self.driver.get("data:text/html,<title>Second local tab</title><input id=second>")
        try:
            index = self.driver.window_handles.index(first) + 1
            ok, message = broker.execute_browser_navigation(self.driver, {"action": "switch_tab", "tab": index})
            self.assertTrue(ok, message)
            self.assertEqual(self.driver.current_window_handle, first)
        finally:
            self.driver.switch_to.window(second)
            self.driver.close()
            self.driver.switch_to.window(first)

    def test_real_open_and_close_tab_against_local_http_server(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<title>Local tab application</title><input>")

            def log_message(self, *args):
                pass

        self.load()
        first = self.driver.current_window_handle
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/apply"
            self.assertTrue(broker.execute_browser_navigation(self.driver, {"action": "open_tab", "url": url})[0])
            self.assertEqual(self.driver.current_url, url)
            self.assertNotEqual(self.driver.current_window_handle, first)
            self.assertTrue(broker.execute_browser_navigation(self.driver, {"action": "close_tab"})[0])
            self.assertEqual(self.driver.current_window_handle, first)
        finally:
            if self.driver.current_window_handle != first:
                self.driver.close()
                self.driver.switch_to.window(first)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def run_local_loop(self, ask, max_turns=1, job_context=None, saved_credential=False,
                       structured=False, settle=None, credentials=None):
        with ExitStack() as stack:
            if ask is not None and not structured:
                stack.enter_context(patch(
                    "external_api_planner.external_planner", return_value=(ask, False)
                ))
            for name, result in (
                ("_has_saved_site_credential", saved_credential),
                ("_credential_values_for_applicant", credentials or {}),
                ("_click_visible_auth_control_os", False), ("_maybe_enter_embedded_ats_iframe", False),
                ("_auto_accept_cookie_banners", None), ("_scroll_apply_cta_into_view", None),
                ("_settle_after_action", None), ("_wait_for_page_load", True),
                ("_apply_adaptive_zoom", 1.0), ("_save_trace_screenshot", None),
                ("_find_native_file_dialog", None),
            ):
                if name == "_settle_after_action" and settle is not None:
                    stack.enter_context(patch.object(vad, name, side_effect=settle))
                else:
                    stack.enter_context(patch.object(vad, name, return_value=result))
            stack.enter_context(patch.object(vad.eas, "_foreground_browser_global"))
            stack.enter_context(patch.dict(os.environ, {"AUTO_APPLY_CDP_INPUT_PRIMARY": "1",
                                                       "AUTO_APPLY_EXTERNAL_PLANNER": "browser"}))
            return vad.run_visual_apply(self.driver, ask, self.driver.current_url,
                                        "Local test applicant", max_turns=max_turns,
                                        job_context=job_context, log=lambda _: None)

    def test_production_loop_refuses_changed_target_after_refresh(self):
        self.load()

        def delayed_reply(*args):
            self.driver.execute_script("document.querySelector('label').textContent='Legal name'")
            return json.dumps({"actions": [{"action": "paste", "target_desc": "Email", "text": "test@example.test"}]})

        with patch.object(vad, "_execute_hand_action") as execute:
            self.assertEqual(self.run_local_loop(delayed_reply), "stuck")
            execute.assert_not_called()
        self.assertFalse(self.driver.execute_script("return document.getElementById('email').disabled"))

    def test_credential_screen_does_not_trigger_final_application_review(self):
        self.load()
        with patch("external_application_replay.submit_reviewed_application") as final_review:
            self.run_local_loop(
                lambda *args: json.dumps({"actions": [{"action": "click", "target_desc": "Next"}]}),
                credentials={"{{LOGIN_EMAIL}}": "local-test@example.test"},
            )
        final_review.assert_not_called()

    def test_saved_account_never_repeats_create_account_submission(self):
        self.load()
        self.driver.execute_script("const b=document.querySelector('button');b.textContent='Create Account';b.onclick=()=>window.repeatedSignup=true;")
        def reply(*args):
            return json.dumps({'actions':[{'action':'click','target_desc':'Create Account'}]})
        self.run_local_loop(reply, saved_credential=True)
        self.assertFalse(self.driver.execute_script('return !!window.repeatedSignup'))

    def test_production_loop_retargets_after_unrelated_label_update(self):
        self.load()
        def delayed_reply(*args):
            self.driver.execute_script("document.querySelector('label').textContent='Legal name'")
            return json.dumps({"actions": [{"action": "paste", "target_desc": "Phone", "text": "1234567890"}]})
        self.run_local_loop(delayed_reply)
        self.assertEqual(self.driver.execute_script("return document.getElementById('phone').value"), '1234567890')

    def test_headless_flow_marks_persistent_interstitial_for_review_without_planning(self):
        self.load()
        self.driver.execute_script(
            "document.title='Just a moment...'; document.body.innerHTML='<div id=cf-challenge-running></div>'"
        )
        def unexpected_plan(*args):
            self.fail("The form planner should not receive an interstitial.")

        self.assertEqual(self.run_local_loop(unexpected_plan), "needs_user")
        self.assertIn("Cloudflare verification", vad.run_visual_apply.last_review_reason)

    def test_production_loop_fills_two_fields_then_verifies_local_confirmation(self):
        self.load()
        self.driver.execute_script("document.querySelector('button').onclick=()=>{window.submittedValues=[document.getElementById('email').value,document.getElementById('phone').value];document.body.innerHTML='<h1>Application submitted</h1>'}")
        calls = []

        def reply(prompt, *args):
            calls.append(prompt)
            plan = [
                {"action": "paste", "target_desc": "Email", "text": "local@example.test"},
                {"action": "paste", "target_desc": "Phone", "text": "1234567890"},
                {"action": "click", "target_desc": "Next"},
            ]
            return json.dumps({"actions": plan[len(calls) - 1:]})

        saved_path = r"C:\Private\Applicant\resume.pdf"
        with patch.object(vad, "_execute_hand_action", wraps=vad._execute_hand_action) as execute:
            self.assertEqual(self.run_local_loop(
                reply, max_turns=4, job_context={"tailored_resume_path": saved_path}
            ), "done")
            self.assertEqual(execute.call_count, 3)
        self.assertEqual(len(calls), 3)
        self.assertIn("EXTERNAL OBSERVE-ACT CONTRACT", calls[0])
        self.assertIn("LOCAL DOCUMENTS AVAILABLE: resume", calls[0])
        self.assertNotIn(saved_path, calls[0])
        self.assertEqual(self.driver.execute_script("return window.submittedValues"), ["local@example.test", "1234567890"])

    def test_structured_browser_loop_reads_back_success_and_rejects_stale_call(self):
        self.load()
        call_ids = []
        settle_values = []

        def settle(driver, *args, **kwargs):
            settle_values.append(driver.find_element("id", "phone").get_property("value"))

        def ask(prompt, *args):
            protocol = prompt.split("BROWSER TOOL PROTOCOL")[-1]
            self.assertNotIn("batch EVERY visible empty field", prompt)
            call_id = re.search(r'"call_id": "([0-9a-f]{16})"', protocol).group(1)
            tool_result = json.loads(protocol.split("Previous tool result: ")[-1])
            call_ids.append(call_id)
            label, value = "Email", "structured@example.test"
            if len(call_ids) > 1:
                label, value = "Phone", "1234567890"
                self.assertEqual(tool_result["call_id"], call_ids[-2])
                self.assertEqual(tool_result["status"], "verified" if len(call_ids) == 2 else "rejected")
                self.assertNotIn("structured@example.test", json.dumps(tool_result))
            ref = re.search(r'textbox "' + label + r'" \[ref=(s1ax\d+)\]', prompt).group(1)
            return json.dumps({
                "tool": "browser_action",
                "call_id": call_ids[0] if len(call_ids) == 2 else call_id,
                "actions": [{"action": "paste", "ref": ref, "target_desc": label, "text": value}],
            })

        with (patch("external_api_planner.planner_settings", return_value=("auto", "gemini-test")),
              patch("planner_provider_pool.ProviderPool._plan_with_apis",
                    side_effect=AssertionError("The browser can recover without calling an API")),
              patch.object(vad, "_execute_hand_action", wraps=vad._execute_hand_action) as execute):
            self.run_local_loop(ask, max_turns=3, structured=True, settle=settle)
        self.assertEqual(len(set(call_ids)), 3)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(self.driver.find_element("id", "email").get_property("value"), "structured@example.test")
        self.assertEqual(self.driver.find_element("id", "phone").get_property("value"), "1234567890")
        self.assertTrue(settle_values)
        self.assertNotIn("1234567890", settle_values)

    def test_structured_browser_protocol_retries_before_api_fallback(self):
        self.load()
        calls = []

        def email_action(prompt):
            ref = re.search(r'textbox "Email" \[ref=(s1ax\d+)\]', prompt).group(1)
            return {"action": "paste", "ref": ref, "target_desc": "Email",
                    "text": "fallback@example.test"}

        def browser(prompt, *args):
            calls.append("browser")
            return json.dumps({"tool": "browser_action", "call_id": "stale",
                               "actions": [email_action(prompt)]})

        def api(prompt, *args):
            calls.append("api")
            self.assertIn('"status": "rejected"', prompt)
            return json.dumps({"actions": [email_action(prompt)]})

        with (patch("external_api_planner.planner_settings", return_value=("auto", "gemini-test")),
              patch("planner_provider_pool.ProviderPool._plan_with_apis", side_effect=api),
              patch.object(vad, "_execute_hand_action", wraps=vad._execute_hand_action) as execute):
            self.run_local_loop(browser, max_turns=3, structured=True)
        self.assertEqual(calls, ["browser", "browser", "api"])
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.driver.find_element("id", "email").get_property("value"), "fallback@example.test")

    def test_acknowledged_browser_reply_repairs_ref_only_for_exact_focused_field(self):
        self.driver.get("data:text/html," + quote("""
            <title>Local Application</title>
            <label for=other>Other field</label><input id=other>
            <label for=answer>Project highlight</label><input id=answer required>
        """))

        def browser(prompt, *args):
            wrong_ref = re.search(r'textbox "Other field" \[ref=(s1ax\d+)\]', prompt).group(1)
            return broker.FreshBrowserReply(json.dumps({
                "actions": [{"action": "paste", "target_desc": "Project highlight",
                             "ref": wrong_ref, "text": "Verified entry"}],
            }))

        with (patch("external_api_planner.planner_settings", return_value=("auto", "gemini-test")),
              patch("planner_provider_pool.ProviderPool._plan_with_apis",
                    side_effect=AssertionError("The acknowledged browser reply should be usable"))):
            self.run_local_loop(browser, max_turns=2, structured=True,
                                job_context={"auto_submit": False})
        self.assertEqual(self.driver.find_element("id", "answer").get_property("value"), "Verified entry")
        self.assertEqual(self.driver.find_element("id", "other").get_property("value"), "")

    def test_acknowledged_browser_reply_without_ref_uses_unique_live_button(self):
        self.load()

        def browser(*args):
            return broker.FreshBrowserReply(json.dumps({
                "actions": [{"action": "click", "target_desc": "Next"}],
            }))

        with (patch("external_api_planner.planner_settings", return_value=("auto", "gemini-test")),
              patch("planner_provider_pool.ProviderPool._plan_with_apis",
                    side_effect=AssertionError("The browser reply has a unique live target"))):
            self.run_local_loop(browser, max_turns=1, structured=True)
        self.assertFalse(self.driver.find_element("id", "email").is_enabled())

    def test_dry_run_fills_but_does_not_click_or_submit(self):
        self.load()
        actions = [
            {"action": "paste", "target_desc": "Email", "text": "dryrun@example.test"},
            {"action": "click", "target_desc": "Next"},
        ]
        replies = iter((actions, actions[1:]))
        with patch.object(vad, "_execute_hand_action", wraps=vad._execute_hand_action) as execute:
            self.assertEqual(self.run_local_loop(
                lambda *args: json.dumps({"actions": next(replies)}),
                max_turns=2, job_context={"dry_run": True}), "dry_run")
            self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.driver.execute_script("return document.getElementById('email').value"), "dryrun@example.test")
        self.assertFalse(self.driver.execute_script("return document.getElementById('email').disabled"))

    def test_manual_mode_stops_before_real_local_submit(self):
        self.load()
        self.driver.execute_script("document.querySelector('button').textContent='Submit application';document.querySelector('button').onclick=()=>{document.body.textContent='Application submitted'}")
        actions = [
            {"action": "paste", "target_desc": "Email", "text": "review@example.test"},
            {"action": "click", "target_desc": "Submit application"},
        ]
        replies = iter((actions, actions[1:]))
        with patch.object(vad, "_execute_hand_action", wraps=vad._execute_hand_action) as execute:
            self.assertEqual(self.run_local_loop(
                lambda *args: json.dumps({"actions": next(replies)}),
                max_turns=2, job_context={"auto_submit": False}), "paused_before_submit")
            self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.driver.execute_script("return document.getElementById('email').value"), "review@example.test")
        self.assertFalse(vad._looks_like_done(self.driver))

    def test_wrong_browser_field_falls_back_to_api_then_next_field_starts_with_browser(self):
        self.driver.get("data:text/html," + quote("""
            <title>Local Application</title>
            <label for=first>Project highlight</label><input id=first required>
            <label for=second>Learning goal</label><input id=second required>
        """))
        calls = []

        def answer(label, value):
            return json.dumps({"actions": [{"action": "paste", "target_desc": label, "text": value}]})

        class Planner:
            browser_first = True
            last_plan_source = ""

            def __call__(self, prompt, *args):
                self.last_plan_source = "browser"
                calls.append(("browser", prompt.split("ONLY FIELD THIS TURN: ")[-1].partition(".")[0]))
                if len(calls) == 2:
                    self_outer.assertIn("LOCAL REJECTION ON THIS FIELD:", prompt)
                    self_outer.assertIn("Action does not belong to the focused field.", prompt)
                return answer("Learning goal", "browser answer")

            def plan_after_target_rejection(self, prompt, *args):
                self.last_plan_source = "api"
                calls.append(("api", prompt.split("ONLY FIELD THIS TURN: ")[-1].partition(".")[0]))
                return answer("Project highlight", "verified recovery")

        self_outer = self
        with patch("external_api_planner.external_planner", return_value=(Planner(), True)):
            self.run_local_loop(None, max_turns=5)

        self.assertEqual(calls, [
            ("browser", '"Project highlight"'), ("browser", '"Project highlight"'),
            ("api", '"Project highlight"'),
            ("browser", '"Learning goal"'),
        ])
        self.assertEqual(self.driver.find_element("id", "first").get_property("value"), "verified recovery")
        self.assertEqual(self.driver.find_element("id", "second").get_property("value"), "browser answer")

    def test_rejected_optional_field_is_retried_on_browser_with_new_capture(self):
        self.load()
        screenshots = []

        def reply(prompt, screenshot, *_):
            screenshots.append(screenshot)
            self.assertTrue(screenshot)
            if len(screenshots) == 1:
                self.driver.execute_script("document.body.style.backgroundColor='rgb(180, 220, 245)'")
                ref = "s1ax999"
            else:
                self.assertIn('ONLY FIELD THIS TURN: "Phone"', prompt)
                self.assertIn("LOCAL REJECTION ON THIS FIELD:", prompt)
                ref = re.search(r'textbox "Phone" \[ref=(s1ax\d+)\]', prompt).group(1)
            return json.dumps({"actions": [{"action": "paste", "target_desc": "Phone",
                                           "ref": ref, "text": "1234567890"}]})

        with patch.object(vad, "_execute_hand_action", wraps=vad._execute_hand_action) as execute:
            self.run_local_loop(reply, max_turns=2)
        self.assertEqual(len(screenshots), 2)
        self.assertNotEqual(screenshots[0], screenshots[1])
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.driver.find_element("id", "phone").get_property("value"), "1234567890")
        self.assertEqual(self.driver.find_element("id", "email").get_property("value"), "")

    def test_api_can_complete_same_field_after_a_preparatory_click(self):
        self.driver.get("data:text/html," + quote("""
            <title>Local Application</title>
            <label for="answer">Project highlight</label><input id="answer" required>
        """))
        stages = []

        def response(action, **fields):
            return json.dumps({"actions": [{"action": action,
                                            "target_desc": "Project highlight", **fields}]})

        class Planner:
            browser_first = True
            last_plan_source = "browser"

            def __call__(self, prompt, *args):
                stages.append("browser")
                return response("paste", ref="s1ax999", text="Test answer")

            def plan_after_target_rejection(self, prompt, *args):
                self.last_plan_source = "api"
                stages.append("api")
                if stages.count("api") == 1:
                    return response("click")
                self_outer.assertIn("LAST VERIFIED FIELD RESULT:", prompt)
                return response("paste", text="Test answer")

        self_outer = self
        with patch("external_api_planner.external_planner", return_value=(Planner(), True)):
            self.run_local_loop(None, max_turns=5, job_context={"auto_submit": False})
        self.assertEqual(stages, ["browser", "browser", "api", "api"])
        self.assertEqual(self.driver.find_element("id", "answer").get_property("value"), "Test answer")


if __name__ == "__main__":
    unittest.main()

import unittest
import sys
import inspect
import os
import tempfile
import time
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import general_auto_apply as gaa


class _FakeSwitch:
    def __init__(self, driver):
        self.driver = driver

    def new_window(self, kind):
        assert kind == "tab"
        self.driver.handles.append("new")
        self.driver.current = "new"

    def window(self, handle):
        if handle not in self.driver.handles:
            raise RuntimeError(f"missing handle {handle}")
        self.driver.current = handle


class _FakeDriver:
    def __init__(self):
        self.handles = ["old"]
        self.current = "old"
        self.urls = {}
        self.switch_to = _FakeSwitch(self)

    @property
    def current_window_handle(self):
        return self.current

    @property
    def window_handles(self):
        return list(self.handles)

    @property
    def current_url(self):
        return self.urls.get(self.current, "")

    def get(self, url):
        self.urls[self.current] = url

    def close(self):
        self.handles.remove(self.current)
        self.current = self.handles[0] if self.handles else ""


class GeminiRecoveryTests(unittest.TestCase):
    def test_eligibility_uses_api_only_for_an_empty_quota_limited_reply(self):
        job = SimpleNamespace(company="Test employer", title="ML Intern",
                              description="A machine learning internship.", url="")
        for reply, limit, should_use_api in (("", "limit reached", True),
                                              ("", "", False),
                                              ("PASS: Browser decision", "limit reached", False),
                                              ("PASS:", "", False)):
            with self.subTest(reply=reply, limit=limit), patch.object(
                gaa, "_pending_gemini_ask", return_value=reply
            ) as browser, patch(
                "external_api_planner.GeminiAPIPlanner.eligibility_decision",
                return_value="FAIL: ROLE_MISMATCH: API decision",
            ) as api:
                browser._rate_limit_stop = limit
                result = gaa._gemini_pre_apply_check(None, job, None)
                self.assertEqual(api.called, should_use_api)
                self.assertEqual(result[0], bool(reply))
                self.assertEqual(result[1], "ROLE_MISMATCH" if should_use_api else (
                    "" if reply else "NO_DECISION"
                ))

    def test_headless_response_priority_and_bounded_limit_aware_retry(self):
        reply = '{"jobs":[]}'
        for outputs, notice, expected_calls, expected_reply in (
            ([reply], "limit resets", 1, reply),
            ([RuntimeError("no response")], "limit resets", 1, ""),
            ([RuntimeError("no response"), reply], "", 2, reply),
        ):
            client = MagicMock(side_effect=outputs)
            driver = MagicMock(session_id="test-transport")
            with (
                patch.dict(os.environ, {"AUTO_APPLY_BROWSER_ONLY": "1"}),
                patch.object(
                    gaa._pending_gemini_ask,
                    "_headless_clients",
                    {"test-transport": client},
                    create=True,
                ),
                patch.object(gaa, "_gemini_rate_limited", return_value=notice) as limit,
                patch.object(gaa, "_reload_gemini_chat") as reload,
            ):
                self.assertEqual(
                    gaa._pending_gemini_ask(driver, "Find jobs as JSON"), expected_reply
                )
                self.assertEqual(client.call_count, expected_calls)
                self.assertEqual(reload.call_count, expected_calls - 1)
                if outputs == [reply]:
                    limit.assert_not_called()

    def test_discovery_rejects_the_malformed_greenhouse_link_from_latest_log(self):
        self.assertEqual(
            gaa._normalize_discovered_job_url(
                "https://boards.greenhouse.io/scaleai/jobs/rag-engineer-coop"
            ),
            "",
        )
        self.assertEqual(
            gaa._normalize_discovered_job_url(
                "https://job-boards.greenhouse.io/example/jobs/12345"
            ),
            "https://job-boards.greenhouse.io/example/jobs/12345",
        )

    def test_actual_ashby_response_survives_discovery_validation(self):
        url = "https://jobs.ashbyhq.com/bjakcareer/00f1597f-1059-4d3f-b20e-f2aeaa828278"
        self.assertEqual(gaa._normalize_discovered_job_url(url), url)
        self.assertEqual(
            gaa._normalize_discovered_job_url(url + "/application"),
            url + "/application",
        )
        self.assertEqual(
            gaa._normalize_discovered_job_url("https://jobs.ashbyhq.com/bjakcareer"), ""
        )
        applicant = MagicMock(data={})
        for method in ("profile", "work_auth", "preferences", "answers"):
            getattr(applicant, method).return_value = {}
        reply = (
            '{"jobs":[{"title":"LLM Application Engineer","company":"Bjak","url":"'
            + url
            + '","season_or_start":"Spring 2027 internship",'
            '"degree_eligibility":"Master\'s students graduating May 2027",'
            '"work_authorization":"No citizenship or clearance restriction stated",'
            '"why_qualified":"Spring 2027 LLM role, master\'s eligible"}]}'
        )
        with patch.object(gaa, "_save_discovered_job_links"):
            jobs = gaa._ask_gemini_for_qualified_job_links(
                None,
                applicant,
                set(),
                1,
                batch_size=1,
                ask=MagicMock(return_value=reply),
            )
        self.assertEqual([job.url for job in jobs], [url])

    def test_external_jd_command_has_a_deadline_and_restores_previous_timeout(self):
        driver = MagicMock()
        driver.command_executor._client_config.timeout = 25
        observed = []

        def fail(_script):
            observed.append(driver.command_executor._client_config.timeout)
            raise TimeoutError("browser did not answer")

        driver.execute_script.side_effect = fail
        self.assertEqual(gaa._extract_external_jd_local(driver), "")
        self.assertEqual(observed, [8])
        self.assertEqual(driver.command_executor._client_config.timeout, 25)

    def test_unfinished_application_keeps_all_existing_pdfs_for_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [
                Path(tmp) / name for name in ("resume.pdf", "cover.pdf", "combined.pdf")
            ]
            for path in paths:
                path.write_bytes(b"test document")
            docs = SimpleNamespace(
                resume_pdf=paths[0], cover_pdf=paths[1], combined_pdf=paths[2]
            )
            with patch.object(gaa, "_active_resume_session", None):
                gaa._finish_rcm_and_prune_docs(MagicMock(), docs, keep_combined=False)
            self.assertTrue(
                all(path.read_bytes() == b"test document" for path in paths)
            )

    def test_intentional_dry_run_is_not_reported_as_failure(self):
        report = {"applied": [], "failed": []}
        with patch.object(gaa, "_RUN_REPORT", report):
            gaa.report_job_failed(
                "Local test", "Test company", "https://example.test", "dry_run"
            )
        self.assertEqual(report['applied'], [])
        self.assertEqual(report['failed'], [])
        # Dry-run is its own bucket (terminal counts): never applied,
        # successful, skipped, or failed.
        self.assertEqual(len(report['dry_run']), 1)
        self.assertIn('dry run', report['dry_run'][0]['reason'])

    def test_real_failure_is_still_reported(self):
        report = {"applied": [], "failed": []}
        with patch.object(gaa, "_RUN_REPORT", report):
            gaa.report_job_failed(
                "Local test", "Test company", "https://example.test", "stuck"
            )
        self.assertEqual(report["failed"][0]["reason"], "stuck")

    def test_no_browser_model_picker_code_remains(self):
        source = Path(gaa.__file__).read_text(encoding="utf-8-sig")
        for removed in (
            "_set_gemini_model",
            "_select_flash_36",
            "_select_flash_lite",
            "_select_rate_limit_fallback_model",
            "_advance_rate_limit_fallback",
            "_CURRENT_MODE_HINT_JS",
            "_CLICK_MODEL_ROW_JS",
            "mode picker",
            "model picker",
        ):
            self.assertNotIn(removed, source)

    def test_recovery_and_gate_do_not_reset_model_selection(self):
        for function in (
            gaa._reload_gemini_chat,
            gaa._gemini_recreate_tab_and_recover_input,
            gaa._recreate_gemini_driver,
            gaa._gemini_pre_apply_check,
        ):
            source = inspect.getsource(function)
            self.assertNotIn("_cur_mode", source)
            self.assertNotIn("_gate_ext", source)
            self.assertNotIn("_selected_driver_key", source)

    def test_rate_limit_detection_is_read_only_and_does_not_switch(self):
        class RateDriver:
            def execute_script(self, script, *args):
                self.script = script
                return "rate limit reached"

        driver = RateDriver()
        self.assertEqual(gaa._gemini_rate_limited(driver), "rate limit reached")
        self.assertNotIn(".click(", driver.script)
        source = inspect.getsource(gaa._pending_gemini_ask)
        self.assertIn("stopping without retry or model change", source)

    @unittest.skipUnless(os.environ.get("RUN_LOCAL_BROWSER_TESTS") == "1", "local Chrome opt-in")
    def test_limit_reached_reset_banner_is_distinct_from_employer_limit_text(self):
        from selenium import webdriver
        from urllib.parse import quote

        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        with webdriver.Chrome(options=options) as driver:
            driver.get("data:text/html;charset=utf-8," + quote(
                "<div role='status'>Limit reached \u00b7 Resets at 11 Dec</div>"
            ))
            self.assertEqual(gaa._gemini_rate_limited(driver), "limit reached; reset notice visible")
            driver.execute_script(
                "document.body.innerText = 'Employer application limit reached for this posting.'"
            )
            self.assertEqual(gaa._gemini_rate_limited(driver), "")

    def test_valid_response_wins_over_visible_limit_notice(self):
        response = '{"jobs":[{"title":"AI Intern","company":"Example","url":"https://careers.example.com/jobs/123"}]}'
        with patch.object(
            gaa, "_gemini_rate_limited", return_value="limit resets"
        ) as limit:
            self.assertEqual(
                gaa._gemini_limit_without_response(
                    None, "Return JSON job links", response
                ),
                "",
            )
            limit.assert_not_called()

    def test_empty_response_with_limit_stops_and_without_limit_allows_retry(self):
        for notice in ("limit resets", ""):
            with patch.object(gaa, "_gemini_rate_limited", return_value=notice):
                self.assertEqual(
                    gaa._gemini_limit_without_response(None, "Find jobs", ""), notice
                )

    def test_discovery_limit_stops_further_focus_and_repair_prompts(self):
        applicant = MagicMock()
        applicant.data = {}
        for method in ("profile", "work_auth", "preferences", "answers"):
            getattr(applicant, method).return_value = {}

        def blocked(_prompt):
            gaa._pending_gemini_ask._rate_limit_stop = "limit resets"
            return ""

        ask = MagicMock(side_effect=blocked)
        with patch.object(gaa, "_save_discovered_job_links") as save:
            self.assertEqual(
                gaa._ask_gemini_for_qualified_job_links(
                    None, applicant, set(), 1, ask=ask
                ),
                [],
            )
            ask.assert_called_once()
            save.assert_not_called()

    def tearDown(self):
        gaa._GEMINI_DRIVER_DEAD = False
        gaa._pending_gemini_ask._rate_limit_stop = ""

    def test_dead_controller_is_detected_before_recovery_ladder(self):
        class DeadDriver:
            @property
            def window_handles(self):
                raise RuntimeError("invalid session id")

        self.assertEqual(gaa._pending_gemini_ask(DeadDriver(), "hello"), "")
        self.assertTrue(gaa._GEMINI_DRIVER_DEAD)

    def test_driver_command_timeout_prefers_client_config_and_supports_legacy_executor(
        self,
    ):
        class Config:
            timeout = None

        class Executor:
            def __init__(self):
                self.value = None
                self._client_config = Config()

            def set_timeout(self, value):
                self.value = value

        class Driver:
            command_executor = Executor()

        driver = Driver()
        gaa._set_driver_command_timeout(driver, 17)
        self.assertIsNone(driver.command_executor.value)
        self.assertEqual(driver.command_executor._client_config.timeout, 17)
        del driver.command_executor._client_config
        gaa._set_driver_command_timeout(driver, 11)
        self.assertEqual(driver.command_executor.value, 11)

    def test_fast_send_uses_native_webdriver_click(self):
        class SendButton:
            def __init__(self):
                self.clicks = 0

            def click(self):
                self.clicks += 1

        class Driver:
            def __init__(self, button):
                self.button = button

            def execute_script(self, script, *args):
                self.asserted_script = script
                return self.button

        button = SendButton()
        self.assertTrue(gaa._gemini_click_send_fast(Driver(button), timeout_s=0.3))
        self.assertEqual(button.clicks, 1)

    def test_fast_send_uses_cdp_mouse_when_shadow_button_rejects_clicks(self):
        class SendButton:
            def click(self):
                raise RuntimeError("shadow click intercepted")

        class Driver:
            def __init__(self):
                self.button = SendButton()
                self.script_calls = 0
                self.cdp = []

            def execute_script(self, script, *args):
                self.script_calls += 1
                if "getBoundingClientRect" in script and args:
                    return {"x": 400, "y": 700, "w": 36, "h": 36}
                if "arguments[0].click()" in script:
                    raise RuntimeError("synthetic click ignored")
                return self.button

            def execute_cdp_cmd(self, method, params):
                self.cdp.append((method, params))
                return {}

        driver = Driver()

        self.assertTrue(gaa._gemini_click_send_fast(driver, timeout_s=0.3))
        self.assertEqual(len(driver.cdp), 2)
        self.assertEqual(driver.cdp[0][1]["type"], "mousePressed")
        self.assertEqual(driver.cdp[1][1]["type"], "mouseReleased")

    def test_send_detector_scopes_upload_state_to_composer(self):
        script = gaa._GEMINI_SEND_CLICK_JS

        self.assertIn("deepButtons", script)
        self.assertIn("scope.querySelectorAll", script)
        self.assertNotIn("[aria-busy='true']", script)
        self.assertIn("arrow_upward", script)
        self.assertIn("feedback", script)
        self.assertIn("icon-only", script)
        self.assertIn("geometric", script)
        self.assertIn("er.left + er.width*0.65", script)
        self.assertIn("microphone|mic|voice|attach|upload", script)

    def test_rich_editor_never_uses_enter_as_send_fallback(self):
        class_source = inspect.getsource(gaa.GeminiBrowserSession._type_and_send)
        pending_source = inspect.getsource(gaa._pending_gemini_ask)

        self.assertNotIn("send_keys(Keys.ENTER)", class_source)
        self.assertNotIn("send_keys(Keys.ENTER)", pending_source)
        self.assertIn("real blue-arrow detector", class_source)

    def test_gemini_waits_only_after_confirmed_send(self):
        class_source = inspect.getsource(gaa.GeminiBrowserSession.ask)
        pending_source = inspect.getsource(gaa._pending_gemini_ask)

        self.assertIn('if _sent else ""', class_source)
        self.assertIn('if _sent else ""', pending_source)
        self.assertIn("_pending_gemini_ask._stuck = True", pending_source)

    def test_pending_sender_uses_fast_ready_and_send_confirmation_cadence(self):
        pending_source = inspect.getsource(gaa._pending_gemini_ask)

        self.assertIn("time.sleep(0.05)", pending_source)
        self.assertIn("for _ in range(12)", pending_source)
        self.assertIn("time.sleep(0.08)", pending_source)

    def test_detects_hard_time_message_with_curly_apostrophe(self):
        reply = "I’m having a hard time answering your request. Let's try again."
        self.assertEqual(
            gaa._gemini_transient_failure_reason(reply),
            "i'm having a hard time answering your request",
        )

    def test_detects_generic_ui_error_and_refusal(self):
        self.assertEqual(
            gaa._gemini_transient_failure_reason(
                "Something went wrong. Please try again later."
            ),
            "something went wrong",
        )
        self.assertEqual(
            gaa._gemini_transient_failure_reason("I'm unable to help with that."),
            "i'm unable to help with that",
        )

    def test_does_not_flag_valid_browser_actions(self):
        reply = '[{"action":"click","ref":"e33"}]'
        self.assertEqual(gaa._gemini_transient_failure_reason(reply), "")

    def test_wrong_controller_prose_requires_recovery(self):
        prompt = "Output ONLY a JSON array of actions to fill this form."
        issue = gaa._gemini_response_recovery_reason(
            prompt, "I think you should click the blue button."
        )
        self.assertIn("wrong response", issue)

    def test_empty_controller_action_array_requires_recovery(self):
        prompt = 'Return ONE JSON object with an actions array only: {"actions":[...]}'
        issue = gaa._gemini_response_contract_issue(prompt, '{"actions":[]}')
        self.assertIn("non-empty", issue)

    def test_valid_controller_action_reply_is_accepted(self):
        prompt = "Output ONLY a JSON array of actions to fill this form."
        reply = '[{"action":"click","ref":"e33"}]'
        self.assertEqual(gaa._gemini_response_recovery_reason(prompt, reply), "")

    def test_root_auto_apply_is_gemini_browser_only_by_default(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertTrue(gaa._gemini_browser_only())
            self.assertEqual(gaa._gemini_api_fallback("do not send"), "")

    def test_mcp_browser_planner_starts_each_job_in_a_fresh_chat(self):
        source = inspect.getsource(gaa._build_som_call_inputs)

        self.assertIn("AUTO_APPLY_MCP_FRESH_CHAT", source)
        self.assertIn("_reload_gemini_chat", source)
        self.assertIn("MCP accessibility-ref mode", source)
        self.assertNotIn("force=True", source)

        ask_source = inspect.getsource(gaa._pending_gemini_ask)
        self.assertIn(
            '_mcp_browser_required = "MCP accessibility-ref mode"', ask_source
        )
        self.assertIn("_gemini_browser_only() or _mcp_browser_required", ask_source)

    def test_recreates_tab_only_after_new_composer_is_ready(self):
        driver = _FakeDriver()
        composer = object()

        recovered = gaa._gemini_recreate_tab_and_recover_input(
            driver,
            "https://gemini.google.com/app",
            lambda: composer if driver.current == "new" else None,
            attempts=1,
            sleep_s=0,
        )

        self.assertIs(recovered, composer)
        self.assertEqual(driver.window_handles, ["new"])
        self.assertEqual(driver.current_window_handle, "new")

    def test_failed_recreate_keeps_old_tab(self):
        driver = _FakeDriver()

        recovered = gaa._gemini_recreate_tab_and_recover_input(
            driver,
            "https://gemini.google.com/app",
            lambda: None,
            attempts=1,
            sleep_s=0,
        )

        self.assertIsNone(recovered)
        self.assertEqual(driver.window_handles, ["old"])
        self.assertEqual(driver.current_window_handle, "old")

    def test_mcp_cleanup_closes_external_mirror_and_restores_linkedin(self):
        driver = _FakeDriver()
        driver.handles = ["linkedin", "external"]
        driver.current = "external"
        driver.urls = {
            "linkedin": "https://www.linkedin.com/jobs/view/123/",
            "external": "https://ats.example.test/apply/123",
        }

        closed = gaa._close_mcp_source_external_tab(
            driver, "external", log_fn=lambda _: None
        )

        self.assertTrue(closed)
        self.assertEqual(driver.window_handles, ["linkedin"])
        self.assertEqual(driver.current_window_handle, "linkedin")

    def test_mcp_cleanup_never_closes_the_only_job_window(self):
        # Gemini discovery opens the employer page in the job browser's only
        # tab. Closing it ends the ChromeDriver session, so every remaining
        # discovered job failed with "invalid session id" (live run 2026-11-02).
        driver = _FakeDriver()
        driver.handles = ["external"]
        driver.current = "external"
        driver.urls = {"external": "https://ats.example.test/apply/123"}

        closed = gaa._close_mcp_source_external_tab(
            driver, "external", log_fn=lambda _: None
        )

        self.assertFalse(closed)
        self.assertEqual(driver.window_handles, ["external"])
        self.assertEqual(driver.current_window_handle, "external")

    def test_did_you_apply_poll_stops_when_session_is_dead(self):
        class DeadSessionDriver(_FakeDriver):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def execute_script(self, *_args, **_kwargs):
                self.calls += 1
                raise RuntimeError(
                    "Message: invalid session id; browser has closed the connection"
                )

        driver = DeadSessionDriver()
        started = time.time()
        clicked = gaa._click_linkedin_did_you_apply_yes(driver, wait_secs=15.0)
        elapsed = time.time() - started

        self.assertFalse(clicked)
        self.assertLessEqual(driver.calls, 3)
        self.assertLess(elapsed, 3.0)

    def test_apply_type_detector_is_tri_state(self):
        class ApplyTypeDriver:
            def __init__(self, result):
                self.result = result

            def execute_script(self, script):
                self.script = script
                return self.result

        self.assertEqual(
            gaa.detect_linkedin_apply_type(ApplyTypeDriver("easy"), timeout=0),
            "easy",
        )
        self.assertEqual(
            gaa.detect_linkedin_apply_type(ApplyTypeDriver("external"), timeout=0),
            "external",
        )
        self.assertEqual(
            gaa.detect_linkedin_apply_type(ApplyTypeDriver("unknown"), timeout=0),
            "unknown",
        )

    def test_saved_discovery_queue_never_replays_submitted_jobs(self):
        # Live run 2026-11-02: the discovery file still listed C3 AI and
        # Vestmark after they were submitted. has_seen() compares title+company
        # and missed the re-titled postings, so the URL must also be checked.
        class _Applicant:
            def history(self):
                return [
                    {
                        "url": "https://job-boards.greenhouse.io/c3ascend/jobs/8739036002",
                        "title": "Software Engineer - Intern",
                        "company": "C3 AI",
                        "status": "applied",
                    },
                    {
                        "url": "https://job-boards.greenhouse.io/figma/jobs/6143238004",
                        "title": "Software Engineer Intern",
                        "company": "Figma",
                        "status": "applied",
                    },
                    {
                        "url": "https://example.test/failed-job",
                        "title": "Nope",
                        "company": "Nope",
                        "status": "failed",
                    },
                ]

            def has_seen(self, job):
                return (job.title, job.company) == ("Data Engineer", "Audax")

        rows = [
            {
                "title": "Software Engineer - Intern (Summer 2027)",
                "company": "C3 AI",
                "url": "https://job-boards.greenhouse.io/c3ascend/jobs/8739036002",
            },
            {
                "title": "Data Engineer",
                "company": "Audax",
                "url": "https://boards.greenhouse.io/audaxgroup/jobs/4722770005",
            },
            {
                "title": "Software Engineer Intern (Summer 2027)",
                "company": "Figma",
                # Applied through job-boards; discovery lists boards. The host
                # variant must still be recognised as the same posting.
                "url": "https://boards.greenhouse.io/figma/jobs/6143238004",
            },
            {
                "title": "New Role",
                "company": "NewCo",
                "url": "https://jobs.ashbyhq.com/newco/11111111-1111-1111-1111-111111111111",
            },
        ]

        queue, skipped = gaa._filter_saved_discovery_rows(
            rows, _Applicant(), closed_identities=set()
        )

        self.assertEqual(skipped, 3)
        self.assertEqual(
            [job.url for job in queue],
            ["https://jobs.ashbyhq.com/newco/11111111-1111-1111-1111-111111111111"],
        )


if __name__ == "__main__":
    unittest.main()

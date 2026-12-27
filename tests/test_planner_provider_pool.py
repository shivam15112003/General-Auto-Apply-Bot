import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import external_api_planner as api
import planner_provider_pool as pool
from test_external_api_planner import PNG


def _rgb_png(width, height):
    """Build a real RGB PNG without extra dependencies."""
    import struct
    import zlib

    def chunk(kind, data):
        body = kind + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    rows = b"".join(
        b"\x00" + bytes((x * 7 + y * 3) % 256 for x in range(width * 3))
        for y in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 1))
        + chunk(b"IEND", b"")
    )


def response(status=200, body=None, headers=None):
    value = Mock(status_code=status, headers=headers or {})
    value.json.return_value = body or {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": '{"actions":[{"action":"stuck"}]}'},
            }
        ],
        "usage": {"cost": 0},
    }
    return value


class QuotaTests(unittest.TestCase):
    def test_coordinates_alone_do_not_hide_missing_current_refs(self):
        prompt = 'CAPTURED CONTROLS\n- button "Yes" [ref=s1ax7]'
        self.assertFalse(pool.plan_is_groundable([{'action':'click','x':356,'y':244}], prompt))
        self.assertFalse(pool.plan_is_groundable([{'action':'click','ref':'s1ax99','x':356,'y':244}], prompt))
        self.assertTrue(pool.plan_is_groundable([{'action':'click','ref':'s1ax7'}], prompt))
        self.assertTrue(pool.plan_is_groundable([{'action':'click','x':356,'y':244}], 'No accessibility tree available'))
        self.assertTrue(pool.plan_is_groundable([{'action':'scroll'}], prompt))

    def test_retry_after_and_provider_reset_are_respected(self):
        result = pool.provider_http_error(
            "groq",
            response(
                429,
                headers={
                    "Retry-After": "12",
                    "x-ratelimit-remaining-tokens": "0",
                    "x-ratelimit-reset-tokens": "2m3s",
                    "x-ratelimit-remaining-requests": "12",
                    "x-ratelimit-reset-requests": "24h",
                },
            ),
            now=1000,
        )
        self.assertEqual(result.retry_at, 1123)
        result = pool.provider_http_error(
            "openrouter",
            response(429, headers={"X-RateLimit-Reset": "2000000100"}),
            now=2000000000,
        )
        self.assertEqual(result.retry_at, 2000000100)

    def test_daily_limits_do_not_reset_just_because_another_provider_was_used(self):
        from datetime import datetime, timezone

        now = datetime(2026, 11, 2, 12, tzinfo=timezone.utc).timestamp()
        result = pool.provider_http_error(
            "openrouter",
            response(429, {"error": {"message": "Free model daily limit reached"}}),
            now=now,
        )
        self.assertEqual(
            result.retry_at, datetime(2026, 11, 3, tzinfo=timezone.utc).timestamp() + 5
        )
        gemini = pool.provider_http_error(
            "gemini",
            response(
                429,
                {
                    "error": {
                        "message": "GenerateRequestsPerDayPerProject",
                        "details": [{"retryDelay": "3s"}],
                    }
                },
            ),
            now=now,
        )
        self.assertGreater(gemini.retry_at, now + 12 * 3600)

    def test_http_date_and_unknown_quota_use_bounded_cooldown(self):
        value = pool.provider_http_error(
            "groq",
            response(429, headers={"Retry-After": "Mon, 02 Nov 2026 12:00:00 GMT"}),
            now=1000,
        )
        self.assertGreater(value.retry_at, 1000)
        self.assertEqual(
            pool.provider_http_error("groq", response(429), now=1000).retry_at, 1300
        )


class ChainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000
        self.store = pool.Cooldowns(
            Path(self.temp.name) / "state.json", clock=lambda: self.now
        )
        self.keys = patch.object(
            pool, "provider_key", side_effect=lambda p: "test-key-" + p
        )
        self.keys.start()
        self.addCleanup(self.keys.stop)

    def make(self, clients, browser=None, configs=None, *, browser_first=False):
        return pool.ProviderPool(
            browser or Mock(return_value="browser"),
            clients=clients,
            cooldowns=self.store,
            configs=configs or [{"provider": p} for p in clients],
            log=Mock(),
            browser_first=browser_first,
        )

    def test_browser_first_uses_no_api_for_a_usable_browser_plan(self):
        reply = '{"actions":[{"action":"click","ref":"s1ax1"}]}'
        browser, client = Mock(return_value=reply), Mock()
        planner = self.make({"gemini": client}, browser, browser_first=True)
        self.assertEqual(planner("fill form"), reply)
        browser.assert_called_once()
        client.assert_not_called()

    def test_accessibility_plan_sends_no_image_and_never_calls_api(self):
        browser = Mock(side_effect=['{"request_screenshot":true}', RuntimeError("browser quota")])
        client = Mock()
        planner = self.make({"gemini": client}, browser, browser_first=True)
        self.assertEqual(planner.plan_from_accessibility("current snapshot", "standard"),
                         '{"request_screenshot":true}')
        browser.assert_called_once_with("current snapshot", "", None, "standard")
        self.assertEqual(planner.last_plan_source, "browser")
        self.assertEqual(planner.plan_from_accessibility("next snapshot", "standard"), "")
        self.assertEqual(planner.last_plan_source, "")
        client.assert_not_called()

    def test_target_rejection_api_retry_preserves_browser_first_for_later_turns(self):
        browser_reply = '{"actions":[{"action":"click","ref":"s1ax1"}]}'
        api_reply = '{"actions":[{"action":"click","ref":"s1ax2"}]}'
        browser, client = Mock(return_value=browser_reply), Mock(return_value=api_reply)
        planner = self.make({"gemini": client}, browser, browser_first=True)
        self.assertEqual(planner("initial capture"), browser_reply)
        client.assert_not_called()
        self.assertEqual(planner.plan_after_target_rejection("fresh capture", None, None, "standard"), api_reply)
        self.assertEqual(planner("later capture"), browser_reply)
        self.assertEqual(browser.call_count, 2)
        client.assert_called_once()

    def test_browser_first_falls_back_for_a_failed_or_unparseable_reply(self):
        good = '{"actions":[{"action":"click","ref":"s1ax1"}]}'
        browser = Mock(side_effect=[RuntimeError("browser quota"), "not JSON", good])
        client = Mock(return_value=good)
        planner = self.make({"gemini": client}, browser, browser_first=True)
        for _ in range(3):
            self.assertEqual(planner("fill form"), good)
        self.assertEqual(browser.call_count, 3)
        self.assertEqual(client.call_count, 2)

    def test_browser_first_stops_the_turn_when_all_planners_are_unavailable(self):
        client = Mock(side_effect=api.PlannerError("quota", status=429, retry_at=1200))
        browser = Mock(return_value="")
        planner = self.make({"gemini": client}, browser, browser_first=True)
        for _ in range(2):
            with self.assertRaisesRegex(api.PlannerError, "no API planner was available"):
                planner("fill form")
        self.assertEqual(browser.call_count, 2)
        client.assert_called_once()

    def test_failover_persists_across_jobs_and_returns_to_primary_after_reset(self):
        first = Mock(
            side_effect=[
                api.PlannerError("quota", status=429, retry_at=1100),
                "primary renewed",
            ]
        )
        second = Mock(return_value="second")
        self.assertEqual(
            self.make({"gemini": first, "openrouter": second})("facts", PNG), "second"
        )
        self.assertEqual(
            self.make({"gemini": first, "openrouter": second})("facts", PNG), "second"
        )
        self.assertEqual(first.call_count, 1)
        self.now = 1101
        self.assertEqual(
            self.make({"gemini": first, "openrouter": second})("facts", PNG),
            "primary renewed",
        )
        self.assertEqual(first.call_count, 2)

    def test_full_cycle_switches_forward_returns_to_first_then_browser(self):
        order = ("gemini", "openrouter", "groq", "cloudflare")
        clients = {p: Mock(side_effect=lambda *a, p=p: p + "-plan") for p in order}
        browser = Mock(return_value="browser")
        chain = self.make(clients, browser)

        # 1) First provider works.
        self.assertEqual(chain("facts", PNG), "gemini-plan")
        # 2) Gemini exhausted -> switch forward to the next provider.
        clients["gemini"].side_effect = api.PlannerError(
            "quota", status=429, retry_at=self.now + 60
        )
        self.assertEqual(chain("facts", PNG), "openrouter-plan")
        # 3) Gemini still cooling down -> next provider again.
        self.assertEqual(chain("facts", PNG), "openrouter-plan")
        # 4) Gemini cooldown expired -> cycle back to the first provider.
        self.now += 61
        clients["gemini"].side_effect = None
        clients["gemini"].return_value = "gemini-plan"
        self.assertEqual(chain("facts", PNG), "gemini-plan")
        # 5) All providers exhausted -> browser fallback, no tight retry.
        for p in order:
            clients[p].side_effect = api.PlannerError(
                "quota", status=429, retry_at=self.now + 60
            )
        self.assertEqual(chain("facts", PNG), "browser")
        self.assertEqual(chain("facts", PNG), "browser")
        # 6) After the cooldowns reset, the first provider is tried again.
        self.now += 61
        clients["gemini"].side_effect = None
        clients["gemini"].return_value = "gemini-plan"
        self.assertEqual(chain("facts", PNG), "gemini-plan")

    def test_all_exhausted_falls_back_once_without_spinning(self):
        clients = {
            p: Mock(side_effect=api.PlannerError("quota", retry_at=1200))
            for p in ("gemini", "openrouter", "groq", "cloudflare")
        }
        browser = Mock(return_value="browser")
        chain = self.make(clients, browser)
        for _ in range(3):
            self.assertEqual(chain("facts", PNG), "browser")
        self.assertEqual(browser.call_count, 3)
        self.assertTrue(all(c.call_count == 1 for c in clients.values()))

    def test_missing_keys_are_skipped_and_gmail_bypasses_all_apis(self):
        with patch.object(pool, "provider_key", return_value=""):
            client = Mock()
            chain = self.make({"groq": client})
            chain("facts", PNG)
            chain("ACCOUNT EMAIL VERIFICATION TASK", PNG)
            client.assert_not_called()
            self.assertEqual(chain.browser.call_count, 2)

    def test_key_rotation_has_distinct_cooldown_without_storing_secret(self):
        old = self.store.identity("groq", "model", "secret-old")
        self.store.record(old, api.PlannerError("quota", retry_at=1200))
        self.assertFalse(self.store.available(old))
        self.assertTrue(
            self.store.available(self.store.identity("groq", "model", "secret-new"))
        )
        self.assertNotIn("secret-old", self.store.path.read_text())

    def test_corrupt_state_temporarily_defers_api_instead_of_retry_storm(self):
        self.store.path.write_text("broken")
        self.assertFalse(self.store.available("any"))


class ChatProviderTests(unittest.TestCase):
    def test_gemini_api_uses_the_500_rpd_flash_lite_model(self):
        # Full Flash models allow only 20 free requests/day; two applications
        # would exhaust them. Flash-Lite keeps 500/day for the night run.
        self.assertEqual(pool.PROVIDERS["gemini"]["model"], "gemini-4-hydrogen")

    @patch.object(pool, "provider_key", return_value="private-key")
    def test_openrouter_request_cannot_route_to_paid_models(self, key):
        post = Mock(return_value=response())
        planner = pool.ChatAPIPlanner(
            "openrouter", "openrouter/free", post=post, log=Mock()
        )
        self.assertIn("actions", json.loads(planner("facts", PNG)))
        body = post.call_args.kwargs["json"]
        self.assertEqual(body["provider"]["max_price"], {"prompt": 0, "completion": 0})
        self.assertEqual(body["response_format"]["type"], "json_schema")
        self.assertIn("image_url", body["messages"][0]["content"][1])
        with self.assertRaises(api.PlannerError):
            pool.ChatAPIPlanner("openrouter", "paid/model")

    @patch.object(pool, "provider_key", return_value="private-key")
    def test_error_partial_and_nonzero_cost_outputs_cannot_execute(self, key):
        for body in (
            {"error": {"message": "private-key"}},
            {"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]},
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"actions":[{"action":"stuck"}]}'},
                    }
                ],
                "usage": {"cost": 0.01},
            },
        ):
            planner = pool.ChatAPIPlanner(
                "openrouter",
                "openrouter/free",
                post=Mock(return_value=response(body=body)),
                log=Mock(),
            )
            with self.assertRaises(api.PlannerError) as exc:
                planner("facts", PNG)
            self.assertNotIn("private-key", str(exc.exception))

    def test_groq_uses_only_its_fixed_endpoint(self):
        post = Mock(return_value=response())
        with patch.object(pool, "provider_key", return_value="key"):
            pool.ChatAPIPlanner(
                "groq", pool.PROVIDERS["groq"]["model"], post=post, log=Mock()
            )("facts", PNG)
        self.assertEqual(post.call_args.args[0], pool.PROVIDERS["groq"]["endpoint"])

    def test_groq_output_budget_fits_its_8000_tokens_per_minute_limit(self):
        post = Mock(return_value=response())
        with patch.object(pool, "provider_key", return_value="key"):
            pool.ChatAPIPlanner(
                "groq", pool.PROVIDERS["groq"]["model"], post=post, log=Mock()
            )("facts", PNG)
        self.assertEqual(
            post.call_args.kwargs["json"]["max_tokens"], pool.GROQ_MAX_TOKENS
        )
        self.assertLessEqual(pool.GROQ_MAX_TOKENS, 1024)

    def test_groq_downscales_and_compresses_the_screenshot(self):
        try:
            import io

            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is not installed")
        png = base64.b64encode(_rgb_png(1200, 900)).decode()
        post = Mock(return_value=response())
        with patch.object(pool, "provider_key", return_value="key"):
            pool.ChatAPIPlanner(
                "groq", pool.PROVIDERS["groq"]["model"], post=post, log=Mock()
            )("facts", png)
        content = post.call_args.kwargs["json"]["messages"][0]["content"]
        url = next(
            part["image_url"]["url"] for part in content if part["type"] == "image_url"
        )
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        raw = base64.b64decode(url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as picture:
            self.assertLessEqual(max(picture.size), pool.GROQ_IMAGE_MAX_EDGE)

    @patch.object(pool, "provider_key", return_value="key")
    def test_plan_without_ref_or_coordinates_falls_through_to_next_provider(self, key):
        # Live run 2026-11-02: Cloudflare returned click/select actions with
        # only prose targets, grounding refused every one, and the same
        # provider repeated the failure. It must count as a provider failure.
        body = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "actions": [
                                    {"action": "click", "target_desc": "ITAR dropdown"},
                                    {
                                        "action": "select",
                                        "text": "No",
                                        "target_desc": "Work full-time onsite dropdown",
                                    },
                                ]
                            }
                        )
                    },
                }
            ]
        }
        planner = pool.ChatAPIPlanner(
            "cloudflare",
            pool.PROVIDERS["cloudflare"]["model"],
            post=Mock(return_value=response(body=body)),
            log=Mock(),
        )
        prompt = 'CAPTURED CONTROLS\n- combobox "ITAR" [ref=s1ax7]\n- combobox "onsite" [ref=s1ax8]'
        with patch.dict(
            pool.os.environ, {"AUTO_APPLY_CLOUDFLARE_ACCOUNT_ID": "a" * 32}
        ):
            with self.assertRaisesRegex(api.PlannerError, "captured ref"):
                planner(prompt, PNG)

    @patch.object(pool, "provider_key", return_value="key")
    def test_plan_with_a_declared_captured_ref_is_accepted(self, key):
        body = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '{"actions":[{"action":"select","ref":"s1ax7","text":"No"}]}'
                    },
                }
            ]
        }
        planner = pool.ChatAPIPlanner(
            "cloudflare",
            pool.PROVIDERS["cloudflare"]["model"],
            post=Mock(return_value=response(body=body)),
            log=Mock(),
        )
        prompt = 'CAPTURED CONTROLS\n- combobox "ITAR" [ref=s1ax7]'
        with patch.dict(
            pool.os.environ, {"AUTO_APPLY_CLOUDFLARE_ACCOUNT_ID": "a" * 32}
        ):
            actions = json.loads(planner(prompt, PNG))["actions"]
        self.assertEqual(actions, [{"action": "select", "ref": "s1ax7", "text": "No"}])

    def test_cloudflare_requires_account_id_and_never_accepts_custom_hosts(self):
        post = Mock(return_value=response())
        with (
            patch.object(pool, "provider_key", return_value="key"),
            patch.dict(pool.os.environ, {"AUTO_APPLY_CLOUDFLARE_ACCOUNT_ID": "a" * 32}),
        ):
            pool.ChatAPIPlanner(
                "cloudflare",
                pool.PROVIDERS["cloudflare"]["model"],
                post=post,
                log=Mock(),
            )("facts", PNG)
        self.assertEqual(
            post.call_args.args[0],
            "https://api.cloudflare.com/client/v4/accounts/"
            + "a" * 32
            + "/ai/v1/chat/completions",
        )
        with patch.dict(
            pool.os.environ,
            {"AUTO_APPLY_CLOUDFLARE_ACCOUNT_ID": "https://untrusted.test"},
        ):
            with self.assertRaises(api.PlannerError):
                pool.cloudflare_endpoint()

    @patch.object(pool, "provider_key", return_value="private-key")
    def test_cloudflare_schema_echo_and_equivalent_fields_are_normalized(self, key):
        cases = (
            (
                '{"properties":{"actions":{"value":[{"action":"paste","ref":"full_name","text":"A"}]}}}',
                {"action": "paste", "ref": "full_name", "text": "A"},
            ),
            (
                '{"actions":[{"action":"select","option":"Yes","ref":"relocation"}]}',
                {"action": "select", "ref": "relocation", "text": "Yes"},
            ),
            (
                '{"actions":[{"action":"paste","target":"full_name","text":"A"}]}',
                {"action": "paste", "ref": "full_name", "text": "A"},
            ),
        )
        for content, expected in cases:
            body = {
                "choices": [{"finish_reason": "stop", "message": {"content": content}}]
            }
            planner = pool.ChatAPIPlanner(
                "cloudflare",
                pool.PROVIDERS["cloudflare"]["model"],
                post=Mock(return_value=response(body=body)),
                log=Mock(),
            )
            with patch.dict(
                pool.os.environ, {"AUTO_APPLY_CLOUDFLARE_ACCOUNT_ID": "a" * 32}
            ):
                actions = json.loads(
                    planner("CAPTURED CONTROLS\n[ref=full_name] [ref=relocation]", PNG)
                )["actions"]
            self.assertEqual(actions, [expected])
        # Unknown properties must still be rejected, not silently dropped.
        bad = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '{"actions":[{"action":"paste","bogus":"x"}]}'
                    },
                }
            ]
        }
        planner = pool.ChatAPIPlanner(
            "cloudflare",
            pool.PROVIDERS["cloudflare"]["model"],
            post=Mock(return_value=response(body=bad)),
            log=Mock(),
        )
        with patch.dict(
            pool.os.environ, {"AUTO_APPLY_CLOUDFLARE_ACCOUNT_ID": "a" * 32}
        ):
            with self.assertRaises(api.PlannerError):
                planner("facts", PNG)


if __name__ == "__main__":
    unittest.main()

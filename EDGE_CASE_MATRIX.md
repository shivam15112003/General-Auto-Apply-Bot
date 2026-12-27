# Edge-case matrix — agent loop upgrade (2026-12-09)

Suites: test_agent_loop.py 47/47, test_edge_cases.py 54 pass + 1 park /
55, test_gate_cases 20/20, test_discovery_cases 21/21,
test_terminal_counts 10/10. API calls in all tests: 0.

| Category | Cases | Result |
|---|---|---|
| Discovery | gone posting, citizenship/clearance JD, capped employer (Waymo), good JD, duplicate (all-list dedupe suites) | pass / park-by-design |
| Navigation | Apply landing, login wall, bot wall, gone posting, multi-page Next=advance, session timeout, observe failure=recover; live dry-run nav retry loop (3 attempts, poll for form) | pass |
| Filling | text/email/tel/combobox/date/textarea/select decisions, conditional-other, validation-error repair, character limit, upload type/size/empty, readback phone-format + upload-label tolerance | pass (2 bugs found+fixed) |
| Captcha | 12 types strategy-wired (recaptcha checkbox/image/audio, hcaptcha, turnstile, geetest slider/click, shape-match, arkose, text, image-select, unknown), unsolved blocks submit, token allows | pass (fixture); live tokens do not issue headless |
| Submit | double-click guard, restart duplicate guard, network failure, ambiguous=unconfirmed | pass |
| Verification | confirmation text, email confirmation, false-success rejected, missing-required gate, score floor | pass |
| Recovery | Gemini retry-browser-first, API only after exhaustion, stale retry, crash/resume checkpoint, API count 0 | pass |
| Terminal counts | applied/skipped/successful/failed live+final, dry-run separate bucket | pass (test_terminal_counts) |

Bugs found by matrix and fixed: "U.S. citizens only" JD phrase missed by
eligibility; upload readback under a different label (Attach vs Resume)
false-mismatched; phone reformatting () false-mismatched;
gone-posting page decided "navigate" instead of park; multi-page Next
could be treated as submit-ready.

# Run instructions (Windows)

Private package: contains applicant.json + base resumes. Keep it private.
No credentials, Chrome profiles, or API keys are included.

## Setup
1. Windows, current Chrome, Python 3.11/3.12, LaTeX with `pdflatex` on PATH.
2. In this folder: `python -m pip install -r requirements.txt`
3. Review `applicant.json` (standing answers, contact, eligibility facts).
   Never invent experience/projects/metrics/eligibility; maker2
   (`resume_and_cover_maker.py`) uses documented evidence only.
4. Sign in manually to Gemini in the bot's persistent Chrome profile.
   In Gemini web select **Auto** mode (routes to newest browser model,
   mainly Hydrogen). Do not pin Gemini 3.6 Flash.
5. API key is optional: Hydrogen API fallback only when Gemini browser
   errors / recovery is exhausted. Browser-first keeps API calls ~zero.

## Portal account credentials (set this once, locally only)
Portal accounts are created with **your-email@example.com**
(Google sign-in preferred where offered). The main account-creation
password is never in the code or the ZIP. On your Windows machine only,
create a file named `.env` in this bot folder containing one line:

```
AUTO_APPLY_PASSWORD=<the password you chose>
```

(Or set the `AUTO_APPLY_PASSWORD` environment variable in PowerShell
before running: `$env:AUTO_APPLY_PASSWORD = ""  # set via environment`.)
Keep `.env` private: never share it, never upload it; it is excluded
from the rectified ZIP. If no main password is configured, the bot
parks account-creation targets with a clear reason instead of guessing.

If a site's password criteria reject the main password, the bot
generates a compliant per-site password (Gemini-browser-Auto candidate
when available and valid, otherwise a local generator so the night
never stalls) and stores it in the existing credentials file
(`site_credentials.json`; `credentials.txt` is created if no
credentials file exists), with site, email and date. Later visits to
that site reuse the stored password first. Credential files are
excluded from the ZIP and password values are never printed in the
terminal, report, or logs.

## Dry run first (no submission)
```
python .\dry_run_forms.py
python .\test_gate_cases.py
```
`dry_run_forms.py` deterministically fills forms via CDP/JS, attempts
captcha once (bounded), reads fields back, and stops before submit.
See `DRY_RUN_MANUAL_SUBMIT_PACKAGE.md`.

## Real run (headed; OS-level fallback only works headed)
```
$env:AUTO_APPLY_EXTERNAL_PLANNER = 'browser_first'
python .\general_auto_apply.py --search gemini --docs-backend browser --dry-run --max-jobs 1
```
Remove `--dry-run` only after verifying target eligibility, all-list
dedupe + Gmail 48h sweep, maker2 docs and Resume Worded scores
(no submit if best trial targeted or general < 90), and the filled form
readback. CDP/JS is primary; Selenium/OS input is fallback only.
Success is recorded only on confirmation page/text/URL evidence,
never on the submit click alone. Captcha: bounded attempts, then
shelve with a manual-submit package and move on.

## Overnight autonomous (do not disturb)
Sign in once (headed) to Google/Gemini in the bot profiles and select
Gemini Auto first. Then:
```
$env:AUTO_APPLY_EXTERNAL_PLANNER = 'browser_first'
python .\general_auto_apply.py --night --search gemini --docs-backend browser --forever
```
Night mode cap-checks the Phoenix calendar day (15/day through
2026-12-31, then 10/day), parks cleanly on sign-in/captcha/unknown-answer
blockers instead of prompting, and forces dry-run unless a scored-docs
pipeline (Resume Worded targeted+general >= 90) sets
`AUTO_APPLY_ALLOW_UNSCORED_NIGHT=1`. Discovery rejects rows without
season/degree/work-authorization evidence. See OVERNIGHT_RUN_2026-12-09.md
and test_discovery_cases.py (21/21).

## Terminal counts (live + final summary)
Every recorded outcome prints a live line, and every exit prints a final
summary, e.g.:
```
[counts] applied: 2 | successful: 2 | skipped: 5 | failed: 1 | rejected-ineligible: 3 | submission-unconfirmed: 0 | ready-for-review: 1 | dry-run: 0
[report] RUN COMPLETE [night] — applied: 2, successful: 2, skipped: 5, failed: 1, ...
[report]   APPLIED: <title> @ <company> — <url> | confirmation: <confirmation text/URL>
[report] Gemini calls — browser: N, cache hits: N, API fallback: 0
```
- applied = submitted; successful = applied WITH confirmation evidence.
- skipped = dedupe/closed/blocked before an attempt; failed = selected
  to apply but fill/upload/submit did not complete.
- dry-run = stopped before submit; never counted as applied/successful.
- Per-job outcomes + confirmations are appended to `apply_report.md`;
  full terminal output is tee'd to `terminal_session.log`.
- Exact Gemini discovery prompt of the last batch: `discovery_prompt_last.txt`.

## Tests (no submission, no API)
```
python .\test_gate_cases.py
python .\test_discovery_cases.py
python .\test_terminal_counts.py
python .\test_agent_loop.py
python .\test_edge_cases.py
python .\test_headed_regressions.py
python .\test_credential_policy.py
python .\dry_run_forms.py
```

## Agent loop (observe -> decide -> act -> verify)
`agent_loop.py` codifies the mechanism Muse uses live, at every stage:
FIND (live-posting gate re-checks eligibility against full JD text) ->
TAILOR (score gate: best trial by targeted then general, both >= 90,
unscored parks) -> NAVIGATE/FILL (observe fields/captcha/login wall,
deterministic standing answers first, Gemini-browser-Auto judgment prompt
only for unknown fields, full readback verify, bounded repair escalation
JS-set -> real keystrokes -> combobox type+pick -> label click) ->
CAPTCHA (typed solver, bounded attempts, token verified, unsolved parks
and continues; never submit past an unsolved captcha) -> SUBMIT
(pre-submit snapshot + all-gates check + submit-once guard across
restarts) -> VERIFY (successful only with confirmation evidence;
otherwise submission-unconfirmed, never resubmit). Recovery: bounded
retries with Gemini browser first, Hydrogen API only after browser
recovery is exhausted, crash-resume checkpoint
(`agent_loop_checkpoint.json`) skips finished jobs.
Tests: `python .\test_agent_loop.py` (47 cases),
`python .\test_edge_cases.py` (55-case edge matrix).

## Captcha, headed (default overnight mode)
Run headed on your machine — headless is not the constraint and headed
maximizes solving: reCAPTCHA checkbox -> audio (Whisper) / image grid
(Gemini vision), hCaptcha checkbox/drag/grid, Turnstile widget, GeeTest
slider/click (gap detection + human drag), shape-match/Arkose, text OCR.
Strategy map: `agent_loop.captcha_strategy()`. Every type is bounded
(2 attempts in the loop gate; solver rounds capped), token/state is
verified before submit, and unsolved challenges park-and-continue.
No captcha type is guaranteed solvable — Cloudflare/bot walls can still
block a form; the bot skips it and keeps applying.

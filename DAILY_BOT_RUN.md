# Daily bot run — PAUSED late 2026-12-16, laptop-local only

User-directed late 2026-12-16: the daily 09:17 America/Phoenix cron
(`daily-job-applications`) is PAUSED/disabled. Do not start applying
autonomously. Start only when the user tells Muse to start applying
the 5 jobs AND says his laptop is available; the resume maker code
then runs locally on his laptop. The instructions below apply to such
a user-started run only, until he changes this.

# Daily bot run — from 2026-12-10 until user says stop

User-directed 2026-12-09 21:40 MST: every daily run starting 2026-12-10
(09:17 America/Phoenix, cron `daily-job-applications`), use this
auto-apply bot (`~/workspace/general-auto-apply-bot-browser-first/`) as the
primary mechanism to apply to up to the day's cap of jobs (5/day from
2026-12-16, user-directed reduction from 15, until the user changes it),
monitored by Muse. Rectify any error
or issue that arises in the bot code during the run, re-test the fix, and
continue. This continues every day until the user says stop; a stop
revokes bot-primary mode immediately. It does not change any standing
guardrail.

Improvement priority (user 2026-12-10): the main things to improve in the
bot are navigation, form filling, captcha solving, and submission
confirmation. Every run, monitor those four hardest, rectify failures in
code (generalized), re-test, and report evidence per area.

Speed rules (user 2026-12-10, after a 3-hour 0-submission morning):
parallelize generation/scoring across targets; park any target stalled
~15 minutes without progress and move on; submit each application as soon
as its documents clear the score floor and gates are green, never wait for
the whole batch; do not burn time on long API retry loops — switch to
manual Gemini-browser-Auto paste. Report the first submission tally as
soon as it lands.

Rules that still apply in full, every day:
- Hard daily cap; quality over quantity; do not submit if best trial
  targeted OR general score < 90; full Resume Worded trial loop.
- Dedupe first across ALL history + shelf lists; Gmail 48h sweep before
  any submission; rejected may reapply; screened_out / pending-decision
  never submitted.
- Eligibility criteria exactly as in MEMORY.md; uncertain = skip.
- Gemini browser Auto first. Wherever the bot needs Gemini via browser
  (discovery, tailoring, judgment answers, password generation), Muse
  manually pastes the bot's exact prompt into Gemini web on Auto mode in
  the cloud browser (signed in as your-email@example.com) and
  copies the output back into the bot flow. The bot's server Chrome
  profile not being signed in is NOT a blocker and NOT a reason to skip
  the Gemini-browser step or fall back to the API. API almost zero,
  Hydrogen only on Gemini-browser error, never flash-lite. Maker2
  documented-evidence docs only, never invent.
- Bot mechanism: discovery prompt/code, deterministic gate, agent loop
  (observe-decide-act-verify), combobox/upload handling, bounded captcha
  attempts, submit only with all gates green, success only with
  confirmation evidence. Monitor every application; on any bot error,
  rectify in code (generalize, no one-site hacks), re-run relevant tests,
  update CHANGELOG.md, rebuild the rectified zip, then continue.
- If the bot parks a target (captcha unsolved, login wall, judgment
  question, ATS not rendering), record it skipped/parked with reason and
  move on; Muse may complete that application via the cloud browser only
  if all gates (eligibility, dedupe, score floor, standing answers) are
  green — counted in the same daily cap, noted bot-parked vs bot-submitted.
- Terminal/report counts every day: applied / skipped / successful /
  failed, with confirmation text/link per successful submission, scores
  per application, bot errors found + fixes made, API call count.
- Record every confirmed submission in kit history + archive as usual;
  sync the bot state snapshot after each run so dedupe/cap stay standalone.

Gemini relay + Playwright filling (user-directed 2026-12-11 02:01 MST):
"U manualy paste prompt from Gemini and send Gemini response to code
and let code fill form and apply for job using playwright tools."
Concretely, every run: wherever the bot needs Gemini, Muse manually
pastes the bot's exact prompt into Gemini web (Auto mode, signed in as
your-email@example.com in the cloud browser) and sends Gemini's
response back into the code flow — discovery, tailoring, eligibility,
judgment answers. The code itself fills the application forms and
applies, using its Playwright tools (`playwright_field_actions.py`
grounding: native target/actionability checks, value and checked-state
readback, staged uploads) as the form-filling mechanism. Muse does not
fill forms in the cloud browser as the primary path; cloud-browser
completion remains only for bot-parked targets with all gates green.
API fallback only if Gemini web errors / recovery exhausted — Hydrogen
only (`gemini-4-hydrogen`), never flash-lite. All guardrails unchanged:
cap 5/day from 2026-12-16, 90 score floor, dedupe + Gmail sweep,
eligibility, quality over quantity.

Adoption note (2026-12-11): the bot in this folder is now the merged
handoff bot (user-uploaded Windows version: Playwright grounding,
accessibility-first turn, Workday verifier, Gemini quota fallback) with
all standing guardrails re-wired — see CHANGELOG section 16. Watch items
for the Dec 11 run: same-field API fallback regression (unverified, no
local Chrome on server); Workday My Experience import can create duplicate
employment rows / vacancy title as past title (Nissan R00215332) — read back
employer/title/dates against actual facts before any Workday submit, park
if wrong. Cap 5/day from 2026-12-16, 90 floor, dedupe + Gmail sweep unchanged.

Gemini workflow (restored 2026-12-11 per user direction): manual
logged-in Gemini relay — Muse manually pastes the bot's exact prompt
into Gemini web (Auto mode, signed in as your-email@example.com
in the cloud browser) and sends Gemini's response back into the code
flow; Hydrogen API fallback only if Gemini web errors / recovery is
exhausted, never flash-lite. Gmail OTP/verification is handled by Muse
via connectors. No signed-out Gemini transport is used.

Resume generator (user-directed 2026-12-11 02:08 MST): the bot's
`resume_and_cover_maker.py` is now the user's handoff resume code with
standing guardrails re-applied (internal 90 score-floor gate, GitHub
project auto-fetch + JD selection, Hydrogen-only, documented-evidence
prompts — no invented duties/metrics/projects). See CHANGELOG section 19.

## Planner loop mode (2026-12-11 benchmark)

Filling loop = `gemini_playwright_loop.py`: task + page info + Playwright
tools to Gemini, tool calls back, local execution, fresh page info,
repeat. Batch plan per call is the default (benchmark: 20/20 completed,
86 calls vs 264 single-step). No per-step verifier; deterministic
filling first, Gemini only where deterministic has no answer; thin
submit-gate checks (critical fields, captcha token) and confirmation
evidence retained. No-progress guard parks true loops; long forms do
not trip it. Resume code unchanged.

Overnight verifier/batch work (2026-12-11, user voice direction):
per-step verifier removed from the filling loop — deterministic
filling first (standing/task answers), Gemini batch plan per call
for the rest, Playwright execution, no-progress guard, critical
check only at end of page/submit + confirmation evidence. See
CHANGELOG sections 21-22. Real-job pages are unreachable via
Playwright from this server (egress proxy tunnel failure), so live
filling proof happens in the monitored run / on the laptop.

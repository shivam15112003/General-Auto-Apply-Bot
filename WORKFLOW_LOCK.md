# Workflow lock — why the General Auto-Apply Bot is stopped (2026-12-28)

## What happened

On 2026-12-28 nine rejections arrived. Five of the nine applications were
never in the logged workflow (no tracker row, no `rw_scores.json` entry, no
job folder, no queue record):

| Company | Role | Rejection email |
|---|---|---|
| CareSource | 2027 Summer Internship Program - AI & Business Process Intern | Dec 28 13:29 UTC |
| ID.me | Summer 2027 - Data Scientist (New Grad) | Dec 28 15:00 UTC |
| Genesis AI | Deployment Solutions Engineer | Dec 28 17:01 UTC |
| Atlas Copco Group | Applications Engineer (AI) Intern | Dec 28 17:10 UTC |
| Vertiv | AI Intern (Summer 2027) | Dec 28 19:42 UTC |

Four of the five are Summer 2027 internships (Atlas Copco does not name the
term). Earlier outside-workflow applications followed the same pattern:
Pinterest, Genentech/Roche, Freeform, Evio, Lila Sciences, Wayve, Tesla
interns, HPE, Mesh Optical, Chewy, Roblox.

## Where they came from

The General Auto-Apply Bot (`general_auto_apply.py`), run from the laptop.
`DAILY_BOT_RUN.md` describes 5-job daily runs on the laptop under the
`daily-job-applications` task (09:17 America/Phoenix; paused 2026-12-16, but
started runs continued). The bot keeps its own `applied_history.json`, so its
applications never appear in the logged tracker or score log, and its
`job_criteria.py` had rules that now conflict with the 2026-12-28 rules:

- Rule 1 allowed Summer 2027 internships when no Winter/Spring role was found.
- Rule 10 allowed reapplying to a previously rejected role.
- The score floor was 90, not 92 (targeted and general must both be >= 92).
- Employer caps were a short hard-coded list; there was no 60-day rejection
  cooldown, no 1-per-company-per-30-days rule, no 14-day freshness gate,
  no evergreen-posting block, no role-group/fit gate, no sponsorship priority.

## What changed in this repo

1. `workflow_lock.py` (new):
   - Hard stop: `enforce_live_run()`.
   - The 2026-12-28 rules: 60-day company cooldown list, one application per
     company per 30 days, zero Summer 2027 internships, Spring 2027 CPT
     internship term check, 14-day freshness gate, evergreen-posting block,
     minimum score 92, Gmail-only email.
2. `application_identity.py`: calls `enforce_live_run()` at import time.
   `general_auto_apply.py` imports this module at the top, so every live
   discovery/apply run exits with code 2 before opening or submitting any
   posting. Test scripts and `--dry-run` runs are not blocked.
3. `workflow_lock.install_policy()` (called by `application_identity.py` at
   startup) wraps `job_criteria.evaluate`, `job_criteria.discovery_row_issue`
   and `job_criteria.employer_cap`, and appends the 2026-12-28 override rules
   to `CRITERIA_TEXT`. The gate now enforces: zero Summer 2027 internships,
   Spring 2027 CPT internship term only, 60-day rejection cooldown, 30-day
   company window, 14-day freshness gate, evergreen-posting block, explicit
   no-sponsorship block, and the live-run block. `job_criteria.py` itself is
   unchanged on disk.
4. `test_workflow_lock.py` (new): 45 checks for the lock and rules. Run
   `python test_workflow_lock.py`.

Verified in this repo:

- `python test_workflow_lock.py` -> 45/45 passed.
- A live-style run (`python general_auto_apply.py --headless --search gemini`)
  stops with `WORKFLOW LOCK (2026-12-28)` and exit code 2.
- `python general_auto_apply.py --dry-run` is allowed, and test scripts are
  allowed.

## Companies in the 60-day cooldown (rejected 2026-12-15 to 2026-12-28)

Blocked until 60 days after the rejection date (latest rejection date used):
Relativity Space, SharkNinja, Eyebot, RoboForce, Clera (Plurall AI), Welo Data,
Tesla, Bot Auto, AGCO, OpenSesame, Ellipsis Labs, Lila Sciences, Path Robotics,
Podium, Figure, The Brattle Group, Formlabs, Fanatics Collectibles, General
Motors, Analog Devices, Samsung Semiconductor, Nissan, Coco, G2, HP IQ,
Persona AI, Maxinsights, Pinterest, Genentech/Roche, Cloudflare, Mastercard,
BNY, Freeform, Evio, Wayve, Veeva, StubHub, CareSource, ID.me, Genesis AI,
Atlas Copco, Vertiv, Commure, Trimble.

The 2026-12-28 policy also says the bot is not part of the allowed path at all.
The allowed path is the logged workflow only:
queue -> Resume Worded targeted>=92 AND general>=92 -> tracker row ->
`rw_scores.json` entry -> job folder -> Gmail only
(`sharmashivam15112003@gmail.com`).

## Stop steps for the laptop copy

The running copy is on the laptop, outside this repo. To stop it there:

1. On the laptop, pull this repo (or copy these files into the bot folder):
   `workflow_lock.py`, `application_identity.py`.
2. Keep the `daily-job-applications` scheduled task disabled. Do not start the
   bot or ask Muse to run the 5-job batch.
3. If an old local copy is started, it will still apply unless it is updated;
   delete or rename that local copy so only the locked repo remains.

# General Auto-Apply Bot — ARCHIVE ONLY (workflow-locked 2026-12-28)

**STOP: live discovery and apply runs are disabled by `workflow_lock.py`.**
Do not run `general_auto_apply.py` (or `run_bot_supervisor.py`,
`overnight_runner.py`, `external_application_replay.py`) to submit job
applications. A live run now exits with code 2 before it opens or submits
anything. Only the logged job-application workflow may submit applications.

Why: this bot was run from the laptop outside the logged workflow. Five of the
last nine rejected applications (CareSource, ID.me, Vertiv, Atlas Copco,
Genesis AI — four of them Summer 2027 internships) were never logged in the
tracker or the Resume Worded score log. The bot used its own history, allowed
Summer 2027 internships as a fallback, allowed reapply after rejection, and
used a 90 score floor instead of the logged workflow gates.

See **[WORKFLOW_LOCK.md](WORKFLOW_LOCK.md)** for the findings, the full list of
60-day cooldown companies, the current rules, and the stop steps for the
laptop copy. Run `python test_workflow_lock.py` to verify the lock and gates.

---

The text below is the original local-archive setup, kept for reference only.
Live submissions are blocked.

This local archive includes source resumes and applicant details. Keep it private.
It includes application history (state/ snapshot) for duplicate checks and
the daily cap, so it runs standalone. It excludes live credentials, API
keys, Chrome profiles, logs, and run reports (build_zip.py verifies this).

Use Windows, current Chrome, Python 3.11 or 3.12, and a LaTeX distribution with
pdflatex on PATH. Run python -m pip install -r requirements.txt from this folder.
Review applicant.json. Fill local credentials where needed. Sign in manually
to Gemini in the bot's persistent Chrome profile and close that Chrome window.

Start PowerShell in the extracted folder and run (DRY RUN ONLY; live runs are
locked):

    $env:AUTO_APPLY_EXTERNAL_PLANNER = 'browser_first'
    python .\general_auto_apply.py --dry-run --headless --search gemini --docs-backend browser

Optional API fallback uses your own configured provider credentials. The bot
uses resume_and_cover_maker.py for document generation and creates job.txt as
it processes postings.

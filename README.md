# General Auto-Apply Bot

This local archive includes source resumes and applicant details. Keep it private.
It includes application history (state/ snapshot) for duplicate checks and
the daily cap, so it runs standalone. It excludes live credentials, API
keys, Chrome profiles, logs, and run reports (build_zip.py verifies this).

Use Windows, current Chrome, Python 3.11 or 3.12, and a LaTeX distribution with
pdflatex on PATH. Run python -m pip install -r requirements.txt from this folder.
Review applicant.json. Fill local credentials where needed. Sign in manually
to Gemini in the bot's persistent Chrome profile and close that Chrome window.

Start PowerShell in the extracted folder and run:

    $env:AUTO_APPLY_EXTERNAL_PLANNER = 'browser_first'
    python .\general_auto_apply.py --headless --search gemini --docs-backend browser --forever

Optional API fallback uses your own configured provider credentials. The bot
uses resume_and_cover_maker.py for document generation and creates job.txt as
it processes postings.

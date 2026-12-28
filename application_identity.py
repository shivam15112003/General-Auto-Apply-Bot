"""Separate the application identity from the Gemini browser identity."""

import json
import os
from pathlib import Path

from workflow_lock import enforce_live_run, install_policy

# 2026-12-28: hard stop for live bot runs; install current rules (see WORKFLOW_LOCK.md).
enforce_live_run()
install_policy()

APPLICANT_PATH = Path(__file__).resolve().parent / 'applicant.json'
DEFAULT_APPLICATION_EMAIL = 'your-email@example.com'
DEFAULT_GEMINI_EMAIL = 'your-email@example.com'


def identity_data():
    try:
        return json.loads(APPLICANT_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def application_email(data=None):
    data = identity_data() if data is None else data
    return str((data.get('profile') or {}).get('email') or DEFAULT_APPLICATION_EMAIL).strip()


def gemini_email(data=None):
    data = identity_data() if data is None else data
    return str((data.get('google_login') or {}).get('email') or DEFAULT_GEMINI_EMAIL).strip()


def application_profile_dir():
    return Path(os.environ.get('AUTO_APPLY_PROFILE_DIR') or Path.home() / '.auto_apply_browser_profile')


def matching_application_credential(record, expected_email=None):
    if not isinstance(record, dict):
        return False
    return str(record.get('email') or '').strip().casefold() == (expected_email or application_email()).strip().casefold()

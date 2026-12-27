#!/usr/bin/env python3
"""
Pending jobs queue — structured morning-triage entries.

Separate from the legacy `pending_jobs.txt` flat retry log. This module
writes to `others/pending_jobs.json` as a JSON array, one entry per stuck
job, with everything a human needs to finish it in 30 seconds:

  - screenshot of the exact stuck-state
  - reason taxonomy (captcha_unsolved | login_wall | bot_block | new_ats |
                     essay_blocked | otp_timeout | site_error | account_blocked |
                     unknown_stuck | recruiter_wall)
  - URL (re-opens in the same Chrome profile → cookies preserved)
  - filled_count / remaining_fields → what's already done
  - hint → free-form next-step note ("fill 2 essays, click Submit")

Designed for the overnight-bot use case: bot runs at night, anything it
can't solve lands here, user wakes up to a 5-minute Tk triage UI
(`morning_triage.py`) and finishes them by hand.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_BASE_DIR = Path(__file__).resolve().parent
_PENDING_PATH = _BASE_DIR / "others" / "pending_jobs.json"
_SCREENSHOT_DIR = _BASE_DIR / "others" / "pending_screenshots"

# Reason taxonomy — keep this list in sync with morning_triage.py icons.
STUCK_REASONS = {
    "submission_unconfirmed",  # Submit was clicked; inspect the saved receipt before retrying
    "captcha_unsolved",  # all local solvers + (optional) paid backstop failed
    "login_wall",  # site demands account creation or login the bot can't complete
    "bot_block",  # Cloudflare / PerimeterX / DataDome challenge page
    "new_ats",  # unknown ATS, page-shape classifier confused
    "essay_blocked",  # essay/long-answer field LLM couldn't draft confidently
    "otp_timeout",  # OTP never arrived OR couldn't be read from Gmail/IMAP
    "site_error",  # 500 / 4xx / hang — re-tryable later in the night
    "account_blocked",  # "you've already applied", region-locked, account suspended
    "recruiter_wall",  # site requires phone screen / referral before apply
    "stuck_no_replan",  # validator+replanner exhausted ideas
    "unknown_stuck",  # Gemini said STUCK with no specific reason
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_dirs() -> None:
    _PENDING_PATH.parent.mkdir(parents=True, exist_ok=True)
    _SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)


def _load() -> list[dict]:
    _ensure_dirs()
    if not _PENDING_PATH.exists():
        return []
    try:
        with open(_PENDING_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        return []
    except Exception:
        return []


def _atomic_write(entries: list[dict]) -> None:
    _ensure_dirs()
    tmp = _PENDING_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _PENDING_PATH)


def _capture_screenshot(driver, job_id: str) -> str:
    """Save full-page screenshot to others/pending_screenshots/{job_id}_{ts}.png.
    Returns the relative path (so the JSON stays portable). Silent on failure —
    a missing screenshot must not prevent the pending-entry from being written."""
    if driver is None:
        return ""
    _ensure_dirs()
    safe_id = (
        "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in str(job_id))[:80]
        or "job"
    )
    ts = time.strftime("%Y%m%d_%H%M%S")
    fname = f"{safe_id}_{ts}.png"
    path = _SCREENSHOT_DIR / fname
    try:
        driver.save_screenshot(str(path))
        return str(Path("others") / "pending_screenshots" / fname)
    except Exception:
        return ""


def _url_key(value: str) -> str:
    """Stable identity for a posting URL.

    The same posting arrives with and without a trailing slash (Cognizant
    appeared three times in the queue), which used to defeat the de-dupe and
    could re-apply to a job that was already submitted.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except Exception:
        return text.rstrip("/")
    host = (parsed.hostname or "").lower()
    if not host:
        return text.rstrip("/")
    return host + parsed.path.rstrip("/")


def save_pending(
    *,
    job_id: str,
    url: str,
    stuck_reason: str,
    driver: Any = None,
    company: str = "",
    title: str = "",
    ats: str = "",
    page_state: str = "",
    filled_count: int = 0,
    remaining_fields: list[dict] | None = None,
    hint: str = "",
    notes: str = "",
    extra: dict | None = None,
) -> dict:
    """Append a pending-triage entry. De-dupes on (job_id, url) — if a prior
    entry exists for the same job, replaces it with the newer screenshot/
    state. Returns the persisted entry."""
    if stuck_reason not in STUCK_REASONS:
        # Don't reject — just normalise so unknown strings still persist.
        stuck_reason = "unknown_stuck"

    shot_path = _capture_screenshot(driver, job_id) if driver is not None else ""

    entry = {
        "ts": _now_iso(),
        "job_id": str(job_id or ""),
        "company": str(company or "")[:120],
        "title": str(title or "")[:200],
        "url": str(url or ""),
        "ats": str(ats or ""),
        "stuck_reason": stuck_reason,
        "screenshot": shot_path,
        "page_state": str(page_state or ""),
        "filled_count": int(filled_count or 0),
        "remaining_fields": list(remaining_fields or []),
        "hint": str(hint or ""),
        "notes": str(notes or ""),
        "resolved": False,
        "attempts": 1,
    }
    if extra:
        try:
            entry["extra"] = dict(extra)
        except Exception:
            pass

    entries = _load()
    # De-dupe by job_id; if absent, by url.
    key = _url_key(entry["job_id"]) or _url_key(entry["url"])
    out: list[dict] = []
    bumped_attempts = 1
    for e in entries:
        existing_key = _url_key(e.get("job_id")) or _url_key(e.get("url"))
        if existing_key == key:
            bumped_attempts = int(e.get("attempts", 1)) + 1
            continue
        out.append(e)
    entry["attempts"] = bumped_attempts
    out.append(entry)
    _atomic_write(out)
    return entry


def list_pending(include_resolved: bool = False) -> list[dict]:
    entries = _load()
    if include_resolved:
        return entries
    return [e for e in entries if not e.get("resolved")]


def mark_resolved(job_id: str = "", url: str = "") -> bool:
    """Mark an entry resolved. Used by morning_triage.py 'Mark done' button."""
    if not job_id and not url:
        return False
    entries = _load()
    hit = False
    for e in entries:
        if (job_id and e.get("job_id") == job_id) or (url and e.get("url") == url):
            e["resolved"] = True
            e["resolved_ts"] = _now_iso()
            hit = True
    if hit:
        _atomic_write(entries)
    return hit


def remove_pending(job_id: str = "", url: str = "") -> bool:
    """Permanently remove an entry. Used by triage 'Skip' button when the
    user decides the job isn't worth pursuing manually either."""
    if not job_id and not url:
        return False
    entries = _load()
    out = [
        e
        for e in entries
        if not ((job_id and e.get("job_id") == job_id) or (url and e.get("url") == url))
    ]
    if len(out) == len(entries):
        return False
    _atomic_write(out)
    return True


def count_pending() -> int:
    return len(list_pending(include_resolved=False))


def summarize_for_report() -> dict:
    """Counts per reason for the morning report."""
    entries = list_pending(include_resolved=False)
    by_reason: dict[str, int] = {}
    for e in entries:
        r = e.get("stuck_reason") or "unknown_stuck"
        by_reason[r] = by_reason.get(r, 0) + 1
    return {
        "total": len(entries),
        "by_reason": by_reason,
        "entries": entries,
    }


if __name__ == "__main__":
    # Quick self-check
    print(f"Pending queue path: {_PENDING_PATH}")
    print(f"Screenshot dir:     {_SCREENSHOT_DIR}")
    s = summarize_for_report()
    print(f"Currently pending:  {s['total']}")
    for reason, n in sorted(s["by_reason"].items()):
        print(f"  {reason:20s} {n}")

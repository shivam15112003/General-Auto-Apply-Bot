#!/usr/bin/env python3
"""
Follow-up Queue — schedule polite recruiter follow-ups for applied jobs.

2026 data: a polite follow-up 7-10 days after the initial apply bumps
recruiter response 1.2-1.5× when no rejection has been received. This
module just maintains the calendar — actual sending is manual (per
CLAUDE.md messaging policy: drafts only, user reviews + sends).

File: others/followup_queue.json
Schema (one entry per applied job):
    {
      "company": "...",
      "role": "...",
      "url": "...",
      "applied_at": "2026-06-07T17:00:00",
      "due_at":     "2026-06-15T17:00:00",
      "status":     "pending" | "sent" | "rejected" | "skipped",
      "draft_path": "others/outreach_drafts/...md",   # if available
      "notes": ""
    }

API used by other modules:
  - schedule_followup(...)          → append after a successful apply
  - due_today() / due_within(d)     → for morning_report.md
  - mark(job_url, status)           → user updates from triage / CLI
  - cleanup_stale(days=60)          → prune > 2-month-old entries
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

_BASE_DIR = Path(__file__).resolve().parent
_QUEUE_PATH = _BASE_DIR / "others" / "followup_queue.json"


def _load() -> list[dict]:
    if not _QUEUE_PATH.exists():
        return []
    try:
        data = json.loads(_QUEUE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(data: list[dict]) -> None:
    _QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _QUEUE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(_QUEUE_PATH)


def schedule_followup(*, company: str, role: str, url: str,
                       days_out: int = 8,
                       draft_path: str | Path | None = None,
                       notes: str = "") -> dict:
    """Append a follow-up entry due `days_out` days from now. Idempotent —
    the same (url, company) combo only gets scheduled once."""
    queue = _load()
    key = (url or f"{company}|{role}").strip()
    # De-dupe.
    for e in queue:
        if (e.get("url") or "").strip() == key:
            return e
        if (not url and e.get("company") == company
                and e.get("role") == role):
            return e
    now = datetime.now()
    entry = {
        "company": company,
        "role": role,
        "url": url,
        "applied_at": now.isoformat(timespec="seconds"),
        "due_at": (now + timedelta(days=days_out)).isoformat(timespec="seconds"),
        "status": "pending",
        "draft_path": str(draft_path) if draft_path else "",
        "notes": notes,
    }
    queue.append(entry)
    _save(queue)
    return entry


def due_within(days: int = 0) -> list[dict]:
    """All pending entries whose due_at is on or before today + `days`."""
    cutoff = datetime.now() + timedelta(days=days)
    out: list[dict] = []
    for e in _load():
        if e.get("status") != "pending":
            continue
        try:
            due = datetime.fromisoformat(e.get("due_at") or "")
        except Exception:
            continue
        if due <= cutoff:
            out.append(e)
    out.sort(key=lambda e: e.get("due_at") or "")
    return out


def due_today() -> list[dict]:
    return due_within(0)


def mark(url: str, *, status: str, notes: str = "") -> bool:
    """Update an entry's status. Valid statuses: pending, sent, rejected,
    skipped. Matches by URL (most reliable identifier)."""
    if status not in ("pending", "sent", "rejected", "skipped"):
        raise ValueError(f"invalid status: {status!r}")
    queue = _load()
    changed = False
    for e in queue:
        if (e.get("url") or "").strip() == (url or "").strip():
            e["status"] = status
            if notes:
                e["notes"] = (e.get("notes", "") + "\n" + notes).strip()
            changed = True
            break
    if changed:
        _save(queue)
    return changed


def cleanup_stale(*, days: int = 60) -> int:
    """Drop entries older than `days` (by applied_at). Returns count removed."""
    queue = _load()
    cutoff = datetime.now() - timedelta(days=days)
    kept = []
    dropped = 0
    for e in queue:
        try:
            applied = datetime.fromisoformat(e.get("applied_at") or "")
        except Exception:
            kept.append(e); continue
        if applied < cutoff:
            dropped += 1
            continue
        kept.append(e)
    if dropped:
        _save(kept)
    return dropped


# CLI — `python followup_queue.py list` / `mark <url> sent`
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list")
    sub.add_parser("today")
    m = sub.add_parser("mark")
    m.add_argument("url")
    m.add_argument("status")
    sub.add_parser("cleanup")
    args = ap.parse_args()
    if args.cmd == "list":
        for e in _load():
            print(f"  [{e.get('status','?'):8s}] due {e.get('due_at','?')[:16]}  "
                  f"{e.get('company','?')[:25]:25s}  {e.get('role','?')[:40]}")
    elif args.cmd == "today":
        for e in due_today():
            print(f"  {e.get('company','?')} — {e.get('role','?')} — "
                  f"due {e.get('due_at','?')[:16]}")
            if e.get("draft_path"):
                print(f"    draft: {e['draft_path']}")
    elif args.cmd == "mark":
        ok = mark(args.url, status=args.status)
        print("updated" if ok else "no matching entry")
    elif args.cmd == "cleanup":
        n = cleanup_stale()
        print(f"dropped {n} stale entries")
    else:
        ap.print_help()

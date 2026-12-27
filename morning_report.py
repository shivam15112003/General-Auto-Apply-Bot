#!/usr/bin/env python3
"""
Morning Report — markdown summary of the overnight bot's work.

Reads:
  - others/pending_jobs.json  → jobs needing manual triage (structured)
  - pending_jobs.txt          → legacy retry log (flat lines, optional)
  - history.json / applicant history → submitted job count (best-effort)

Writes:
  - others/morning_report.md  → human-readable summary

Usage:
  python morning_report.py            # write report to default path
  python morning_report.py --print    # also print to stdout
"""
from __future__ import annotations

import argparse
import json
import os
import re
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pending_jobs as _pj

_BASE_DIR = Path(__file__).resolve().parent
_REPORT_PATH = _BASE_DIR / "others" / "morning_report.md"
_LEGACY_PENDING = _BASE_DIR / "pending_jobs.txt"
_HISTORY = _BASE_DIR / "history.json"


def _read_legacy_pending(hours_back: int = 14) -> list[dict]:
    """Parse the flat pending_jobs.txt log for entries from the last N hours.
    Format per line:
      [ISO8601] apply_incomplete | title | company | source: url | reason
    """
    if not _LEGACY_PENDING.exists():
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours_back)
    out: list[dict] = []
    try:
        with open(_LEGACY_PENDING, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(
                    r"\[([^\]]+)\]\s+apply_incomplete\s*\|\s*([^|]*)\|\s*"
                    r"([^|]*)\|\s*([^:]+):\s*(\S+)\s*\|\s*(.*)$",
                    line.strip())
                if not m:
                    continue
                try:
                    ts = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
                except Exception:
                    continue
                if ts < cutoff:
                    continue
                out.append({
                    "ts": ts.isoformat(),
                    "title": m.group(2).strip(),
                    "company": m.group(3).strip(),
                    "source": m.group(4).strip(),
                    "url": m.group(5).strip(),
                    "reason": m.group(6).strip(),
                })
    except Exception:
        return out
    return out


def _count_submitted_today() -> int:
    """Best-effort count of successfully submitted jobs since midnight."""
    if not _HISTORY.exists():
        return 0
    try:
        with open(_HISTORY, "r", encoding="utf-8") as f:
            hist = json.load(f) or {}
    except Exception:
        return 0
    today = datetime.now().date().isoformat()
    count = 0
    items = hist if isinstance(hist, list) else hist.get("history", [])
    for h in items or []:
        ts = h.get("timestamp") or h.get("ts") or ""
        status = (h.get("status") or h.get("result") or "").lower()
        if status in ("applied", "submitted", "done") and ts.startswith(today):
            count += 1
    return count


def _build_markdown() -> str:
    summary = _pj.summarize_for_report()
    pending = summary["entries"]
    by_reason = summary["by_reason"]
    legacy = _read_legacy_pending()
    submitted = _count_submitted_today()

    now = datetime.now().strftime("%A, %b %d %Y · %H:%M")
    lines: list[str] = []
    lines.append(f"# Morning Report — {now}")
    lines.append("")
    lines.append("## Overnight summary")
    lines.append("")
    lines.append(f"- Submitted (history says): **{submitted}**")
    lines.append(f"- Pending manual triage:    **{summary['total']}**")
    lines.append(f"- Legacy retry-log (last 14h): **{len(legacy)}**")
    lines.append("")
    if by_reason:
        lines.append("### Pending by reason")
        lines.append("")
        for reason, n in sorted(by_reason.items(), key=lambda kv: -kv[1]):
            lines.append(f"- `{reason}` — {n}")
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## Triage queue (open `morning_triage.py` for the GUI)")
    lines.append("")
    if not pending:
        lines.append("Nothing to triage — go get coffee.")
    else:
        for i, e in enumerate(pending, 1):
            lines.append(f"### {i}. {e.get('title') or '(no title)'}")
            comp = e.get("company") or "?"
            ats = e.get("ats") or "?"
            reason = e.get("stuck_reason") or "unknown_stuck"
            lines.append(f"**Company:** {comp}  ·  **ATS:** {ats}  ·  "
                         f"**Reason:** `{reason}`  ·  "
                         f"**Attempts:** {e.get('attempts', 1)}")
            url = e.get("url", "")
            if url:
                lines.append(f"**URL:** {url}")
            hint = e.get("hint") or ""
            if hint:
                lines.append(f"> {hint}")
            remaining = e.get("remaining_fields") or []
            if remaining:
                lines.append("**Remaining fields:**")
                for r in remaining[:10]:
                    lbl = (r.get("label") or "").strip()
                    kind = (r.get("kind") or "").strip()
                    if lbl:
                        lines.append(f"- [{kind}] {lbl}")
                if len(remaining) > 10:
                    lines.append(f"- ...and {len(remaining) - 10} more")
            shot = e.get("screenshot") or ""
            if shot:
                lines.append(f"_Screenshot:_ `{shot}`")
            lines.append("")
    # ── Follow-ups due today (or earlier) ────────────────────────────
    try:
        import followup_queue as _fq
        due = _fq.due_within(0)  # everything due on or before today
        if due:
            lines.append("---")
            lines.append("")
            lines.append(f"## Follow-ups due today ({len(due)})")
            lines.append("")
            lines.append("Polite recruiter follow-up bumps response 1.2-1.5×. "
                         "Open each draft, edit, send from your LinkedIn.")
            lines.append("")
            for e in due:
                days_overdue = ""
                try:
                    from datetime import datetime as _dt
                    delta = (_dt.now() - _dt.fromisoformat(e.get("due_at", ""))).days
                    if delta > 0:
                        days_overdue = f" _(due {delta}d ago)_"
                except Exception:
                    pass
                lines.append(f"- **{e.get('company','?')}** — "
                             f"{e.get('role','?')[:60]}{days_overdue}")
                if e.get("url"):
                    lines.append(f"  - Job: {e['url']}")
                if e.get("draft_path"):
                    lines.append(f"  - Draft: `{e['draft_path']}`")
            lines.append("")
    except Exception as exc:
        lines.append(f"<!-- followup_queue read failed: {exc} -->")
        lines.append("")
    # ── Outreach drafts written tonight ───────────────────────────────
    try:
        _od_dir = _BASE_DIR / "others" / "outreach_drafts"
        if _od_dir.exists():
            import time as _time
            drafts_today = []
            now_ts = _time.time()
            for p in _od_dir.glob("*.md"):
                if now_ts - p.stat().st_mtime < 14 * 3600:
                    drafts_today.append(p)
            if drafts_today:
                lines.append("---")
                lines.append("")
                lines.append(f"## Outreach drafts written tonight "
                             f"({len(drafts_today)})")
                lines.append("")
                lines.append("Each is a tailored LinkedIn note to send to "
                             "the recruiter / hiring manager.")
                lines.append("")
                drafts_today.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                for p in drafts_today[:20]:
                    lines.append(f"- `{p.name}`")
                if len(drafts_today) > 20:
                    lines.append(f"- ...and {len(drafts_today) - 20} more")
                lines.append("")
    except Exception:
        pass
    # ── Interview prep briefs written tonight ─────────────────────────
    try:
        _ip_dir = _BASE_DIR / "others" / "interview_prep"
        if _ip_dir.exists():
            import time as _time
            briefs_today = []
            now_ts = _time.time()
            for p in _ip_dir.glob("*.md"):
                if now_ts - p.stat().st_mtime < 14 * 3600:
                    briefs_today.append(p)
            if briefs_today:
                lines.append("---")
                lines.append("")
                lines.append(f"## Interview prep briefs written tonight "
                             f"({len(briefs_today)})")
                lines.append("")
                lines.append("Each is a 1-page prep brief generated when the "
                             "application submitted successfully. Skim before "
                             "any callback — drafts STAR answers grounded in "
                             "your real bullets so you can walk into the call "
                             "ready.")
                lines.append("")
                briefs_today.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                for p in briefs_today[:20]:
                    lines.append(f"- `{p.name}`")
                if len(briefs_today) > 20:
                    lines.append(f"- ...and {len(briefs_today) - 20} more")
                lines.append("")
    except Exception:
        pass
    # ── ATS gate skips (low-match jobs not applied to) ────────────────
    # The skip list is logged into pending_jobs (legacy retry log) with
    # reason="low_ats_match" + a missing-keyword note. Surface a summary
    # so the user knows which skills/keywords would unlock more roles.
    try:
        _skips_path = _BASE_DIR / "pending_jobs.txt"
        if _skips_path.exists():
            import time as _time
            skips_today: list[str] = []
            try:
                _lines = _skips_path.read_text(encoding="utf-8",
                                                 errors="replace").splitlines()
            except Exception:
                _lines = []
            for ln in _lines[-200:]:  # last 200 entries
                if "low_ats_match" in ln:
                    skips_today.append(ln)
            if skips_today:
                lines.append("---")
                lines.append("")
                lines.append(f"## ATS gate skipped {len(skips_today)} low-match "
                             f"job(s) tonight")
                lines.append("")
                lines.append("Low-match resumes convert at ~4% (vs 11.7% for "
                             "high-match per Wellfound's 15K-app study). The "
                             "gate skipped these to save apply slots for "
                             "higher-odds postings. **Missing keywords** = "
                             "the top skills/projects you could grow to "
                             "unlock these role families.")
                lines.append("")
                for sk in skips_today[:8]:
                    # Format: <ts>\t<url>\t<title> @ <company>\treason\tnotes
                    pieces = sk.split("\t")
                    if len(pieces) >= 5:
                        lines.append(f"- {pieces[2][:60]}  — `{pieces[4][:100]}`")
                    else:
                        lines.append(f"- `{sk[:150]}`")
                if len(skips_today) > 8:
                    lines.append(f"- ...and {len(skips_today) - 8} more")
                lines.append("")
    except Exception:
        pass
    if legacy:
        lines.append("---")
        lines.append("")
        lines.append("## Legacy retry log (last 14h)")
        lines.append("")
        # Group by company for compactness.
        by_company: dict[str, list[dict]] = {}
        for r in legacy:
            by_company.setdefault(r.get("company", "?"), []).append(r)
        for company, items in sorted(by_company.items()):
            lines.append(f"### {company}  ({len(items)})")
            for it in items[:6]:
                lines.append(
                    f"- {it.get('title', '?')[:80]} — `{it.get('reason', '')[:60]}`")
            if len(items) > 6:
                lines.append(f"  ...and {len(items) - 6} more")
            lines.append("")
    return "\n".join(lines) + "\n"


def write_report(path: Path | None = None) -> Path:
    out = path or _REPORT_PATH
    out.parent.mkdir(parents=True, exist_ok=True)
    md = _build_markdown()
    out.write_text(md, encoding="utf-8")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true",
                    help="Print the report to stdout as well as the file")
    ap.add_argument("--out", default="",
                    help="Override output path")
    args = ap.parse_args()
    out = Path(args.out) if args.out else _REPORT_PATH
    p = write_report(out)
    print(f"[report] wrote {p}")
    if args.print:
        print()
        print(p.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()

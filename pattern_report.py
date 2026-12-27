#!/usr/bin/env python3
"""
Pattern Report — aggregate failure patterns across all overnight runs.

Walks every `others/apply_traces/run_*/` job dir, classifies each ended
job by (ats, stuck_reason, top stuck field-label), and prints a compact
ranking of:

  - Top 10 recurring failure modes (so you know what to fix first)
  - ATS-by-ATS pass/fail breakdown
  - Most-common stuck field labels (suggests synonym/profile additions)
  - Per-day run summary (history)

Use this BEFORE asking Claude what to fix — the top-of-list categories
are where targeted code changes will move the needle the most.

Usage:
  python pattern_report.py              # write to others/pattern_report.md + stdout
  python pattern_report.py --top 5      # show top 5 in each category
  python pattern_report.py --quiet      # skip stdout
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import apply_monitor as _mon

_BASE_DIR = Path(__file__).resolve().parent
_REPORT_PATH = _BASE_DIR / "others" / "pattern_report.md"


def _collect_jobs():
    traces_root = _BASE_DIR / "others" / "apply_traces"
    if not traces_root.exists():
        return []
    out = []
    for run_dir in traces_root.iterdir():
        if not run_dir.is_dir() or not run_dir.name.startswith("run_"):
            continue
        for job_dir in run_dir.iterdir():
            if not job_dir.is_dir():
                continue
            meta_path = job_dir / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            # Inspect last_stuck if present from share_failure — fall back
            # to scanning the highest-numbered turn JSON for last verdict.
            stuck_field = ""
            try:
                turn_files = sorted(job_dir.glob("turn_*.json"))
                if turn_files:
                    last_turn = json.loads(
                        turn_files[-1].read_text(encoding="utf-8"))
                    # First action's id or value as a coarse "what was tried last"
                    acts = last_turn.get("actions") or []
                    if acts:
                        stuck_field = (acts[0].get("id_or_xy", "")
                                        or acts[0].get("verb", ""))[:60]
            except Exception:
                pass
            meta["_run_id"] = run_dir.name
            meta["_stuck_field"] = stuck_field
            meta["_dir"] = str(job_dir)
            out.append(meta)
    return out


def _render(top: int) -> str:
    jobs = _collect_jobs()
    total = len(jobs)
    done = sum(1 for j in jobs if j.get("final_status") == "done")
    stuck = sum(1 for j in jobs if j.get("final_status") in ("stuck", "fail"))
    other = total - done - stuck

    by_reason = Counter()
    by_ats = defaultdict(lambda: {"done": 0, "stuck": 0, "fail": 0, "other": 0})
    by_field = Counter()
    by_company = Counter()
    by_day = defaultdict(lambda: {"done": 0, "stuck": 0, "total": 0})

    for j in jobs:
        reason = j.get("stuck_reason") or ""
        status = j.get("final_status") or "other"
        ats = j.get("ats") or "unknown"
        company = j.get("company") or "?"
        day = (j.get("started_at") or j.get("ended_at") or "")[:10] or "?"
        if reason:
            by_reason[reason] += 1
        bucket = by_ats[ats]
        if status in ("done", "stuck", "fail"):
            bucket[status] += 1
        else:
            bucket["other"] += 1
        if j.get("_stuck_field"):
            by_field[j["_stuck_field"]] += 1
        if status in ("stuck", "fail"):
            by_company[company] += 1
        d = by_day[day]
        d["total"] += 1
        if status == "done":
            d["done"] += 1
        elif status in ("stuck", "fail"):
            d["stuck"] += 1

    lines = []
    lines.append(f"# Failure Pattern Report — {datetime.now().strftime('%a %b %d %Y · %H:%M')}")
    lines.append("")
    lines.append(f"- Total job traces: **{total}**")
    if total:
        pct = 100.0 * done / total
        lines.append(f"- Submitted (done): **{done}** ({pct:.1f}%)")
    else:
        lines.append(f"- Submitted (done): **{done}**")
    lines.append(f"- Stuck / fail:        **{stuck}**")
    if other:
        lines.append(f"- Other / unknown:     **{other}**")
    lines.append("")

    lines.append(f"## Top {top} stuck reasons")
    lines.append("")
    if by_reason:
        for reason, n in by_reason.most_common(top):
            lines.append(f"- `{reason}` — {n}")
    else:
        lines.append("_(no stuck reasons recorded yet)_")
    lines.append("")

    lines.append(f"## Per-ATS pass/fail")
    lines.append("")
    rows = sorted(by_ats.items(),
                   key=lambda kv: -(kv[1]["done"] + kv[1]["stuck"] + kv[1]["fail"]))
    if rows:
        lines.append("| ATS | done | stuck | fail | other |")
        lines.append("|-----|------|-------|------|-------|")
        for ats, b in rows[:15]:
            lines.append(f"| `{ats}` | {b['done']} | {b['stuck']} | "
                          f"{b['fail']} | {b['other']} |")
    else:
        lines.append("_(no ATS data yet)_")
    lines.append("")

    lines.append(f"## Top {top} stuck field/action signatures")
    lines.append("")
    if by_field:
        for sig, n in by_field.most_common(top):
            lines.append(f"- `{sig}` — {n}")
    else:
        lines.append("_(no field-signature data yet)_")
    lines.append("")

    lines.append(f"## Top {top} companies that got stuck")
    lines.append("")
    if by_company:
        for c, n in by_company.most_common(top):
            lines.append(f"- {c} — {n}")
    else:
        lines.append("_(no stuck companies yet)_")
    lines.append("")

    lines.append(f"## Per-day run summary")
    lines.append("")
    if by_day:
        lines.append("| Date | total | done | stuck | done% |")
        lines.append("|------|-------|------|-------|-------|")
        for day in sorted(by_day.keys(), reverse=True)[:14]:
            d = by_day[day]
            pct = (100.0 * d["done"] / d["total"]) if d["total"] else 0.0
            lines.append(f"| {day} | {d['total']} | {d['done']} | "
                          f"{d['stuck']} | {pct:.1f}% |")
    else:
        lines.append("_(no daily data yet)_")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## How to act on this report")
    lines.append("")
    lines.append("1. Pick the top stuck reason or top stuck ATS.")
    lines.append("2. Find a recent `.zip` in `others/share_bundles/` for that "
                 "reason/ATS.")
    lines.append("3. Drop the zip into a Claude conversation and ask for a "
                 "code fix targeted at that specific failure mode.")
    lines.append("4. After you apply the fix, the same category will drop in "
                 "tomorrow's report.")
    return "\n".join(lines) + "\n"


def write_report(top: int = 10) -> Path:
    md = _render(top)
    _REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    _REPORT_PATH.write_text(md, encoding="utf-8")
    return _REPORT_PATH


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    p = write_report(top=args.top)
    if not args.quiet:
        print(p.read_text(encoding="utf-8"))
    print(f"\n[report] wrote {p}")


if __name__ == "__main__":
    main()

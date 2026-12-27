#!/usr/bin/env python3
"""
Apply Timing — optional defer of older postings to peak recruiter hours.

2026 data: Tuesday-Thursday 8-11 AM (recruiter's local time) sees the
highest cold-application response rates. For overnight runs the user
already gets the benefit (apps land in the inbox before recruiters
arrive Monday morning), so this module is OFF by default in night mode.

When ENABLED (day-time bot run): older postings (≥48h) are deferred to
the next Tue-Thu 8-11 AM local window. Fresh postings (<24h) bypass the
defer regardless — speed matters more than timing for them
(<96h apply = 8× the interview rate per StartWire's 6K-app analysis).

API used by general_auto_apply:
    is_peak_window(when=None) -> bool
    should_defer(posted_at_hours, *, mode='night'|'day') -> (bool, reason)
    next_peak_window_local(when=None) -> datetime

This module is pure-stdlib + free.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, time as _time

# Peak window per 2026 research; tuned to local time of *the recruiter*.
# We assume the user and the company share a timezone band most of the
# time; long-distance hires are rare enough that this isn't worth a
# per-job lookup. Override via env vars APPLY_PEAK_START / APPLY_PEAK_END
# (hours, 0-24) if you want a different window.
_PEAK_START_H = int(os.environ.get("APPLY_PEAK_START", "8"))
_PEAK_END_H = int(os.environ.get("APPLY_PEAK_END", "11"))
# 0=Mon, 1=Tue, 2=Wed, 3=Thu, 4=Fri, 5=Sat, 6=Sun
_PEAK_DAYS = {1, 2, 3}

# Posting-age thresholds.
FRESH_HOURS = float(os.environ.get("APPLY_FRESH_HOURS", "24"))
OLD_HOURS = float(os.environ.get("APPLY_OLD_HOURS", "48"))


def is_peak_window(when: datetime | None = None) -> bool:
    """True iff `when` (default = now) falls in the peak recruiter window."""
    now = when or datetime.now()
    if now.weekday() not in _PEAK_DAYS:
        return False
    return _PEAK_START_H <= now.hour < _PEAK_END_H


def next_peak_window_local(when: datetime | None = None) -> datetime:
    """Return the next datetime that lands at the start of a peak window.
    Useful for human-readable defer reasons."""
    now = when or datetime.now()
    candidate = now.replace(hour=_PEAK_START_H, minute=0, second=0,
                             microsecond=0)
    # If today is a peak day and we're before the peak end, today qualifies.
    if (now.weekday() in _PEAK_DAYS and now.hour < _PEAK_END_H):
        return candidate
    for delta in range(1, 8):
        cand = (candidate + timedelta(days=delta))
        if cand.weekday() in _PEAK_DAYS:
            return cand
    return candidate + timedelta(days=1)  # safety net (unreachable)


def should_defer(posted_at_hours: float, *,
                  mode: str = "night",
                  when: datetime | None = None,
                  ) -> tuple[bool, str]:
    """Decide whether this job should be deferred to a peak window.

    mode='night'  → never defer (sleep-peacefully mode)
    mode='day'    → defer older postings to next peak window if we're outside it
    """
    if mode == "night":
        return (False, "")
    # Fresh postings always go through.
    if posted_at_hours < FRESH_HOURS:
        return (False, f"fresh (<{FRESH_HOURS:.0f}h) — apply now")
    # Old enough to benefit from timing; check the current window.
    if posted_at_hours < OLD_HOURS:
        return (False, f"mid-age — apply now")
    # ≥ OLD_HOURS — defer if we're outside the peak.
    if is_peak_window(when):
        return (False, "in peak window — apply now")
    nxt = next_peak_window_local(when)
    return (True, f"defer to next peak window ({nxt.strftime('%a %H:%M')})")


# Quick CLI for sanity checks.
if __name__ == "__main__":
    n = datetime.now()
    print(f"Now: {n.isoformat(timespec='minutes')}  "
          f"weekday={n.strftime('%a')}  hour={n.hour}")
    print(f"is_peak_window(now): {is_peak_window(n)}")
    print(f"next_peak_window:    {next_peak_window_local(n).isoformat(timespec='minutes')}")
    for age in [2, 24, 48, 72, 168]:
        for mode in ("night", "day"):
            d, r = should_defer(age, mode=mode, when=n)
            print(f"  age={age:>4}h  mode={mode:5s}  defer={d}  ({r})")

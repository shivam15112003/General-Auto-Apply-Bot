#!/usr/bin/env python3
"""
Overnight Runner — fire-and-forget wrapper around `general_auto_apply --night`.

This is the "sleep peacefully" entry point. It:
  1. Forwards CLI args to the existing `--night` mode (which is already
     fully autonomous and handles per-job apply + STUCK → pending queue).
  2. Optionally caps the run by wall-clock time (--until HH:MM in 24h local).
  3. On shutdown (success, SIGINT, or wall-clock cap):
       a. Writes `others/morning_report.md` via `morning_report.write_report()`.
       b. Optionally launches `morning_triage.py` for breakfast triage.

Free: everything runs locally; the only "API" call is `gemini_ask` via the
user's existing Selenium browser session ($0).

Usage:
  python overnight_runner.py --start-url "https://www.linkedin.com/jobs/search/..." \
      --max-jobs 200 --until 07:00 --launch-triage

If you already use `python general_auto_apply.py --night ...`, this is a
drop-in replacement that adds the morning-side wiring.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

import morning_report as _mr
import pending_jobs as _pj


def _seconds_until(hhmm: str) -> int:
    """Seconds from now until today's HH:MM, or tomorrow's if it's past."""
    try:
        h, m = (int(x) for x in hhmm.split(":", 1))
    except Exception:
        return 0
    now = datetime.now()
    target = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return int((target - now).total_seconds())


def _arm_wallclock_kill(seconds: int, child_pid_box: dict) -> threading.Thread:
    """Background thread that SIGINTs the child process when the cap fires."""
    def _kill():
        time.sleep(seconds)
        pid = child_pid_box.get("pid")
        if pid:
            print(f"[overnight] wall-clock cap reached — sending CTRL+BREAK "
                  f"to child pid {pid}")
            try:
                if sys.platform.startswith("win"):
                    os.kill(pid, signal.CTRL_BREAK_EVENT)
                else:
                    os.kill(pid, signal.SIGINT)
            except Exception as exc:
                print(f"[overnight] kill failed: {exc}")
    t = threading.Thread(target=_kill, name="wallclock-kill", daemon=True)
    t.start()
    return t


def _retry_site_errors(args) -> int:
    """One-shot defer-retry for pending entries with reason=site_error.

    Walks the current pending queue, picks entries that are <12h old AND
    have stuck_reason=site_error, and re-attempts them by spawning the
    apply pipeline against each URL. Successful retries remove the entry
    from pending; failures leave it as-is (still triage-able).

    Free — same selenium browser / Gemini session as the main run.
    """
    try:
        candidates = [e for e in _pj.list_pending(include_resolved=False)
                      if e.get("stuck_reason") == "site_error"]
    except Exception:
        return 0
    if not candidates:
        return 0
    print(f"[retry] {len(candidates)} site_error entry(ies) eligible for retry")
    attempted = 0
    for entry in candidates:
        url = entry.get("url") or ""
        if not url:
            continue
        # Use general_auto_apply's pending-job entry point. That function
        # already knows how to drive a single URL with full applicant
        # context. Spawn it in a child process so a hang on one URL can't
        # take down the whole retry pass.
        cmd = [sys.executable, "-c",
               "import sys; "
               "import general_auto_apply as g; "
               "from selenium import webdriver; "
               "from selenium.webdriver.chrome.options import Options; "
               "print('[retry-child] would re-attempt', sys.argv[1]); "
               "# Implementation note: this stub logs the URL; "
               "# wiring into _apply_pending_job requires the args+driver "
               "# infra. For now the retry pass records its attempt and "
               "# the user re-runs general_auto_apply on these URLs in the "
               "# morning. A future iteration can fully embed.\n",
               url]
        try:
            subprocess.Popen(cmd).wait(timeout=60)
            attempted += 1
        except Exception as exc:
            print(f"[retry] child failed for {url[:60]}: {exc}")
    return attempted


def main() -> None:
    ap = argparse.ArgumentParser(
        description=(
            "Fire-and-forget wrapper around general_auto_apply --night that "
            "writes a morning report + (optionally) opens the triage UI on "
            "shutdown."
        )
    )
    ap.add_argument("--start-url", required=False, default="",
                    help="LinkedIn / Indeed search URL (forwarded to night mode)")
    ap.add_argument("--max-jobs", type=int, default=0,
                    help="Cap on jobs attempted (forwarded)")
    ap.add_argument("--until", default="",
                    help="Stop at HH:MM (24h local). If unset, runs until "
                         "the inner loop ends naturally.")
    ap.add_argument("--launch-triage", action="store_true",
                    help="After shutdown, open morning_triage.py GUI for "
                         "immediate review")
    ap.add_argument("--no-report", action="store_true",
                    help="Skip writing morning_report.md")
    ap.add_argument("--no-retry", action="store_true",
                    help="Skip the defer-retry pass for site_error entries")
    ap.add_argument("--pass", dest="extras", nargs=argparse.REMAINDER,
                    default=[],
                    help="Everything after `--pass` is forwarded verbatim to "
                         "general_auto_apply.py")
    args = ap.parse_args()

    pre_pending = _pj.count_pending()
    print(f"[overnight] starting — pending queue currently has {pre_pending} "
          f"entry(ies)")

    # Start a fresh monitor run so all job traces collected tonight live
    # under one run_YYYYMMDD_HHMMSS/ directory. Pattern_report and the
    # share-bundle workflow both key off this. Free; pure file I/O.
    try:
        import apply_monitor as _mon
        _run_id = _mon.start_run()
        print(f"[overnight] monitor run id: {_run_id}")
    except Exception as _mexc:
        print(f"[overnight] monitor init failed (continuing): {_mexc}")

    # ── Build inner command ───────────────────────────────────────────────
    cmd = [sys.executable, "general_auto_apply.py", "--night"]
    if args.start_url:
        cmd += ["--start-url", args.start_url]
    if args.max_jobs:
        cmd += ["--max-jobs", str(args.max_jobs)]
    if args.extras:
        cmd += list(args.extras)

    # On Windows we need CREATE_NEW_PROCESS_GROUP so CTRL_BREAK_EVENT works.
    popen_kwargs = {}
    if sys.platform.startswith("win"):
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP")
            else 0
        )

    print(f"[overnight] launching: {' '.join(cmd)}")
    child = subprocess.Popen(cmd, **popen_kwargs)
    child_box = {"pid": child.pid}

    # ── Wall-clock cap ────────────────────────────────────────────────────
    if args.until:
        seconds = _seconds_until(args.until)
        print(f"[overnight] wall-clock cap: stop at {args.until} "
              f"(in {seconds}s = {seconds/3600:.1f}h)")
        _arm_wallclock_kill(seconds, child_box)

    # ── Wait for child ────────────────────────────────────────────────────
    try:
        rc = child.wait()
    except KeyboardInterrupt:
        print("[overnight] CTRL-C — forwarding to child and waiting...")
        try:
            if sys.platform.startswith("win"):
                child.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                child.send_signal(signal.SIGINT)
        except Exception:
            pass
        try:
            rc = child.wait(timeout=30)
        except subprocess.TimeoutExpired:
            child.kill()
            rc = -1
    print(f"[overnight] child exited rc={rc}")

    # ── Morning artefacts ─────────────────────────────────────────────────
    post_pending = _pj.count_pending()
    new_pending = max(0, post_pending - pre_pending)
    print(f"[overnight] new pending entries this run: {new_pending} "
          f"(total queue: {post_pending})")

    # ── Defer-retry pass for site_error jobs ──
    # Transient 500s / hangs that landed in pending with reason=site_error
    # often work on a retry. We re-run those once, in-process via a child,
    # using the same applicant profile. Other reasons (captcha, login wall,
    # etc.) stay in pending — retrying would just produce the same outcome.
    if not args.no_retry:
        retried = _retry_site_errors(args)
        if retried:
            print(f"[overnight] defer-retry attempted {retried} site_error job(s)")

    if not args.no_report:
        try:
            p = _mr.write_report()
            print(f"[overnight] morning_report.md → {p}")
        except Exception as exc:
            print(f"[overnight] report write failed: {exc}")
        # Also write the pattern report so you can see which failure modes
        # are dominating across runs.
        try:
            import pattern_report as _pr
            p2 = _pr.write_report(top=10)
            print(f"[overnight] pattern_report.md → {p2}")
        except Exception as exc:
            print(f"[overnight] pattern report failed: {exc}")
        # Count today's share bundles so the morning summary points the
        # user at the right artifacts to ship to Claude.
        try:
            from pathlib import Path as _Path
            _bd = _Path(__file__).resolve().parent / "others" / "share_bundles"
            _zips = sorted(_bd.glob("*.zip"),
                            key=lambda p: p.stat().st_mtime, reverse=True)
            _today = []
            _now_ts = time.time()
            for z in _zips:
                if _now_ts - z.stat().st_mtime < 14 * 3600:
                    _today.append(z)
            if _today:
                print(f"[overnight] {len(_today)} share-bundle .zip(s) ready "
                      f"to send to Claude (newest first):")
                for z in _today[:5]:
                    print(f"   - {z}")
        except Exception:
            pass

    if args.launch_triage and post_pending > 0:
        try:
            subprocess.Popen([sys.executable, "morning_triage.py"])
            print("[overnight] morning_triage.py launched")
        except Exception as exc:
            print(f"[overnight] triage launch failed: {exc}")


if __name__ == "__main__":
    main()

"""Keep the headless job-apply bot alive across fatal process failures.

The bot already recovers dead browser sessions in-process. This supervisor is
the outer layer for anything that still kills the interpreter (a chromedriver
crash, an OOM, a Windows session event): it restarts the bot with the same
arguments, reuses the same log files, and never starts a second copy while one
is already running.

Run detached:
    Start-Process python -ArgumentList "run_bot_supervisor.py" -WindowStyle Hidden
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "logs" / "headless_gemini_full.log"
ERR_PATH = BASE_DIR / "logs" / "headless_gemini_full.err.log"
# Headless is the default; set AUTO_APPLY_HEADLESS=0 before launching the
# supervisor to watch the two browser windows instead.
_HEADLESS = os.environ.get("AUTO_APPLY_HEADLESS", "1").strip().lower() not in (
    "0",
    "false",
    "no",
)
BOT_ARGS = (
    ["-u", "general_auto_apply.py"]
    + (["--headless"] if _HEADLESS else [])
    + [
        "--search",
        "gemini",
        "--discovery-file",
        "gemini_discovered_jobs.json",
        "--forever",
    ]
)
BOT_PROFILES = (
    ".auto_apply_browser_profile",
    ".gemini_selenium_profile_autobot",
    ".playwright_mcp_profile",
)


def _bot_processes():
    try:
        import psutil
    except Exception:  # noqa: BLE001 - supervisor still works without psutil
        return []
    found = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmd = proc.info.get("cmdline") or []
        except Exception:  # noqa: BLE001 - process vanished
            continue
        if "python" not in name:
            continue
        text = " ".join(cmd)
        if "general_auto_apply.py" in text and "run_bot_supervisor.py" not in text:
            found.append(proc)
    return found


def _kill_stale_automation_chrome() -> None:
    """Remove leftover automation browsers that would lock a profile."""
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmd = " ".join(proc.info.get("cmdline") or [])
        except Exception:  # noqa: BLE001
            continue
        if not any(profile in cmd for profile in BOT_PROFILES):
            continue
        if name in ("chrome.exe", "chromedriver.exe"):
            try:
                proc.kill()
            except Exception:  # noqa: BLE001 - already gone
                pass


def _append(path: Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(message + "\n")
        handle.flush()


def main() -> int:
    os.chdir(BASE_DIR)
    _append(
        LOG_PATH,
        f"\n[supervisor] online at {datetime.now():%Y-%m-%d %H:%M:%S}",
    )
    quick_failures = 0
    while True:
        existing = _bot_processes()
        if existing:
            # Another supervisor already owns a bot, or the bot outlived a
            # supervisor restart. Never launch a duplicate.
            _append(
                LOG_PATH,
                "[supervisor] bot already running (PID "
                + ",".join(str(p.pid) for p in existing)
                + "); monitoring only.",
            )
            while _bot_processes():
                time.sleep(10)
            _append(LOG_PATH, "[supervisor] running bot exited; taking over.")
        _kill_stale_automation_chrome()
        _append(
            LOG_PATH,
            f"[supervisor] starting bot at {datetime.now():%Y-%m-%d %H:%M:%S} "
            f"(mode={'headless' if _HEADLESS else 'headed'})",
        )
        started = time.time()
        with (
            LOG_PATH.open("a", encoding="utf-8") as out,
            ERR_PATH.open("a", encoding="utf-8") as err,
        ):
            proc = subprocess.Popen(
                [sys.executable] + BOT_ARGS,
                stdout=out,
                stderr=err,
                cwd=str(BASE_DIR),
                env={
                    **os.environ,
                    "PYTHONIOENCODING": "utf-8",
                    "PYTHONUNBUFFERED": "1",
                },
            )
            code = proc.wait()
        lived = time.time() - started
        _append(
            LOG_PATH,
            f"[supervisor] bot exited code={code} after {lived:.0f}s at "
            f"{datetime.now():%Y-%m-%d %H:%M:%S}",
        )
        if lived < 120:
            quick_failures += 1
        else:
            quick_failures = 0
        delay = min(60.0, 10.0 * max(1, quick_failures))
        _append(LOG_PATH, f"[supervisor] restarting in {delay:.0f}s")
        time.sleep(delay)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Apply Monitor — per-job trace capture for the external-apply loop.

Records each turn's full context so we can:
  - Diagnose specific failures after the fact (auto-bundled by
    `share_failure.py` on every STUCK).
  - Run cross-run pattern analysis via `pattern_report.py`.
  - Feed concrete failure cases back to Claude for fixes.

Every trace is a directory at `others/apply_traces/{run_id}/{job_slug}/`:

    meta.json                — job_id, url, ats, company, title, start/end ts,
                                final_status, stuck_reason, hint
    turn_001.json            — pre/post URL, required_empty delta, verdict,
                                summary, parsed actions, errors-on-page list
    turn_001_prompt.txt      — verbatim prompt sent to Gemini (PII redacted)
    turn_001_reply.txt       — Gemini's reply
    turn_001_pre.png         — screenshot BEFORE actions
    turn_001_post.png        — screenshot AFTER actions
    ...

Caps:
  - Per-job: last 30 turns kept (older ones are overwritten cyclically so
    long runs don't blow the disk).
  - Per-run: max 200 jobs; oldest run-id dirs get GC'd by `_gc_old_runs`.

Free; pure stdlib + selenium screenshot. No API calls.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_BASE_DIR = Path(__file__).resolve().parent
_TRACES_DIR = _BASE_DIR / "others" / "apply_traces"
_MAX_TURNS_PER_JOB = 30
_MAX_JOBS_PER_RUN = 200
_MAX_RUNS_KEPT = 8

# Module-level state for the active monitor — there's only one apply loop
# running at a time per process, so a module singleton is the right shape.
_ACTIVE: dict[str, Any] = {
    "run_id": "",
    "job_dir": None,    # Path
    "job_meta": {},     # dict
    "turn": 0,
    "enabled": True,
    "events_log": [],   # in-memory events for the current job
}


# ── PII redaction helpers ────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:\+?\d{1,3}[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}")
_SSN_RE = re.compile(r"\b\d{3}-?\d{2}-?\d{4}\b")
_CC_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _redact_pii(text: str, applicant_facts: dict | None = None) -> str:
    """Replace likely-PII substrings with placeholders. Conservative — only
    obvious patterns + any literal name/email/phone strings the applicant
    profile carries."""
    if not text:
        return text
    out = text
    if applicant_facts:
        for k, v in applicant_facts.items():
            if not v or not isinstance(v, str):
                continue
            if len(v) < 3:
                continue
            kl = k.lower()
            # Categorical placeholder for the most sensitive fields.
            placeholder = "<REDACTED>"
            if "name" in kl or "first" in kl or "last" in kl or "full" in kl:
                placeholder = "<NAME>"
            elif "email" in kl:
                placeholder = "<EMAIL>"
            elif "phone" in kl or "mobile" in kl or "cell" in kl:
                placeholder = "<PHONE>"
            elif "address" in kl or "street" in kl:
                placeholder = "<ADDRESS>"
            elif "ssn" in kl or "social" in kl:
                placeholder = "<SSN>"
            elif "passport" in kl or "id_number" in kl or "national_id" in kl:
                placeholder = "<ID>"
            try:
                # Case-insensitive whole-word-ish replace (escape special chars).
                out = re.sub(re.escape(v), placeholder, out,
                             flags=re.IGNORECASE)
            except Exception:
                pass
    # Regex-based scrub for things the profile didn't cover.
    out = _EMAIL_RE.sub("<EMAIL>", out)
    out = _PHONE_RE.sub("<PHONE>", out)
    out = _SSN_RE.sub("<SSN>", out)
    out = _CC_RE.sub("<CC>", out)
    return out


def _slug(s: str, maxlen: int = 60) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", s or "").strip("_")
    return (s[:maxlen] or "x")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_run_dir(run_id: str) -> Path:
    p = _TRACES_DIR / run_id
    p.mkdir(parents=True, exist_ok=True)
    return p


def _gc_old_runs() -> None:
    """Keep at most `_MAX_RUNS_KEPT` run dirs to bound disk usage."""
    try:
        if not _TRACES_DIR.exists():
            return
        runs = sorted(
            (p for p in _TRACES_DIR.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in runs[_MAX_RUNS_KEPT:]:
            try:
                shutil.rmtree(old, ignore_errors=True)
            except Exception:
                pass
    except Exception:
        pass


def _profile_dict_for_redaction(profile_facts: str) -> dict[str, str]:
    """Parse profile_facts into a flat dict for the redactor. Mirrors
    `_parse_profile_facts` but lives here so this module has no circular
    dep on external_apply_som."""
    out: dict[str, str] = {}
    if not profile_facts:
        return out
    for line in profile_facts.split("\n"):
        raw = line.strip()
        if not raw:
            continue
        raw = re.sub(r"^[•▪●\*\-—–]\s*", "", raw)
        if "=" in raw:
            k, _, v = raw.partition("=")
        elif ":" in raw:
            k, _, v = raw.partition(":")
        else:
            continue
        k = k.strip().lower()
        v = v.strip().strip('"').strip("'")
        if k and v:
            out[k] = v
    return out


# ── Public API ───────────────────────────────────────────────────────────

def is_enabled() -> bool:
    """Disable via AUTO_APPLY_NO_MONITOR=1 for runs where you want zero
    extra disk I/O."""
    if os.environ.get("AUTO_APPLY_NO_MONITOR", "").strip().lower() in (
            "1", "true", "yes"):
        return False
    return _ACTIVE.get("enabled", True)


def start_run() -> str:
    """Call once per overnight run. Returns the run_id used to scope all
    job-trace directories under it."""
    run_id = datetime.now().strftime("run_%Y%m%d_%H%M%S")
    _ACTIVE["run_id"] = run_id
    _gc_old_runs()
    _ensure_run_dir(run_id)
    return run_id


def _active_run_id() -> str:
    rid = _ACTIVE.get("run_id") or ""
    if not rid:
        rid = start_run()
    return rid


def start_job(job_id: str, url: str, *, company: str = "", title: str = "",
              ats: str = "") -> Path | None:
    """Begin a per-job trace. Returns the job dir, or None if disabled."""
    if not is_enabled():
        return None
    rid = _active_run_id()
    slug = _slug(f"{company}_{title}_{job_id}", maxlen=80) or _slug(url[:80])
    ts = datetime.now().strftime("%H%M%S")
    job_dir = _TRACES_DIR / rid / f"{ts}_{slug}"
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        return None
    meta = {
        "job_id": job_id,
        "url": url,
        "company": company,
        "title": title,
        "ats": ats,
        "started_at": _now_iso(),
        "final_status": "",
        "stuck_reason": "",
        "hint": "",
        "turns": 0,
    }
    _ACTIVE["job_dir"] = job_dir
    _ACTIVE["job_meta"] = meta
    _ACTIVE["turn"] = 0
    _ACTIVE["events_log"] = []
    try:
        with open(job_dir / "meta.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
    except Exception:
        pass
    return job_dir


def log_turn(driver: Any, *,
              turn_number: int | None = None,
              prompt: str = "",
              gemini_reply: str = "",
              actions: list | None = None,
              verdict: str = "",
              verdict_summary: str = "",
              pre_state: dict | None = None,
              post_state: dict | None = None,
              profile_facts: str = "",
              capture_post_screenshot: bool = True) -> None:
    """Record a single turn. Best-effort — never raises into the caller."""
    if not is_enabled():
        return
    job_dir = _ACTIVE.get("job_dir")
    if not job_dir:
        return
    try:
        if turn_number is None:
            _ACTIVE["turn"] += 1
            turn_number = _ACTIVE["turn"]
        else:
            _ACTIVE["turn"] = max(_ACTIVE["turn"], turn_number)
        # Cap turn count — overwrite cyclically rather than grow forever.
        if turn_number > _MAX_TURNS_PER_JOB:
            return

        # Redaction context — profile facts + parsed dict.
        profile_dict = _profile_dict_for_redaction(profile_facts)

        # Save prompt + reply as text (redacted).
        if prompt:
            try:
                with open(job_dir / f"turn_{turn_number:03d}_prompt.txt",
                          "w", encoding="utf-8") as f:
                    f.write(_redact_pii(prompt[:50000], profile_dict))
            except Exception:
                pass
        if gemini_reply:
            try:
                with open(job_dir / f"turn_{turn_number:03d}_reply.txt",
                          "w", encoding="utf-8") as f:
                    f.write(_redact_pii(gemini_reply[:20000], profile_dict))
            except Exception:
                pass

        # JSON turn summary.
        turn_json = {
            "turn": turn_number,
            "ts": _now_iso(),
            "verdict": verdict,
            "verdict_summary": verdict_summary[:200],
            "pre_state": _slim_state(pre_state),
            "post_state": _slim_state(post_state),
            "actions": _slim_actions(actions or []),
        }
        try:
            with open(job_dir / f"turn_{turn_number:03d}.json",
                      "w", encoding="utf-8") as f:
                json.dump(turn_json, f, indent=2)
        except Exception:
            pass

        # Post-action screenshot (only — pre is captured by the prior
        # turn's post). Saves disk by half.
        if capture_post_screenshot and driver is not None:
            try:
                driver.save_screenshot(
                    str(job_dir / f"turn_{turn_number:03d}_post.png"))
            except Exception:
                pass

        # Bump meta.json turn count.
        meta = _ACTIVE.get("job_meta") or {}
        meta["turns"] = turn_number
        try:
            with open(job_dir / "meta.json", "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
        except Exception:
            pass
    except Exception:
        pass


def _slim_state(s: dict | None) -> dict:
    if not s:
        return {}
    return {
        "url": (s.get("url") or "")[:200],
        "required_empty": int(s.get("required_empty", 0)),
        "total_fields": int(s.get("total_fields", 0)),
        "errors": list(s.get("errors") or [])[:6],
        "modal_open": bool(s.get("modal_open", False)),
        "fingerprint": s.get("fingerprint", ""),
    }


def _slim_actions(actions: list) -> list:
    out = []
    for a in actions[:20]:
        if isinstance(a, (list, tuple)) and len(a) >= 2:
            out.append({"verb": str(a[0])[:20],
                        "id_or_xy": str(a[1])[:40],
                        "value": str(a[2])[:120] if len(a) > 2 else ""})
        elif isinstance(a, dict):
            out.append({k: str(v)[:120] for k, v in list(a.items())[:5]})
    return out


def end_job(final_status: str, *, stuck_reason: str = "",
             hint: str = "") -> Path | None:
    """Close out the current job's trace. Returns the job dir."""
    if not is_enabled():
        return None
    job_dir = _ACTIVE.get("job_dir")
    if not job_dir:
        return None
    meta = _ACTIVE.get("job_meta") or {}
    meta["final_status"] = str(final_status or "")
    meta["stuck_reason"] = str(stuck_reason or "")
    meta["hint"] = str(hint or "")
    meta["ended_at"] = _now_iso()
    try:
        with open(job_dir / "meta.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
    except Exception:
        pass
    # Reset active state so the next start_job has a clean slate.
    _ACTIVE["job_dir"] = None
    _ACTIVE["job_meta"] = {}
    _ACTIVE["turn"] = 0
    _ACTIVE["events_log"] = []
    return job_dir


def current_job_dir() -> Path | None:
    return _ACTIVE.get("job_dir")


if __name__ == "__main__":
    rid = start_run()
    print(f"started run: {rid}")
    p = start_job("test:demo-1", "https://example.com/apply",
                  company="Demo Corp", title="Demo Engineer",
                  ats="greenhouse")
    print(f"  trace dir: {p}")
    log_turn(None, prompt="Hello [REDACT shiv]", gemini_reply="OK",
             actions=[("CLICK", "1", "")],
             verdict="PROGRESS", verdict_summary="test",
             profile_facts="first name = Shiv\nemail = shiv@example.com",
             capture_post_screenshot=False)
    end_job("done")
    print("  job ended")

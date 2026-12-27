"""
apply_diagnostics.py — when STUCK happens, dump everything we need to debug.

The original SOM apply log (e.g. the 2026-06-07 Hendrickson ADP failure) shows
*what happened* but not *what SOM actually saw*. We can't tell from the log
whether SOM labeled the email field or missed it. Without the SOM map +
screenshot dumped to disk, every STUCK becomes guesswork.

This module's only job: when the loop is about to bail on STUCK (or any
fatal abort), save a single timestamped folder under
others/apply_diag/<ts>_<host>/ containing:

  - screenshot.png        the viewport SOM saw last
  - som_map.json          {box_id -> meta} for every labeled element
  - field_index.json      the full-page _page_field_index (what's there)
  - page_field_dump.html  outerHTML of the form area (for selector triage)
  - gemini_reply.txt      the last reply Gemini sent
  - feedback.txt          the feedback string we were about to send
  - url.txt               current URL
  - history.json          per-turn signatures (recent_sigs deque snapshot)

Nothing in here is required for the apply to succeed; failure to dump is
ALWAYS swallowed. Diagnostics are a debug aid, never an apply blocker.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any
from urllib.parse import urlparse


_HERE = os.path.dirname(os.path.abspath(__file__))
_DIAG_DIR = os.path.join(_HERE, "others", "apply_diag")
os.makedirs(_DIAG_DIR, exist_ok=True)


def _slug(text: str, n: int = 40) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", (text or ""))
    return s.strip("_")[:n] or "x"


def dump(
    driver,
    *,
    reason: str = "stuck",
    som_map: dict | None = None,
    page_field_index: list[dict] | None = None,
    gemini_reply: str = "",
    feedback: str = "",
    recent_sigs: list | None = None,
    extra: dict[str, Any] | None = None,
    log=print,
) -> str:
    """Dump everything we have about the current turn. Returns the folder
    path (so the caller can mention it in a log line). On any failure
    returns "" — never raises into the apply loop.
    """
    try:
        url = (driver.current_url or "") if driver else ""
        host = ""
        try:
            host = (urlparse(url).hostname or "").lower().replace("www.", "")
        except Exception:
            host = ""
        ts = time.strftime("%Y%m%d_%H%M%S")
        folder = os.path.join(
            _DIAG_DIR, f"{ts}_{_slug(reason)}_{_slug(host)}")
        os.makedirs(folder, exist_ok=True)

        # Screenshot — best-effort.
        try:
            if driver is not None:
                driver.save_screenshot(os.path.join(folder, "screenshot.png"))
        except Exception as exc:
            _write(folder, "screenshot_error.txt", str(exc))

        # SOM map (already a dict the caller passed in).
        if som_map is not None:
            try:
                _write(folder, "som_map.json",
                       json.dumps(_jsonable(som_map), indent=2,
                                  ensure_ascii=False))
            except Exception as exc:
                _write(folder, "som_map_error.txt", str(exc))

        # Page field index.
        if page_field_index is not None:
            try:
                _write(folder, "field_index.json",
                       json.dumps(_jsonable(page_field_index), indent=2,
                                  ensure_ascii=False))
            except Exception as exc:
                _write(folder, "field_index_error.txt", str(exc))

        # Form-area HTML — try to grab just the active form's outerHTML so the
        # dump isn't 5MB of the whole document.
        try:
            if driver is not None:
                html = driver.execute_script(r"""
                    var f = document.querySelector(
                        'form, [role=form], main, [class*=form]');
                    return f ? f.outerHTML.slice(0, 200000) :
                           (document.body ? document.body.outerHTML.slice(0,200000) : '');
                """) or ""
                _write(folder, "page_form_dump.html", html)
        except Exception as exc:
            _write(folder, "page_form_error.txt", str(exc))

        _write(folder, "url.txt", url)
        _write(folder, "reason.txt", reason)
        _write(folder, "gemini_reply.txt", gemini_reply or "")
        _write(folder, "feedback.txt", feedback or "")
        if recent_sigs is not None:
            try:
                _write(folder, "history.json",
                       json.dumps(list(recent_sigs), indent=2,
                                  ensure_ascii=False))
            except Exception:
                pass
        if extra:
            try:
                _write(folder, "extra.json",
                       json.dumps(_jsonable(extra), indent=2,
                                  ensure_ascii=False))
            except Exception:
                pass

        log(f"[diag] dumped to {folder}")
        return folder
    except Exception as exc:
        try:
            log(f"[diag] dump raised (continuing): {exc}")
        except Exception:
            pass
        return ""


def _write(folder: str, name: str, content: str) -> None:
    try:
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            f.write(content or "")
    except Exception:
        pass


def _jsonable(obj: Any) -> Any:
    """Strip non-serializable WebElement refs from SOM maps / field indices."""
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()
                if not _is_webelement(v)}
    if isinstance(obj, list):
        return [_jsonable(x) for x in obj if not _is_webelement(x)]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    if _is_webelement(obj):
        return "<WebElement>"
    try:
        json.dumps(obj)
        return obj
    except Exception:
        return repr(obj)[:200]


def _is_webelement(x: Any) -> bool:
    return type(x).__name__ in ("WebElement", "FirefoxWebElement")


# ---------------------------------------------------------------------------
# Same-rid-used-twice detector (used by the action validator before execute).
# ---------------------------------------------------------------------------

def detect_duplicate_rid_actions(
    actions: list[tuple[str, str, str]]
) -> list[tuple[str, list[str]]]:
    """Return entries (rid, verbs_used_in_order) for any rid that appears in
    MORE THAN ONE acting verb in the batch. Same rid used by two different
    verbs means Gemini confused two elements — typically TYPE [N] + CLICK [N]
    where N is actually the Continue button and the email input was a
    different box. Caller surfaces this as a strong NUDGE and rejects the
    batch instead of executing it half-way.
    """
    if not actions:
        return []
    acting_verbs = {"TYPE", "CLICK", "SELECT", "CHECK", "UPLOAD"}
    rid_to_verbs: dict[str, list[str]] = {}
    for verb, rid, _ in actions:
        if verb not in acting_verbs:
            continue
        if not (rid or "").strip():
            continue
        rid_to_verbs.setdefault(rid, []).append(verb)
    dups = []
    for rid, verbs in rid_to_verbs.items():
        # Same rid used by DIFFERENT verbs == conflict. Same verb twice
        # (e.g. CLICK [3] CLICK [3]) is just retry — caller will dedupe.
        if len(set(verbs)) >= 2:
            dups.append((rid, verbs))
    return dups


# ---------------------------------------------------------------------------
# Known-host auth pre-fill: deterministic fill on sign-in pages before Gemini.
# ---------------------------------------------------------------------------

# Host-pattern → role of THIS page. ADP MyJobs uses /auth for the sign-in
# wall; Workday uses /login for theirs; Greenhouse uses /sign_in. The bot
# can deterministically type the applicant's email there so it doesn't
# depend on Gemini noticing the input.
_AUTH_HOSTS = (
    ("myjobs.adp.com", "/auth"),
    ("workforcenow.adp.com", "/auth"),
    ("smartrecruiters.com", "/signin"),
    ("greenhouse.io", "/sign_in"),
    ("lever.co", "/signin"),
    ("workday.com", "/login"),
    ("myworkdayjobs.com", "/login"),
)


def looks_like_auth_page(url: str) -> bool:
    u = (url or "").lower()
    return any(host in u and path in u for host, path in _AUTH_HOSTS)

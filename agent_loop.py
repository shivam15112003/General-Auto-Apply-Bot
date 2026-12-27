"""Explicit observe -> decide -> act -> verify loop, codifying how Muse applies.

Every stage of an application runs the same loop Muse runs live:
  OBSERVE  read actual state (posting text / page fields / captcha / scores)
  DECIDE   deterministic gates first; Gemini browser (Auto) only for judgment
  ACT      one bounded action via CDP/JS (Selenium/OS = headed-Windows fallback)
  VERIFY   re-observe and prove the action worked before moving on

Stages: FIND -> TAILOR -> NAVIGATE/FILL -> CAPTCHA -> SUBMIT -> VERIFY,
with RECOVERY (bounded retries, park-and-continue, crash-resume checkpoint)
around all of them. A stage that cannot verify parks the job with a reason
and the run continues to the next job; it never stalls overnight and never
asks a human. API is Hydrogen-only error fallback after Gemini-browser
recovery is exhausted; the normal path makes zero API calls.

This module is deliberately driver-agnostic: pure gates take plain data
(unit-testable with fixtures), driver helpers take any Selenium-like driver.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field as dc_field
from pathlib import Path

from deterministic_gate import (GEMINI_CALL_STATS, captcha_present,
                                confirmation_evidence, missing_required,
                                needs_gemini_judgment, read_back_fields,
                                standing_answer)

BASE = Path(__file__).resolve().parent
CHECKPOINT_PATH = Path(os.environ.get(
    "AUTO_APPLY_CHECKPOINT", BASE / "agent_loop_checkpoint.json"))
SCORE_FLOOR = 90
MAX_STAGE_ATTEMPTS = 3
MAX_FILL_REPAIRS = 3
CAPTCHA_MAX_ATTEMPTS = 2

STAGES = ("find", "tailor", "fill", "captcha", "submit", "verify")
TERMINAL_OUTCOMES = ("successful", "skipped", "failed",
                     "rejected-ineligible", "submission-unconfirmed",
                     "ready-for-review", "dry-run")


# ------------------------------------------------------------------ events
@dataclass
class LoopEvent:
    stage: str
    phase: str            # observe | decide | act | verify | park | recover
    detail: str
    ok: bool = True
    ts: float = dc_field(default_factory=time.time)

    def line(self) -> str:
        mark = "ok" if self.ok else "BLOCKED"
        return f"[loop:{self.stage}:{self.phase}] {mark} {self.detail}"


class AgentLoop:
    """Per-job loop state: event trail + checkpointing + park reasons."""

    def __init__(self, job: dict, checkpoint: "Checkpoint | None" = None,
                 echo: bool = True):
        self.job = job or {}
        self.key = job_key(self.job)
        self.events: list[LoopEvent] = []
        self.checkpoint = checkpoint
        self.echo = echo
        self.parked_reason = ""
        self.outcome = ""

    def log(self, stage: str, phase: str, detail: str, ok: bool = True):
        ev = LoopEvent(stage, phase, str(detail)[:300], ok)
        self.events.append(ev)
        if self.echo:
            print(ev.line(), flush=True)
        if self.checkpoint is not None:
            self.checkpoint.record(self.key, stage, phase, ev.detail, ok)
        return ev

    def park(self, stage: str, reason: str, outcome: str = "ready-for-review"):
        self.parked_reason = reason
        self.outcome = outcome
        self.log(stage, "park", reason, ok=False)
        if self.checkpoint is not None:
            self.checkpoint.finish(self.key, outcome, reason)
        return {"outcome": outcome, "stage": stage, "reason": reason,
                "events": [e.line() for e in self.events]}


def job_key(job: dict) -> str:
    raw = "|".join(str(job.get(k) or "") for k in
                   ("url", "company", "title", "role", "job_id", "req"))
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


# ------------------------------------------------------------------ checkpoint
class Checkpoint:
    """Crash-resume state: atomic JSON, finished jobs never re-attempted.

    An overnight run that crashes/restarts resumes at the next unfinished
    job; a job finished as successful/skipped/parked is not retried, which
    is also a duplicate-submit guard across restarts.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else CHECKPOINT_PATH
        self.state: dict = {"jobs": {}}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("jobs"), dict):
                    self.state = data
            except Exception:
                self.state = {"jobs": {}}  # corrupt checkpoint: start clean

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)  # atomic on Windows and POSIX

    def record(self, key: str, stage: str, phase: str, detail: str, ok: bool):
        job = self.state["jobs"].setdefault(key, {"events": []})
        job["stage"], job["phase"] = stage, phase
        job["events"] = (job.get("events") or [])[-49:] + [
            {"stage": stage, "phase": phase, "detail": detail, "ok": ok,
             "ts": time.time()}]
        self._save()

    def finish(self, key: str, outcome: str, reason: str = "",
               confirmation: str = ""):
        job = self.state["jobs"].setdefault(key, {"events": []})
        job.update({"finished": True, "outcome": outcome, "reason": reason,
                    "confirmation": confirmation, "finished_ts": time.time()})
        self._save()

    def is_finished(self, key: str) -> bool:
        return bool((self.state["jobs"].get(key) or {}).get("finished"))

    def outcome_of(self, key: str) -> str:
        return str((self.state["jobs"].get(key) or {}).get("outcome") or "")


# ------------------------------------------------------------------ FIND
_GONE_PHRASES = (
    "job not found", "no longer available", "position has been filled",
    "posting has expired", "this job is closed", "applications are closed",
    "page not found", "404",
)


def live_posting_gate(page_text: str, *, title: str = "", company: str = "",
                      url: str = "", history=None) -> dict:
    """OBSERVE+DECIDE on the ACTUAL posting before any tailoring.

    Discovery rows are claims; this re-checks eligibility against the full
    live JD text. Gone/closed postings and criteria failures park the job.
    """
    text = page_text or ""
    low = text.lower()
    if len(text.strip()) < 200:
        return {"allowed": False, "stage": "find",
                "reasons": ["live posting text too short to verify "
                            "(blocked, login wall, or empty page)"],
                "flags": []}
    for phrase in _GONE_PHRASES:
        if phrase in low[:4000]:
            return {"allowed": False, "stage": "find",
                    "reasons": [f"posting gone/closed: {phrase!r}"], "flags": []}
    if re.search(r"u\.?s\.? citizens? only|must be a u\.?s\.? citizen|"
                 r"citizenship (is )?required|permanent residents? only|"
                 r"active (security )?clearance (is )?required|"
                 r"must (hold|have) an? (active )?(security )?clearance",
                 low):
        return {"allowed": False, "stage": "find",
                "reasons": ["JD requires citizenship/PR/clearance"], "flags": []}
    try:
        import job_criteria
        verdict = job_criteria.evaluate(
            text, title=title, company=company, url=url, history=history)
    except Exception as exc:  # criteria engine unavailable: park, never guess
        return {"allowed": False, "stage": "find",
                "reasons": [f"eligibility check unavailable: {type(exc).__name__}"],
                "flags": []}
    return {"allowed": bool(verdict.get("allowed")), "stage": "find",
            "reasons": list(verdict.get("reasons") or []),
            "flags": list(verdict.get("flags") or []),
            "season": verdict.get("season")}


# ------------------------------------------------------------------ TAILOR
def score_gate(trials: list[dict], floor: int = SCORE_FLOOR) -> dict:
    """Best trial by targeted then general; submit only if BOTH >= floor.

    trials: [{"targeted": int|None, "general": int|None, "path": str}, ...]
    Unscored (None) trials never pass: park instead of submitting unscored.
    """
    scored = [t for t in (trials or [])
              if isinstance(t.get("targeted"), (int, float))
              and isinstance(t.get("general"), (int, float))]
    if not scored:
        return {"allowed": False, "best": None,
                "reason": "no scored trial (Resume Worded unavailable); "
                          "park, never submit unscored"}
    best = max(scored, key=lambda t: (t["targeted"], t["general"]))
    if best["targeted"] < floor or best["general"] < floor:
        return {"allowed": False, "best": best,
                "reason": f"best trial targeted={best['targeted']} "
                          f"general={best['general']} below floor {floor}"}
    return {"allowed": True, "best": best, "reason": ""}


# ------------------------------------------------------------------ OBSERVE page
_LOGIN_WALL = ("sign in to apply", "log in to apply", "create an account to apply",
               "sign in to continue", "log in to continue")
_BOT_WALL = ("verify you are human", "security verification",
             "checking your browser", "are you a robot",
             "unusual traffic", "access denied")


def captcha_type(selector: str) -> str:
    s = (selector or "").lower()
    if "recaptcha" in s:
        return "recaptcha"
    if "hcaptcha" in s:
        return "hcaptcha"
    if "turnstile" in s:
        return "turnstile"
    return "captcha" if s else ""


_CAPTCHA_TOKEN_JS = r"""
const names=['g-recaptcha-response','h-captcha-response',
             'cf-turnstile-response'];
let best=0;
for(const n of names){const e=document.querySelector('[name="'+n+'"]');
  if(e)best=Math.max(best,(e.value||'').length);}
return best;
"""


def captcha_token_len(driver) -> int:
    """Longest captcha token on the page (inventory-based: every token
    field, name or id, duplicates, same-origin iframes)."""
    try:
        from deterministic_gate import captcha_token_len as _len
        return int(_len(driver) or 0)
    except Exception:
        return 0


def observe_page(driver) -> dict:
    """OBSERVE: one structured snapshot of page state for DECIDE."""
    obs = {"url": "", "title": "", "text_head": "", "fields": [],
           "visible_fields": 0, "required_missing": [], "captcha": "",
           "captcha_type": "", "captcha_token_len": 0,
           "login_wall": False, "bot_wall": False, "buttons": []}
    try:
        obs["url"] = driver.current_url or ""
        obs["title"] = driver.title or ""
        obs["text_head"] = (driver.execute_script(
            "return (document.body&&document.body.innerText||'').slice(0,3000)")
            or "")
        obs["buttons"] = driver.execute_script(r"""
          return [...document.querySelectorAll('button,a,[role=button],input[type=submit]')]
            .filter(e=>{const r=e.getBoundingClientRect();
                        return r.width>0&&r.height>0;})
            .map(e=>(e.innerText||e.value||'').replace(/\s+/g,' ').trim())
            .filter(t=>t&&t.length<60).slice(0,40);""") or []
    except Exception as exc:
        obs["observe_error"] = type(exc).__name__
        return obs
    low = obs["text_head"].lower()
    obs["login_wall"] = any(p in low for p in _LOGIN_WALL)
    obs["bot_wall"] = any(p in low for p in _BOT_WALL)
    obs["fields"] = read_back_fields(driver)
    obs["visible_fields"] = len([f for f in obs["fields"] if f.get("visible")])
    obs["required_missing"] = [m.get("label") or m.get("name") or m.get("type")
                               for m in missing_required(driver)]
    obs["captcha"] = captcha_present(driver)
    obs["captcha_type"] = captcha_type(obs["captcha"])
    obs["captcha_token_len"] = captcha_token_len(driver) if obs["captcha"] else 0
    try:
        obs["validation_errors"] = driver.execute_script(r"""
          return [...document.querySelectorAll(
            '[aria-invalid=true],[class*=error i],[role=alert]')]
            .filter(e=>{const r=e.getBoundingClientRect();
                        return r.width>0&&r.height>0;})
            .map(e=>(e.innerText||e.getAttribute('aria-label')||'')
                   .replace(/\s+/g,' ').trim())
            .filter(t=>t&&t.length<160).slice(0,10);""") or []
    except Exception:
        obs["validation_errors"] = []
    obs["has_submit"] = any(re.search(r"submit|send application|apply now",
                                      b, re.I) for b in obs["buttons"])
    obs["has_next"] = any(re.search(r"^(next|continue|save and continue)$",
                                    b.strip(), re.I) for b in obs["buttons"])
    return obs


def page_decision(obs: dict) -> dict:
    """DECIDE next action from an observation. Pure; fixture-testable."""
    if obs.get("observe_error"):
        return {"action": "recover", "reason": f"observe failed: {obs['observe_error']}"}
    if obs.get("bot_wall"):
        return {"action": "park", "reason": "bot-check wall; skip and continue"}
    _low = (obs.get("text_head") or "").lower()
    if any(p in _low[:2000] for p in _GONE_PHRASES):
        return {"action": "park", "reason": "posting gone/closed; skip"}
    if obs.get("visible_fields", 0) == 0:
        if obs.get("login_wall"):
            return {"action": "park", "reason": "login wall with no form"}
        return {"action": "navigate", "reason": "no form yet; click Apply"}
    if obs.get("required_missing"):
        return {"action": "fill",
                "reason": f"{len(obs['required_missing'])} required field(s) empty"}
    if obs.get("captcha") and (obs.get("captcha_token_len") or 0) <= 20:
        return {"action": "captcha",
                "reason": f"{obs.get('captcha_type') or 'captcha'} unsolved"}
    if obs.get("has_next") and not obs.get("has_submit"):
        return {"action": "advance",
                "reason": "multi-page form: Next/Continue, not final submit"}
    if obs.get("validation_errors"):
        return {"action": "repair",
                "reason": "validation errors: "
                          + "; ".join(obs["validation_errors"][:4])}
    return {"action": "submit-ready", "reason": "required filled, captcha clear"}


# ------------------------------------------------------------------ FILL decide
def field_decision(field: dict, value_map=None) -> dict:
    """DECIDE one field: deterministic answer, Gemini judgment, or skip."""
    label = field.get("label") or field.get("name") or ""
    if re.search(r"date of birth|\bdob\b|gender|race|ethnic|veteran|disab|"
                 r"social security|\bssn\b|password", label, re.I):
        return {"action": "skip", "reason": "sensitive/voluntary; leave blank"}
    ans = standing_answer(label)
    if ans is not None:
        return {"action": "fill", "value": ans, "source": "standing-answer"}
    if value_map:
        for pattern, value in value_map:
            if re.search(pattern, label, re.I):
                return {"action": "fill", "value": value, "source": "applicant.json"}
    if needs_gemini_judgment(label, field.get("type", "")):
        return {"action": "gemini", "reason": "judgment/essay field"}
    if field.get("required"):
        return {"action": "gemini", "reason": "required field, no deterministic answer"}
    return {"action": "skip", "reason": "optional, no deterministic answer"}


def gemini_judgment_prompt(job: dict, obs: dict, fields: list[dict]) -> str:
    """Prompt for Gemini browser (Auto) judgment on unknown fields only.

    Carries the page observation so Gemini decides from actual state, and
    forbids inventing facts. Deterministic fields never reach this prompt.
    """
    lines = [
        "You are filling one job application. Answer ONLY the fields below,",
        "using ONLY the verified facts. Never invent experience, skills,",
        "metrics, dates, or eligibility. If a field cannot be answered",
        "truthfully from the facts, reply PARK for that field.",
        f"Job: {job.get('title') or job.get('role') or ''} @ "
        f"{job.get('company') or ''} ({job.get('url') or ''})",
        "Standing answers: authorized to work in US = Yes; sponsorship "
        "now/future = Yes; eligibility based on work visa = No; US citizen "
        "= No; permanent resident = No; F-1, M.S. Robotics & Autonomous "
        "Systems (AI), ASU, graduating May 2027; CPT pre-graduation / OPT "
        "post-graduation (never claim CPT approved).",
        f"Page: {obs.get('title') or ''} {obs.get('url') or ''}",
        "Fields needing judgment:",
    ]
    for f in fields:
        lines.append(f"- label={f.get('label') or f.get('name')!r} "
                     f"type={f.get('type')} required={bool(f.get('required'))}")
    lines.append('Reply as JSON: {"answers": {"<exact label>": "<answer>"}, '
                 '"park": ["<label>", ...]}')
    return "\n".join(lines)


def verify_fill(expected: list[dict], readback: list[dict]) -> dict:
    """VERIFY: every expected answer present in full in the readback.

    expected: [{"label":..., "value":...}]. A value counts only if a
    same-label field holds it (case-insensitive, whitespace-normalized);
    radio/checkbox count when checked. Returns mismatches for repair.
    """
    def norm(s):
        return re.sub(r"\s+", " ", str(s or "")).strip().lower()

    mismatches = []
    for exp in expected or []:
        label, value = exp.get("label") or "", exp.get("value")
        if value in (None, ""):
            continue
        same = [f for f in readback or []
                if norm(f.get("label") or f.get("name")) == norm(label)
                or norm(f.get("label") or "").startswith(norm(label) + " ::")]
        if not same:
            if str(value).lower().endswith((".pdf", ".docx", ".doc")) and any(
                    norm(f.get("file")) == norm(value)
                    for f in readback or [] if f.get("type") == "file"):
                continue  # upload proven under a different label
            mismatches.append({"label": label, "expected": value,
                               "found": None, "why": "field not in readback"})
            continue
        ok = False
        _digits = lambda x: re.sub(r"\D", "", str(x or ""))
        for f in same:
            found = f.get("file") if f.get("type") == "file" else f.get("value")
            if norm(found) == norm(value) or norm(value) in norm(found) \
                    or (len(_digits(value)) >= 7
                        and _digits(found) == _digits(value)) \
                    or (f.get("type") in ("radio", "checkbox")
                        and norm(found) == "checked"):
                ok = True
                break
        if not ok and str(value).lower().endswith((".pdf", ".docx", ".doc")):
            # Upload readback label varies (Attach/Resume/CV); a visible file
            # field holding exactly this basename proves the upload.
            ok = any(norm(f.get("file")) == norm(value)
                     for f in readback or [] if f.get("type") == "file")
        if not ok:
            mismatches.append({"label": label, "expected": value,
                               "found": same[0].get("value"),
                               "why": "value mismatch"})
    return {"ok": not mismatches, "mismatches": mismatches}


# Repair strategies in order, mirroring Muse's escalation on a stuck field.
REPAIR_STRATEGIES = ("js-set", "real-keystrokes", "combobox-type-pick",
                     "label-click")


def repair_plan(mismatches: list[dict], attempt: int) -> list[dict]:
    """Bounded repair: strategy escalates per attempt, then park."""
    if attempt >= MAX_FILL_REPAIRS:
        return []
    strategy = REPAIR_STRATEGIES[min(attempt, len(REPAIR_STRATEGIES) - 1)]
    return [{"label": m["label"], "value": m["expected"],
             "strategy": strategy, "attempt": attempt + 1}
            for m in mismatches or []]


# ------------------------------------------------------------------ CAPTCHA
def captcha_gate(obs: dict, attempts_done: int) -> dict:
    """Never submit past an unsolved captcha; bounded attempts, then park."""
    if not obs.get("captcha"):
        return {"action": "proceed", "reason": "no captcha present"}
    if (obs.get("captcha_token_len") or 0) > 20:
        return {"action": "proceed",
                "reason": f"{obs.get('captcha_type')} token present "
                          f"({obs['captcha_token_len']} chars)"}
    if attempts_done < CAPTCHA_MAX_ATTEMPTS:
        return {"action": "attempt",
                "reason": f"{obs.get('captcha_type')} attempt "
                          f"{attempts_done + 1}/{CAPTCHA_MAX_ATTEMPTS}"}
    return {"action": "park",
            "reason": f"{obs.get('captcha_type')} unsolved after "
                      f"{attempts_done} attempts; shelve and continue"}


# ------------------------------------------------------------------ SUBMIT/VERIFY
class SubmitGuard:
    """Submit exactly once per job, across retries and restarts."""

    def __init__(self, checkpoint: Checkpoint | None = None):
        self._clicked: set[str] = set()
        self.checkpoint = checkpoint

    def may_submit(self, key: str) -> dict:
        if key in self._clicked:
            return {"allowed": False, "reason": "submit already clicked this run"}
        if self.checkpoint is not None and self.checkpoint.is_finished(key):
            return {"allowed": False,
                    "reason": f"job already finished "
                              f"({self.checkpoint.outcome_of(key)}); "
                              f"duplicate-submit guard"}
        return {"allowed": True, "reason": ""}

    def mark_clicked(self, key: str):
        self._clicked.add(key)
        if self.checkpoint is not None:
            self.checkpoint.record(key, "submit", "act", "submit clicked", True)


def pre_submit_snapshot(obs: dict, docs: list[str] | None = None) -> dict:
    """Snapshot fields+answers+docs taken immediately before submit."""
    return {
        "url": obs.get("url"), "title": obs.get("title"),
        "ts": time.time(), "docs": list(docs or []),
        "fields": [{"label": f.get("label") or f.get("name"),
                    "type": f.get("type"),
                    "value": f.get("file") if f.get("type") == "file"
                    else f.get("value")}
                   for f in obs.get("fields") or [] if f.get("visible")],
        "required_missing": list(obs.get("required_missing") or []),
        "captcha_type": obs.get("captcha_type") or "",
        "captcha_token_len": obs.get("captcha_token_len") or 0,
    }


def pre_submit_gate(obs: dict, guard: SubmitGuard, key: str,
                    score: dict | None = None) -> dict:
    """All gates must pass in one place before the single submit click."""
    decision = page_decision(obs)
    if decision["action"] != "submit-ready":
        return {"allowed": False,
                "reason": f"page not submit-ready: {decision['reason']}"}
    cap = captcha_gate(obs, CAPTCHA_MAX_ATTEMPTS)
    if cap["action"] != "proceed":
        return {"allowed": False, "reason": cap["reason"]}
    if score is not None and not score.get("allowed"):
        return {"allowed": False, "reason": f"score gate: {score.get('reason')}"}
    guard_check = guard.may_submit(key)
    if not guard_check["allowed"]:
        return {"allowed": False, "reason": guard_check["reason"]}
    return {"allowed": True, "reason": "all pre-submit gates pass"}


def classify_submission(driver=None, *, confirmation: str = "",
                        email_confirmation: str = "",
                        error: str = "") -> dict:
    """Successful ONLY with evidence; click alone proves nothing."""
    evidence = confirmation or email_confirmation
    if not evidence and driver is not None:
        evidence = confirmation_evidence(driver)
    if evidence:
        return {"outcome": "successful", "confirmation": evidence,
                "reason": "confirmation evidence observed"}
    if error:
        return {"outcome": "failed", "confirmation": "",
                "reason": f"submit error: {error}"}
    return {"outcome": "submission-unconfirmed", "confirmation": "",
            "reason": "no confirmation evidence after submit; "
                      "do not resubmit (duplicate risk), park for review"}


# ------------------------------------------------------------------ RECOVERY
_RECOVERABLE = ("timeout", "timed out", "stale", "no such element",
                "element not interactable", "navigation", "net::",
                "connection", "gemini", "503", "429", "overloaded")


def recovery_decision(error: str, attempt: int,
                      stage: str = "") -> dict:
    """Bounded recovery: retry browser first; Hydrogen API only after
    Gemini-browser recovery is exhausted; then park and continue."""
    text = str(error or "").lower()
    recoverable = any(k in text for k in _RECOVERABLE)
    if recoverable and attempt < MAX_STAGE_ATTEMPTS:
        return {"action": "retry", "attempt": attempt + 1,
                "reason": f"recoverable {stage} error, retry "
                          f"{attempt + 1}/{MAX_STAGE_ATTEMPTS} "
                          f"(Gemini browser first, no API)"}
    if recoverable and ("gemini" in text or "503" in text or "429" in text):
        return {"action": "api-fallback",
                "reason": "Gemini-browser recovery exhausted; "
                          "Hydrogen API fallback permitted (never flash-lite)"}
    return {"action": "park",
            "reason": f"unrecoverable or retries exhausted: {str(error)[:160]}"}


def run_stage(loop: AgentLoop, stage: str, fn, *, max_attempts: int = MAX_STAGE_ATTEMPTS):
    """Run one stage callable under the loop with bounded recovery.

    fn(attempt) returns a dict; {"ok": True, ...} verifies the stage,
    {"park": reason} parks immediately. Exceptions go through
    recovery_decision. Returns the stage result or a park dict.
    """
    attempt = 0
    while True:
        try:
            result = fn(attempt) or {}
        except Exception as exc:
            decision = recovery_decision(f"{type(exc).__name__}: {exc}",
                                         attempt, stage)
            loop.log(stage, "recover", decision["reason"], ok=False)
            if decision["action"] == "retry":
                attempt += 1
                continue
            return loop.park(stage, decision["reason"])
        if result.get("park"):
            return loop.park(stage, str(result["park"]),
                             result.get("outcome", "ready-for-review"))
        if result.get("ok"):
            loop.log(stage, "verify", result.get("detail") or "stage verified")
            return result
        decision = recovery_decision(result.get("error") or "stage not verified",
                                     attempt, stage)
        loop.log(stage, "recover", decision["reason"], ok=False)
        if decision["action"] == "retry":
            attempt += 1
            continue
        return loop.park(stage, decision["reason"])


# Captcha strategy per type: existing solvers, headed-first. Headed is the
# default overnight mode on Shivam's machine (OS drag/click + audio + vision
# paths need a real desktop); headless keeps CDP/JS + token verification.
CAPTCHA_STRATEGIES = {
    "recaptcha_checkbox": {"solver": "captcha_solver.try_solve_captcha",
        "path": "checkbox click (CDP/human mouse) -> token verify",
        "headed": "preferred", "fallback": "audio, then image grid"},
    "recaptcha_image": {"solver": "captcha_solver._solve_image_challenge",
        "path": "image grid via Gemini-browser vision / local vision -> verify",
        "headed": "preferred", "fallback": "audio challenge"},
    "recaptcha_audio": {"solver": "captcha_solver._solve_audio_challenge",
        "path": "audio download -> Whisper transcribe -> type -> verify",
        "headed": "works headed or headless", "fallback": "image grid"},
    "hcaptcha": {"solver": "captcha_solver._solve_hcaptcha + hcaptcha_drag_solver",
        "path": "checkbox -> drag/grid/counting via Gemini vision -> token verify",
        "headed": "preferred (drag needs real pointer)", "fallback": "park"},
    "turnstile": {"solver": "captcha_solver._solve_turnstile",
        "path": "widget click/wait -> cf-turnstile-response token verify",
        "headed": "preferred; Cloudflare may still block", "fallback": "park"},
    "geetest_slider": {"solver": "captcha_solver._solve_geetest_slider / geetest_solve",
        "path": "gap detection (OpenCV/Gemini) -> human drag (OS headed) -> verify",
        "headed": "required for OS drag", "fallback": "CDP drag, then park"},
    "geetest_click": {"solver": "captcha_solver.solve_captcha_by_type",
        "path": "click-in-order via Gemini vision -> verify",
        "headed": "preferred", "fallback": "park"},
    "shape_match": {"solver": "captcha_solver._solve_shape_match_gemini",
        "path": "Gemini vision shape match -> click -> verify",
        "headed": "required (desktop fallback)", "fallback": "park"},
    "arkose": {"solver": "captcha_solver.solve_captcha_by_type",
        "path": "image/shape challenge via Gemini vision -> verify",
        "headed": "preferred", "fallback": "park"},
    "text": {"solver": "captcha_solver._solve_text_captcha / image_captcha_solver",
        "path": "OCR (RapidOCR) / vision read -> type -> verify",
        "headed": "works headed or headless", "fallback": "Gemini vision"},
    "image_select": {"solver": "captcha_solver._solve_image_challenge",
        "path": "grid select via Gemini-browser vision -> verify",
        "headed": "preferred", "fallback": "park"},
    "unknown": {"solver": "captcha_solver.detect_captcha_type + try_solve_captcha",
        "path": "detect type first, then typed solver, token verify",
        "headed": "preferred", "fallback": "park"},
}


def captcha_strategy(captcha_type_name: str) -> dict:
    key = (captcha_type_name or "unknown").strip().lower()
    if key == "recaptcha":
        key = "recaptcha_checkbox"
    if key == "captcha":
        key = "unknown"
    return dict(CAPTCHA_STRATEGIES.get(key, CAPTCHA_STRATEGIES["unknown"]),
                type=key, max_attempts=CAPTCHA_MAX_ATTEMPTS,
                verify="token/state must be present before submit; "
                       "unsolved after bounded attempts -> park and continue")


def validate_value(value: str, field: dict) -> dict:
    """Character-limit / format gate before typing (edge: silent truncation
    by the page would fail readback verification later)."""
    text = str(value or "")
    limit = field.get("maxlength") or field.get("max_length")
    try:
        limit = int(limit) if limit else 0
    except Exception:
        limit = 0
    if limit and len(text) > limit:
        return {"ok": False, "value": text[:limit],
                "reason": f"value {len(text)} chars exceeds maxlength {limit}; "
                          f"truncated copy must be re-verified, essays park "
                          f"for Gemini rewrite instead of silent truncation"}
    return {"ok": True, "value": text, "reason": ""}


def upload_gate(filename: str, size_bytes: int = 0,
                max_bytes: int = 10 * 1024 * 1024) -> dict:
    """Upload rejection pre-check: type + size before attaching."""
    ext = Path(filename or "").suffix.lower()
    if ext not in (".pdf", ".docx", ".doc", ".txt"):
        return {"allowed": False, "reason": f"upload type {ext or '?'} rejected"}
    if size_bytes and size_bytes > max_bytes:
        return {"allowed": False,
                "reason": f"upload {size_bytes} bytes exceeds {max_bytes}"}
    if size_bytes == 0:
        return {"allowed": False, "reason": "upload file empty/missing"}
    return {"allowed": True, "reason": ""}


def fill_stage_playwright(page, task: dict, planner, mode: str = None):
    """FILL stage (user-directed 2026-12-11): no per-step verifier.

    Deterministic filling first (standing/task answers), Gemini batch
    plan per call for the rest, Playwright execution, fresh page info
    each round, no-progress guard. Verification exists ONLY at the end:
    critical-field/captcha submit gate + confirmation evidence.
    `verify_fill` above remains available for end-of-loop checks and
    dry-run reporting; it no longer gates individual fill steps.
    """
    from gemini_playwright_loop import DEFAULT_MODE, run_loop
    return run_loop(page, task, planner, mode=mode or DEFAULT_MODE)


def api_call_count() -> int:
    return int(GEMINI_CALL_STATS.get("api_fallback") or 0)

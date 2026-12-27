"""Gemini-planned Playwright loop: page info -> tool calls -> execute -> repeat.

Architecture (user-directed 2026-12-11): Gemini receives the task, current
page info, and the Playwright tool list; it returns tool calls with
parameters; local code executes them; fresh page info goes back to Gemini;
the loop continues until the planner says done or the no-progress guard
parks the job. Local verification is deliberately THIN and only fires at
submit gates (critical-field readback, captcha token, confirmation
evidence) so the verifier cannot stall form filling step by step.

Planner-call granularity is configurable because it trades calls against
stale-plan risk:
  single   one action per planner call (safest, most calls)
  batch    whole plan per call, batch stops at first failed action
  adaptive batch while the page is stable; drop to single-step for a round
           after any action failure or visible validation error
Default mode is set from planner_mode_benchmark.py evidence (see CHANGELOG).

The loop guard keys on NO PROGRESS (page fingerprint unchanged across
rounds), never on total steps, so legitimate long forms cannot trip it.
A high absolute round cap remains only as an infinite-loop backstop.

Planner protocol: callable(page_info: dict, task: dict) -> list[action]
where action = {"tool": "fill|select|check|click|upload|done",
                "selector": "#id", "value": "..."}.
In production the planner is Gemini (manual relay / browser / API fallback);
in tests it is a scripted stub. No credentials or API calls live here.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field

MODES = ("single", "batch", "adaptive")
DEFAULT_MODE = os.environ.get("AUTO_APPLY_PLANNER_MODE", "batch")
NO_PROGRESS_LIMIT = 3        # consecutive unchanged rounds before parking
ABSOLUTE_ROUND_CAP = 300     # backstop only; long forms stay far below
ACTION_TIMEOUT_MS = 1500

TOOLS_DESCRIPTION = (
    "Playwright tools available: fill(selector, value), select(selector, "
    "value), check(selector), click(selector), upload(selector, path), "
    "done(). Return JSON: {\"actions\": [{\"tool\": ..., \"selector\": ..., "
    "\"value\": ...}]}. You may return multiple actions as one plan; they "
    "execute in order and stop at the first failure, after which you get "
    "fresh page info."
)


@dataclass
class LoopResult:
    completed: bool
    parked_reason: str = ""
    planner_calls: int = 0
    actions_executed: int = 0
    actions_failed: int = 0
    rounds: int = 0
    wall_seconds: float = 0.0
    gate_failures: list = field(default_factory=list)
    deterministic_filled: int = 0
    ready_to_submit: bool = False  # dry-run: gate green, submit not clicked


# ---------------------------------------------------------------- page info
def page_info(page) -> dict:
    """Compact, planner-facing snapshot of the current page."""
    data = page.evaluate(
        """() => {
          const label = el => {
            const l = el.closest('label');
            return (el.getAttribute('aria-label') ||
                    (l ? l.textContent.trim().slice(0, 80) : '') || el.id || '');
          };
          const fields = [...document.querySelectorAll(
              'input, select, textarea')].filter(el => el.offsetParent !== null)
            .map(el => ({selector: '#' + el.id, id: el.id,
                         type: el.type || el.tagName.toLowerCase(),
                         label: label(el), required: !!el.required,
                         value: el.type === 'checkbox' || el.type === 'radio'
                                ? String(el.checked) : (el.value || ''),
                         options: el.tagName === 'SELECT'
                           ? [...el.options].map(o => o.value) : [],
                         option_texts: el.tagName === 'SELECT'
                           ? [...el.options].map(o => o.text.trim()) : []}));
          const buttons = [...document.querySelectorAll(
              'button, input[type=submit]')].filter(el => el.offsetParent !== null)
            .map(el => ({selector: '#' + el.id, id: el.id,
                         text: (el.textContent || el.value || '').trim()}));
          const errors = [...document.querySelectorAll(
              '[role=alert], .error, .validation-error')]
            .map(el => el.textContent.trim()).filter(Boolean);
          return {url: location.href, title: document.title,
                  fields, buttons, errors,
                  text: document.body.innerText.slice(0, 2000)};
        }""")
    data["fingerprint"] = _fingerprint(data)
    return data


def _fingerprint(info: dict) -> str:
    core = {
        "url": info.get("url"), "title": info.get("title"),
        "fields": [(f["id"], f["value"]) for f in info.get("fields", [])],
        "buttons": [b["id"] for b in info.get("buttons", [])],
        "errors": info.get("errors", []),
    }
    return hashlib.sha256(
        json.dumps(core, sort_keys=True).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- execution
def execute_action(page, action: dict) -> bool:
    tool, selector = action.get("tool"), action.get("selector", "")
    value = action.get("value", "")
    try:
        if tool == "fill":
            page.fill(selector, str(value), timeout=ACTION_TIMEOUT_MS)
        elif tool == "select":
            page.select_option(selector, value=str(value),
                               timeout=ACTION_TIMEOUT_MS)
        elif tool == "check":
            page.set_checked(selector, True, timeout=ACTION_TIMEOUT_MS)
        elif tool == "click":
            page.click(selector, timeout=ACTION_TIMEOUT_MS)
        elif tool == "upload":
            page.set_input_files(selector, str(value),
                                 timeout=ACTION_TIMEOUT_MS)
        else:
            return False
        return True
    except Exception:
        return False


# ------------------------------------------------- deterministic-first fill
def _deterministic_value(field_info: dict, task: dict):
    """Answer without Gemini: explicit task answers, then standing answers.

    Returns None when deterministic filling has no answer — only then does
    the Gemini planner need to decide that field. No verification here:
    filling is fire-and-continue, per user direction 2026-12-11.
    """
    answers = task.get("answers") or {}
    fid, label = field_info.get("id", ""), field_info.get("label", "")
    for key in (fid, label):
        if key and key in answers:
            return answers[key]
    low_label = label.lower()
    for key, value in answers.items():
        if key and key.lower() in low_label:
            return value
    if task.get("use_standing_answers", True):
        try:
            from deterministic_gate import standing_answer
            return standing_answer(label, task.get("context", ""))
        except Exception:
            return None
    return None


def deterministic_fill(page, task: dict, info: dict = None) -> int:
    """Fill every empty field deterministic code can answer. No verifier.

    Returns count filled. Selects match option value or text
    case-insensitively; unmatched selects are left for Gemini.
    """
    info = info or page_info(page)
    filled = 0
    for f in info["fields"]:
        if f["type"] in ("submit", "button", "hidden", "file"):
            continue
        if f["type"] in ("checkbox", "radio"):
            if f["value"] == "true":
                continue
        elif str(f["value"]).strip():
            continue
        value = _deterministic_value(f, task)
        if value is None or str(value) == "":
            continue
        if f["type"] == "select-one" or f.get("options"):
            opts = list(zip(f.get("options", []),
                            f.get("option_texts", [])))
            match = next((v for v, t in opts
                          if str(value).lower() in (v.lower(), t.lower())),
                         None)
            if match is None:
                continue  # Gemini's problem, not a stall
            action = {"tool": "select", "selector": f["selector"],
                      "value": match}
        elif f["type"] in ("checkbox", "radio"):
            if str(value).lower() not in ("yes", "true", "1", "on"):
                continue
            action = {"tool": "check", "selector": f["selector"]}
        else:
            action = {"tool": "fill", "selector": f["selector"],
                      "value": value}
        if execute_action(page, action):
            filled += 1
    return filled


def end_of_page_critical_check(page, task: dict) -> list:
    """The ONLY verification: once, at end of page/loop before submit.

    Required fields still empty + visible validation errors. Never runs
    per step, so it cannot stall filling (user direction 2026-12-11).
    """
    info = page_info(page)
    failures = [f"required field empty: #{f['id']} ({f['label']})"
                for f in info["fields"]
                if f["required"] and f["type"] not in ("submit", "button")
                and (not str(f["value"]).strip() or f["value"] == "false")]
    failures += [f"validation error: {e}" for e in info["errors"]]
    return failures


# ------------------------------------------------------- thin submit gates
def submit_gate(page, task: dict) -> list:
    """Critical-field readback + captcha token. Fires only before submit."""
    failures = []
    info = page_info(page)
    by_id = {f["id"]: f for f in info["fields"]}
    for selector in task.get("critical_fields", []):
        f = by_id.get(selector.lstrip("#"))
        if f is None or not str(f["value"]).strip() or f["value"] == "false":
            failures.append(f"critical field empty: {selector}")
    token = page.evaluate(
        """() => { const t = document.querySelector(
             '[name=g-recaptcha-response], [name=h-captcha-response],'
             + ' [name=cf-turnstile-response]');
           return t ? t.value.length : -1; }""")
    if token == 0:
        failures.append("captcha token empty")
    return failures


def confirmation_evidence(page) -> bool:
    text = page.evaluate("() => document.body.innerText.toLowerCase()")
    return any(p in text for p in (
        "application submitted", "thank you for applying",
        "application received", "successfully submitted"))


# ---------------------------------------------------------------- the loop
def run_loop(page, task: dict, planner, mode: str = DEFAULT_MODE,
             log=lambda *a: None) -> LoopResult:
    if mode not in MODES:
        raise ValueError(f"unknown planner mode: {mode}")
    result = LoopResult(completed=False)
    start = time.time()
    last_fingerprint, unchanged = None, 0
    single_next = False  # adaptive: drop to single-step after trouble
    last_gate_failure, gate_repeats = None, 0

    for round_no in range(1, ABSOLUTE_ROUND_CAP + 1):
        result.rounds = round_no
        info = page_info(page)
        if info["fingerprint"] == last_fingerprint:
            unchanged += 1
            if unchanged >= NO_PROGRESS_LIMIT:
                result.parked_reason = (
                    f"no progress for {unchanged} rounds; parked")
                break
        else:
            unchanged = 0
        last_fingerprint = info["fingerprint"]

        # Deterministic first, every round (new pages included); Gemini
        # only decides what deterministic filling could not answer.
        det = deterministic_fill(page, task, info)
        if det:
            result.deterministic_filled += det
            info = page_info(page)
            last_fingerprint = info["fingerprint"]

        plan = planner(info, task) or []
        result.planner_calls += 1
        if not plan or plan[0].get("tool") == "done":
            result.completed = confirmation_evidence(page) or not task.get(
                "require_confirmation", True)
            if not result.completed:
                result.parked_reason = "planner done without confirmation"
            break

        take = 1 if (mode == "single" or (mode == "adaptive" and single_next)
                     ) else len(plan)
        single_next = False
        for action in plan[:take]:
            if action.get("tool") == "click" and action.get(
                    "selector") == task.get("submit_selector"):
                failures = (submit_gate(page, task)
                            + end_of_page_critical_check(page, task))
                if failures:
                    # Newly revealed required fields (dynamic forms) mean
                    # the batch plan went stale: replan, don't park. Park
                    # only when the identical gate failure repeats.
                    key = "; ".join(sorted(failures))
                    gate_repeats = (gate_repeats + 1
                                    if key == last_gate_failure else 1)
                    last_gate_failure = key
                    result.gate_failures.extend(failures)
                    if gate_repeats >= NO_PROGRESS_LIMIT:
                        result.parked_reason = (
                            "submit gate blocked: " + key)
                        result.wall_seconds = time.time() - start
                        return result
                    log(f"[loop] submit gate replanning: {key}")
                    break
                if task.get("stop_before_submit"):
                    result.ready_to_submit = True
                    result.parked_reason = (
                        "dry-run: stopped before submit, gate green")
                    result.wall_seconds = time.time() - start
                    return result
            ok = execute_action(page, action)
            result.actions_executed += 1
            if not ok:
                result.actions_failed += 1
                single_next = True   # stale plan: re-observe before more
                log(f"[loop] action failed, replanning: {action}")
                break                # never continue a stale batch
        if page_info(page)["errors"]:
            single_next = True       # validation errors: go careful
    else:
        result.parked_reason = "absolute round cap reached; parked"

    result.wall_seconds = time.time() - start
    return result

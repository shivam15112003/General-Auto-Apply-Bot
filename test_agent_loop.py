#!/usr/bin/env python3
"""Agent-loop tests: observe->decide->act->verify at every stage.

Fixtures only. No submission, no Gemini/API calls, no network.
"""
import tempfile
from pathlib import Path

import agent_loop as al

PASS = FAIL = 0


def case(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS {name}")
    else:
        FAIL += 1
        print(f"FAIL {name} {detail}")


GOOD_JD = (
    "Robotics Perception Intern, Spring 2027, January to May 2027. "
    "Currently pursuing a master's degree in robotics, computer science, "
    "or a related field; master's students are eligible. Graduating "
    "May 2027. Work on perception, SLAM, planning and controls for "
    "autonomous robots using ROS 2, Python and C++. Full-time internship, "
    "degree-related, on-site in Austin. We welcome F-1 students authorized "
    "through CPT or OPT. " * 3)


def main():
    # ---- FIND: live-posting gate re-checks actual JD text
    v = al.live_posting_gate(GOOD_JD, title="Robotics Perception Intern",
                             company="Example Robotics",
                             url="https://example.com/jobs/123456")
    case("find: good live JD allowed", v["allowed"], str(v))
    v = al.live_posting_gate("Job not found. " + GOOD_JD,
                             title="Robotics Intern", company="X",
                             url="https://example.com/jobs/123456")
    case("find: gone posting parked", not v["allowed"], str(v))
    v = al.live_posting_gate("short", title="x", company="y", url="z")
    case("find: unverifiable page parked", not v["allowed"], str(v))
    v = al.live_posting_gate(
        GOOD_JD + " Applicants must be U.S. citizens with an active "
                  "security clearance.",
        title="Robotics Perception Intern", company="Example Robotics",
        url="https://example.com/jobs/123456")
    case("find: citizenship/clearance JD rejected", not v["allowed"], str(v))

    # ---- TAILOR: score gate, best trial, unscored parks
    g = al.score_gate([{"targeted": 95, "general": 92, "path": "a"},
                       {"targeted": 98, "general": 90, "path": "b"},
                       {"targeted": 98, "general": 94, "path": "c"}])
    case("tailor: best by targeted then general",
         g["allowed"] and g["best"]["path"] == "c", str(g))
    g = al.score_gate([{"targeted": 99, "general": 89, "path": "a"}])
    case("tailor: general under 90 blocks", not g["allowed"], str(g))
    g = al.score_gate([{"targeted": None, "general": None, "path": "a"}])
    case("tailor: unscored parks, never submits", not g["allowed"], str(g))
    g = al.score_gate([])
    case("tailor: no trials parks", not g["allowed"], str(g))

    # ---- OBSERVE/DECIDE page state
    base = {"url": "u", "title": "t", "fields": [], "visible_fields": 5,
            "required_missing": [], "captcha": "", "captcha_type": "",
            "captcha_token_len": 0, "login_wall": False, "bot_wall": False}
    case("decide: ready page", al.page_decision(base)["action"] == "submit-ready")
    case("decide: missing required -> fill",
         al.page_decision({**base, "required_missing": ["Email"]})["action"] == "fill")
    case("decide: unsolved captcha -> captcha",
         al.page_decision({**base, "captcha": "iframe[src*=recaptcha]",
                           "captcha_type": "recaptcha"})["action"] == "captcha")
    case("decide: bot wall parks",
         al.page_decision({**base, "bot_wall": True})["action"] == "park")
    case("decide: no form -> navigate",
         al.page_decision({**base, "visible_fields": 0})["action"] == "navigate")
    case("decide: login wall no form parks",
         al.page_decision({**base, "visible_fields": 0,
                           "login_wall": True})["action"] == "park")

    # ---- FILL decide: deterministic first, judgment only when needed
    d = al.field_decision({"label": "Are you authorized to work in the US?",
                           "type": "radio", "required": True})
    case("fill: standing answer deterministic",
         d["action"] == "fill" and d["value"] == "Yes", str(d))
    d = al.field_decision({"label": "Why do you want to work here?",
                           "type": "textarea", "required": True})
    case("fill: essay goes to Gemini judgment", d["action"] == "gemini", str(d))
    d = al.field_decision({"label": "Gender", "type": "select", "required": False})
    case("fill: voluntary demographic skipped", d["action"] == "skip", str(d))
    d = al.field_decision({"label": "Email", "type": "email", "required": True},
                          value_map=[(r"e-?mail", "your-email@example.com")])
    case("fill: applicant.json value used",
         d["action"] == "fill" and d["source"] == "applicant.json", str(d))
    prompt = al.gemini_judgment_prompt(
        {"title": "Robotics Intern", "company": "Acme", "url": "u"},
        base, [{"label": "Why us?", "type": "textarea", "required": True}])
    case("fill: judgment prompt forbids inventing + carries observation",
         "Never invent" in prompt and "Why us?" in prompt
         and "Acme" in prompt, prompt[:120])

    # ---- VERIFY fill readback in full + bounded repair escalation
    expected = [{"label": "Email", "value": "your-email@example.com"},
                {"label": "Phone", "value": ""}]
    readback = [{"label": "Email", "type": "email",
                 "value": "your-email@example.com"},
                {"label": "Phone", "type": "tel", "value": ""}]
    v = al.verify_fill(expected, readback)
    case("verify: empty field is a mismatch",
         not v["ok"] and len(v["mismatches"]) == 1, str(v))
    plan0 = al.repair_plan(v["mismatches"], 0)
    plan1 = al.repair_plan(v["mismatches"], 1)
    case("verify: repair strategy escalates",
         plan0[0]["strategy"] == "js-set"
         and plan1[0]["strategy"] == "real-keystrokes", str(plan1))
    case("verify: repairs bounded then park",
         al.repair_plan(v["mismatches"], al.MAX_FILL_REPAIRS) == [])
    v = al.verify_fill(expected, [
        {"label": "Email", "type": "email",
         "value": "your-email@example.com"},
        {"label": "Phone", "type": "tel", "value": ""}])
    case("verify: full readback passes", v["ok"], str(v))

    # ---- CAPTCHA gate
    obs = {**base, "captcha": "iframe[src*=hcaptcha]", "captcha_type": "hcaptcha"}
    case("captcha: bounded attempt allowed",
         al.captcha_gate(obs, 0)["action"] == "attempt")
    case("captcha: exhausted parks, never submits past it",
         al.captcha_gate(obs, al.CAPTCHA_MAX_ATTEMPTS)["action"] == "park")
    case("captcha: token present proceeds",
         al.captcha_gate({**obs, "captcha_token_len": 120}, 2)["action"] == "proceed")
    case("captcha: absent proceeds",
         al.captcha_gate(base, 0)["action"] == "proceed")

    # ---- SUBMIT gate + once-only guard + snapshot
    with tempfile.TemporaryDirectory() as td:
        cp = al.Checkpoint(Path(td) / "cp.json")
        guard = al.SubmitGuard(cp)
        key = al.job_key({"url": "https://example.com/jobs/1",
                          "company": "Acme", "title": "Intern"})
        good_score = al.score_gate([{"targeted": 95, "general": 95}])
        gate = al.pre_submit_gate(base, guard, key, good_score)
        case("submit: all gates pass", gate["allowed"], str(gate))
        gate = al.pre_submit_gate(base, guard, key,
                                  al.score_gate([{"targeted": 80,
                                                  "general": 95}]))
        case("submit: low score blocks", not gate["allowed"], str(gate))
        gate = al.pre_submit_gate({**base, "required_missing": ["Email"]},
                                  guard, key, good_score)
        case("submit: missing required blocks", not gate["allowed"], str(gate))
        gate = al.pre_submit_gate(obs, guard, key, good_score)
        case("submit: unsolved captcha blocks", not gate["allowed"], str(gate))
        snap = al.pre_submit_snapshot(
            {**base, "fields": [{"label": "Email", "type": "email",
                                 "value": "a@b.c", "visible": True}]},
            docs=["resume.pdf"])
        case("submit: snapshot captures fields+docs",
             snap["fields"][0]["value"] == "a@b.c"
             and snap["docs"] == ["resume.pdf"], str(snap))
        guard.mark_clicked(key)
        case("submit: second click refused same run",
             not guard.may_submit(key)["allowed"])
        cp.finish(key, "successful", confirmation="application received")
        guard2 = al.SubmitGuard(al.Checkpoint(Path(td) / "cp.json"))
        case("submit: finished job refused after restart (dedupe)",
             not guard2.may_submit(key)["allowed"])
        case("checkpoint: outcome survives restart",
             al.Checkpoint(Path(td) / "cp.json").outcome_of(key) == "successful")

    # ---- VERIFY submission classification
    c = al.classify_submission(confirmation="application received")
    case("verify-submit: evidence = successful", c["outcome"] == "successful")
    c = al.classify_submission(email_confirmation="confirmation email received")
    case("verify-submit: email evidence = successful",
         c["outcome"] == "successful")
    c = al.classify_submission()
    case("verify-submit: no evidence = unconfirmed, not success",
         c["outcome"] == "submission-unconfirmed", str(c))
    c = al.classify_submission(error="submit button detached")
    case("verify-submit: error = failed", c["outcome"] == "failed")

    # ---- RECOVERY: retry browser first, API only after exhaustion, park
    r = al.recovery_decision("Gemini 503 overloaded", 0, "tailor")
    case("recover: retry Gemini browser first, no API",
         r["action"] == "retry", str(r))
    r = al.recovery_decision("Gemini 503 overloaded", al.MAX_STAGE_ATTEMPTS,
                             "tailor")
    case("recover: Hydrogen API only after browser exhausted",
         r["action"] == "api-fallback" and "flash-lite" in r["reason"], str(r))
    r = al.recovery_decision("stale element reference", 0, "fill")
    case("recover: stale page retries", r["action"] == "retry", str(r))
    r = al.recovery_decision("unknown fatal", 0, "fill")
    case("recover: unknown parks and continues", r["action"] == "park", str(r))

    # ---- run_stage: flaky stage recovers; hopeless stage parks
    with tempfile.TemporaryDirectory() as td:
        cp = al.Checkpoint(Path(td) / "cp.json")
        loop = al.AgentLoop({"url": "u1", "company": "Acme", "title": "Intern"},
                            cp, echo=False)
        calls = {"n": 0}

        def flaky(attempt):
            calls["n"] += 1
            if attempt == 0:
                raise TimeoutError("navigation timeout")
            return {"ok": True, "detail": "recovered"}

        result = al.run_stage(loop, "fill", flaky)
        case("loop: flaky stage recovers and verifies",
             result.get("ok") and calls["n"] == 2, str(result))
        loop2 = al.AgentLoop({"url": "u2", "company": "Acme", "title": "Intern"},
                             cp, echo=False)
        result = al.run_stage(loop2, "captcha",
                              lambda a: {"park": "captcha unsolved",
                                         "outcome": "ready-for-review"})
        case("loop: hopeless stage parks with reason",
             result["outcome"] == "ready-for-review"
             and "captcha" in result["reason"], str(result))
        case("loop: parked job checkpointed finished",
             cp.is_finished(loop2.key))

    case("api: zero API calls in loop tests", al.api_call_count() == 0,
         str(al.api_call_count()))
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())

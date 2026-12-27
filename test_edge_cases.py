#!/usr/bin/env python3
"""Edge-case matrix tests for the whole bot. Fixtures only, no submission,
no Gemini/API calls. Each case prints PASS/FAIL/PARK with its category."""
import tempfile
from pathlib import Path

import agent_loop as al

ROWS = []


def case(category, name, ok, detail=""):
    ROWS.append((category, name, "PASS" if ok else "FAIL", detail))
    print(f"{'PASS' if ok else 'FAIL'} [{category}] {name} {detail}")


def park(category, name, detail):
    ROWS.append((category, name, "PARK", detail))
    print(f"PARK [{category}] {name} {detail}")


BASE = {"url": "u", "title": "t", "text_head": "", "fields": [],
        "visible_fields": 5, "required_missing": [], "captcha": "",
        "captcha_type": "", "captcha_token_len": 0, "login_wall": False,
        "bot_wall": False, "has_submit": True, "has_next": False,
        "validation_errors": []}
JD = ("Robotics Intern Spring 2027 January to May 2027. Master's students "
      "eligible, graduating May 2027. Perception SLAM planning controls "
      "ROS 2 Python C++. F-1 CPT or OPT welcome. " * 4)


def main():
    # DISCOVERY
    case("discovery", "stale/gone posting parks",
         not al.live_posting_gate("Job not found " + JD, title="Intern",
                                  company="X", url="u")["allowed"])
    case("discovery", "ineligible citizenship JD rejected",
         not al.live_posting_gate(JD + " U.S. citizens only.",
                                  title="Robotics Intern", company="X",
                                  url="u")["allowed"])
    case("discovery", "capped employer rejected",
         not al.live_posting_gate(JD, title="Robotics Intern",
                                  company="Waymo", url="u")["allowed"])
    case("discovery", "good JD allowed",
         al.live_posting_gate(JD, title="Robotics Intern", company="Acme",
                              url="https://example.com/jobs/987654")["allowed"])
    park("discovery", "duplicate posting",
         "all-list dedupe in deterministic_gate/job_criteria; covered by "
         "test_gate_cases + test_discovery_cases")

    # NAVIGATION
    case("navigation", "apply-button landing (no form) -> navigate",
         al.page_decision({**BASE, "visible_fields": 0})["action"] == "navigate")
    case("navigation", "login wall -> park",
         al.page_decision({**BASE, "visible_fields": 0,
                           "login_wall": True})["action"] == "park")
    case("navigation", "bot-check wall -> park",
         al.page_decision({**BASE, "bot_wall": True})["action"] == "park")
    case("navigation", "gone posting -> park",
         al.page_decision({**BASE, "visible_fields": 0,
                           "text_head": "Job not found"})["action"] == "park")
    case("navigation", "multi-page Next -> advance not submit",
         al.page_decision({**BASE, "has_next": True,
                           "has_submit": False})["action"] == "advance")
    case("navigation", "session timeout (login wall mid-form) -> fill/park",
         al.page_decision({**BASE, "login_wall": True,
                           "required_missing": ["Email"]})["action"] == "fill")
    case("navigation", "observe failure -> recover",
         al.page_decision({**BASE, "observe_error": "Timeout"})["action"]
         == "recover")

    # FILLING
    for label, typ, want in [
            ("First Name", "text", "fill"), ("Email", "email", "fill"),
            ("Phone", "tel", "fill"), ("Country", "combobox", "gemini"),
            ("Start Date", "date", "gemini"),
            ("Why this company?", "textarea", "gemini"),
            ("Gender", "select", "skip")]:
        d = al.field_decision({"label": label, "type": typ, "required": True},
                              value_map=[(r"first name", "Shivam"),
                                         (r"e-?mail", "a@b.c"),
                                         (r"phone", "+1")])
        case("filling", f"{typ} field decision", d["action"] == want, str(d))
    case("filling", "conditional other -> standing/field map",
         al.field_decision({"label": "If you selected other, specify",
                            "type": "text", "required": True},
                           value_map=[(r"if you selected other", "N/A")]
                           )["action"] == "fill")
    case("filling", "validation errors -> repair",
         al.page_decision({**BASE, "validation_errors": ["Invalid email"]}
                          )["action"] == "repair")
    v = al.validate_value("x" * 500, {"maxlength": 100})
    case("filling", "character limit detected", not v["ok"]
         and len(v["value"]) == 100)
    case("filling", "upload pdf accepted",
         al.upload_gate("resume.pdf", 200_000)["allowed"])
    case("filling", "upload wrong type rejected",
         not al.upload_gate("resume.exe", 200_000)["allowed"])
    case("filling", "upload oversize rejected",
         not al.upload_gate("resume.pdf", 50_000_000)["allowed"])
    case("filling", "upload empty rejected",
         not al.upload_gate("resume.pdf", 0)["allowed"])
    v = al.verify_fill(
        [{"label": "Phone", "value": ""},
         {"label": "Attach", "value": "resume.pdf"}],
        [{"label": "Phone", "type": "tel", "value": ""},
         {"label": "Resume", "type": "file", "file": "resume.pdf",
          "value": ""}])
    case("filling", "readback phone-format + upload-label tolerant", v["ok"],
         str(v))

    # CAPTCHA all types: strategy exists, bounded, token-verified
    for ctype in ("recaptcha_checkbox", "recaptcha_image",
                  "recaptcha_audio", "hcaptcha", "turnstile",
                  "geetest_slider", "geetest_click", "shape_match",
                  "arkose", "text", "image_select", "unknown"):
        st = al.captcha_strategy(ctype)
        case("captcha", f"{ctype} strategy wired",
             bool(st["solver"]) and st["max_attempts"] == 2
             and "token" in st["verify"], st["solver"])
    case("captcha", "unsolved blocks submit gate",
         not al.pre_submit_gate(
             {**BASE, "captcha": "iframe[src*=recaptcha]",
              "captcha_type": "recaptcha"}, al.SubmitGuard(), "k",
             al.score_gate([{"targeted": 95, "general": 95}]))["allowed"])
    case("captcha", "solved token allows submit gate",
         al.pre_submit_gate(
             {**BASE, "captcha": "iframe[src*=recaptcha]",
              "captcha_type": "recaptcha", "captcha_token_len": 200},
             al.SubmitGuard(), "k2",
             al.score_gate([{"targeted": 95, "general": 95}]))["allowed"])

    # SUBMIT
    with tempfile.TemporaryDirectory() as td:
        cp = al.Checkpoint(Path(td) / "cp.json")
        guard = al.SubmitGuard(cp)
        guard.mark_clicked("job1")
        case("submit", "double-click guard",
             not guard.may_submit("job1")["allowed"])
        cp.finish("job1", "successful", confirmation="received")
        case("submit", "restart duplicate guard",
             not al.SubmitGuard(al.Checkpoint(Path(td) / "cp.json"))
             .may_submit("job1")["allowed"])
    case("submit", "network failure mid-submit -> failed/unconfirmed",
         al.classify_submission(error="net::ERR_CONNECTION_RESET")
         ["outcome"] == "failed")
    case("submit", "ambiguous result -> unconfirmed, no resubmit",
         al.classify_submission()["outcome"] == "submission-unconfirmed")

    # VERIFICATION
    case("verification", "confirmation text -> successful",
         al.classify_submission(confirmation="application received")
         ["outcome"] == "successful")
    case("verification", "email confirmation -> successful",
         al.classify_submission(email_confirmation="email received")
         ["outcome"] == "successful")
    case("verification", "false success (click only) rejected",
         al.classify_submission()["outcome"] != "successful")
    case("verification", "missing-required gate blocks",
         not al.pre_submit_gate({**BASE, "required_missing": ["Email"]},
                                al.SubmitGuard(), "k3",
                                al.score_gate([{"targeted": 95,
                                                "general": 95}]))["allowed"])
    case("verification", "score floor blocks",
         not al.pre_submit_gate(BASE, al.SubmitGuard(), "k4",
                                al.score_gate([{"targeted": 95,
                                                "general": 85}]))["allowed"])

    # RECOVERY
    case("recovery", "Gemini error retries browser first",
         al.recovery_decision("Gemini 503", 0, "tailor")["action"] == "retry")
    case("recovery", "API fallback only after exhaustion",
         al.recovery_decision("Gemini 503", 3, "tailor")["action"]
         == "api-fallback")
    case("recovery", "stale page retries",
         al.recovery_decision("stale element", 0, "fill")["action"] == "retry")
    with tempfile.TemporaryDirectory() as td:
        cp = al.Checkpoint(Path(td) / "cp.json")
        cp.finish("done-job", "skipped", "dedupe")
        case("recovery", "crash/resume skips finished jobs",
             al.Checkpoint(Path(td) / "cp.json").is_finished("done-job"))
    case("recovery", "API call count zero", al.api_call_count() == 0)

    fails = [r for r in ROWS if r[2] == "FAIL"]
    print(f"\nEDGE MATRIX: {len(ROWS)} cases | "
          f"pass={sum(1 for r in ROWS if r[2]=='PASS')} "
          f"park={sum(1 for r in ROWS if r[2]=='PARK')} fail={len(fails)}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())

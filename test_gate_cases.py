#!/usr/bin/env python3
"""Test cases: captcha handling, submission verification, duplicate/false-success.

Local data: pages only — no real submission, no account, no Gemini/API.
Run: .venv/bin/python test_gate_cases.py
"""
import os
from pathlib import Path

os.environ.setdefault("AUTO_APPLY_BROWSER_ONLY", "1")
try:
    from headless_hardening import local_proxy_if_listening
    _proxy = local_proxy_if_listening()
    if _proxy:
        os.environ.setdefault("AUTO_APPLY_PROXY_SERVER", _proxy)
except Exception:
    pass
os.environ.setdefault("AUTO_APPLY_PROFILE_DIR",
                      str(Path(__file__).parent / ".browser-runtime/profile-tests"))

import general_auto_apply as g
g.APPLY_REPORT_PATH = Path("/tmp/test_apply_report.md")
from deterministic_gate import (captcha_present, confirmation_evidence,
                                dedupe_status, missing_required,
                                read_back_fields, standing_answer)
from dry_run_forms import try_captcha

CASES = []


def case(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))
    print(("PASS" if ok else "FAIL"), name, detail)


def main():
    # --- standing answers / deterministic-first ---
    case("standing: authorized US", standing_answer(
        "Are you legally authorized to work in the United States?") == "Yes")
    case("standing: sponsorship", standing_answer(
        "Will you now or in the future require sponsorship?") == "Yes")
    case("standing: citizen No", standing_answer("Are you a U.S. citizen?") == "No")
    case("standing: pronunciation", standing_answer(
        "How do you pronounce your name?") == "shee-VAHM SHAR-mah")
    case("judgment: essay not standing", standing_answer(
        "Why do you want to work here?") is None)

    # --- dedupe: duplicate-submit prevention ---
    dup = dedupe_status("Rugged Robotics",
                        "Robotic Software Intern/Co-op (Spring or Summer 2027)",
                        "https://job-boards.greenhouse.io/ruggedrobotics/jobs/4730908005")
    case("dedupe: already-submitted blocked", dup["blocked"], str(dup["hits"][:1]))
    fresh = dedupe_status("Anyware Robotics", "Robotics Infrastructure Software Intern",
                          "https://jobs.gusto.com/postings/anyware-robotics-x")
    case("dedupe: fresh not blocked", not fresh["blocked"])
    reap = dedupe_status("Symbotic", "Co-op - Robot Perception",
                         "https://symbotic.wd504.myworkdayjobs.com/x_R8113")
    case("dedupe: rejected reapply allowed",
         reap["reapply_after_rejection"] and not reap["blocked"])

    driver = g.create_driver(headless=True, require_persistent_profile=True)
    try:
        # --- pre-submit gate: required empty blocks, filled passes ---
        driver.get("data:text/html,<title>form</title>"
                   "<label for=n>Full name *</label><input id=n required>"
                   "<label for=e>Email *</label><input id=e type=email required>"
                   "<label>Authorized? <input type=radio name=a value=Yes>Yes</label>"
                   "<label><input type=radio name=a value=No>No</label>")
        miss = [m["label"] for m in missing_required(driver)]
        case("pre-submit: empty required detected", len(miss) >= 2, str(miss))
        driver.execute_script(
            "document.getElementById('n').value='Your Name';"
            "document.getElementById('e').value='your-email@example.com';"
            "document.querySelector('[value=Yes]').click();")
        case("pre-submit: filled required passes",
             missing_required(driver) == [], str(missing_required(driver)))
        rb = read_back_fields(driver)
        case("readback: values in full",
             any(f["value"] == "Your Name" for f in rb), str(rb)[:160])

        # --- false-success detection: form page is NOT confirmation ---
        case("verify: form page not success", confirmation_evidence(driver) == "")
        driver.get("data:text/html,<title>Apply</title><p>Submit application</p>")
        case("verify: submit-button page not success",
             confirmation_evidence(driver) == "")
        # --- confirmation page/text/URL ---
        driver.get("data:text/html,<title>Done</title>"
                   "<h1>Thank you for applying</h1><p>Application received.</p>")
        case("verify: confirmation text detected",
             bool(confirmation_evidence(driver)), confirmation_evidence(driver))
        driver.get("data:text/html,<title>x</title><p>We have received your application.</p>")
        case("verify: received text detected", bool(confirmation_evidence(driver)))

        # --- captcha: absent, present-bounded, token check ---
        driver.get("data:text/html,<title>plain</title><input id=x>")
        case("captcha: absent detected", captcha_present(driver) == "")
        case("captcha: absent attempt no-op", try_captcha(driver) == "none present")
        driver.get("data:text/html,<title>c</title>"
                   "<div class='g-recaptcha' style='width:300px;height:80px'></div>"
                   "<textarea name='g-recaptcha-response' style='display:none'></textarea>")
        case("captcha: present detected", bool(captcha_present(driver)),
             captcha_present(driver))
        out = try_captcha(driver)
        case("captcha: bounded attempt, no loop/submit",
             "bounded attempt" in out or "parked after" in out, out)
        case("captcha: still not submitted", confirmation_evidence(driver) == "")
    finally:
        driver.quit()

    failed = [c for c in CASES if not c[1]]
    print(f"\n{len(CASES)-len(failed)}/{len(CASES)} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()

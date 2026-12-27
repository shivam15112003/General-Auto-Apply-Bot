"""ATS/non-ATS shapes through the verifier-free batch loop (2026-12-11).

Deterministic filling first (standing answers + task answers), Gemini
stub only for the rest, batch plan per call, no per-step verifier,
critical check only at end of page/submit. Dry: fixture submits only.
"""
import pytest

pytest.importorskip("playwright")

from gemini_playwright_loop import (deterministic_fill,
                                    end_of_page_critical_check, run_loop)

CONFIRM = ("<h1>Thank you for applying</h1>"
           "<p>Your application submitted successfully.</p>")
SUBMIT_JS = ("onclick=\"if([...document.querySelectorAll("
             "'input,select,textarea')].some(i=>i.required&&!i.value))"
             "return;document.body.innerHTML='%s'\"" % CONFIRM)

FIXTURES = {
    # Greenhouse shape: labelled inputs, select questions, file upload,
    # standing-answer screening questions.
    "greenhouse": f"""<html><body>
      <label>First Name <input id=first_name required></label>
      <label>Email <input id=email type=email required></label>
      <label>Resume <input id=resume type=file></label>
      <label>Are you legally authorized to work in the United States?
        <select id=auth required><option value=''>Select</option>
        <option>Yes</option><option>No</option></select></label>
      <label>Will you now or in the future require sponsorship?
        <select id=sponsor required><option value=''>Select</option>
        <option>Yes</option><option>No</option></select></label>
      <label>Why this company? <textarea id=why required></textarea></label>
      <button id=submit {SUBMIT_JS}>Submit Application</button>
      </body></html>""",
    # Ashby shape: yes/no selects + custom question.
    "ashby": f"""<html><body>
      <label>Full name <input id=name required></label>
      <label>Are you a U.S. citizen?
        <select id=citizen required><option value=''>Select</option>
        <option value=yes>Yes</option><option value=no>No</option>
        </select></label>
      <label>LinkedIn URL <input id=linkedin required></label>
      <button id=submit {SUBMIT_JS}>Submit</button></body></html>""",
    # Lever shape: cards, additional info textarea.
    "lever": f"""<html><body>
      <label>Full name <input id=name required></label>
      <label>Current location <input id=location required></label>
      <label>Are you willing to relocate?
        <select id=relocate required><option value=''>Select</option>
        <option>Yes</option><option>No</option></select></label>
      <label>Additional information
        <textarea id=additional required></textarea></label>
      <button id=submit {SUBMIT_JS}>Submit application</button>
      </body></html>""",
    # Workday shape: multi-step, Next advance, experience rows page 2.
    "workday": """<html><body><div id=step></div>
      <button id=next>Next</button>
      <button id=submit style='display:none'>Submit</button>
      <script>
      let step=0;
      const pages=[
        `<label>Legal First Name <input id=first required></label>
         <label>Are you a permanent resident?
           <select id=pr required><option value=''>Select</option>
           <option>Yes</option><option>No</option></select></label>`,
        `<label>Employer <input id=employer required></label>
         <label>Job Title <input id=title required></label>
         <label>Have you ever been convicted of a felony?
           <select id=felony required><option value=''>Select</option>
           <option>Yes</option><option>No</option></select></label>`];
      function render(){document.getElementById('step').innerHTML=pages[step];
        document.getElementById('next').style.display=step<1?'':'none';
        document.getElementById('submit').style.display=step<1?'none':'';}
      render();
      document.getElementById('next').onclick=()=>{
        if([...document.querySelectorAll('input,select')]
            .some(i=>i.required&&!i.value))return; step++; render();};
      document.getElementById('submit').onclick=()=>{
        if([...document.querySelectorAll('input,select')]
            .some(i=>i.required&&!i.value))return;
        document.body.innerHTML=`%s`;};
      </script></body></html>""" % CONFIRM,
    # Non-ATS custom: dynamic reveal + radio + date-ish text.
    "custom_non_ats": f"""<html><body>
      <label>Your name <input id=name required></label>
      <label>Start date <input id=start required></label>
      <label><input type=checkbox id=remote> Remote OK</label>
      <label>Cover note <textarea id=note required></textarea></label>
      <button id=submit {SUBMIT_JS}>Apply now</button></body></html>""",
    # Page-advance failure: Next never advances (server error banner).
    "advance_fails": """<html><body>
      <label>Name <input id=name required></label>
      <div id=err></div><button id=next>Next</button>
      <script>document.getElementById('next').onclick=()=>{
        document.getElementById('err').innerHTML=
          '<div class=error>Something went wrong, try again</div>';};
      </script></body></html>""",
    # Captcha token present but empty: gate must block submit.
    "captcha_empty": f"""<html><body>
      <label>Name <input id=name required></label>
      <textarea name=g-recaptcha-response style='display:none'></textarea>
      <button id=submit {SUBMIT_JS}>Submit</button></body></html>""",
}

ANSWERS = {"first_name": "Shivam", "name": "Your Name",
           "email": "a@b.com", "first": "Shivam",
           "linkedin": "https://linkedin.com/in/your-linkedin",
           "location": "Tempe, AZ", "employer": "RSRTechno",
           "title": "Machine Learning Engineer", "start": "Jan 2027",
           "why": "Robotics fit.", "additional": "Available Jan 2027.",
           "note": "Excited to apply.", "remote": "Yes"}


def make_planner():
    """Gemini stub: fills only what deterministic left, then advances."""
    def planner(info, task):
        actions = []
        for f in info["fields"]:
            if f["type"] in ("submit", "button", "hidden", "file"):
                continue
            if f["type"] in ("checkbox", "radio"):
                if f["value"] != "true" and ANSWERS.get(f["id"]) == "Yes":
                    actions.append({"tool": "check",
                                    "selector": f["selector"]})
                continue
            if str(f["value"]).strip():
                continue
            value = ANSWERS.get(f["id"], "x")
            tool = "select" if f["type"] == "select-one" else "fill"
            if tool == "select" and value not in f.get("options", []):
                value = next((o for o in f["options"] if o), value)
            actions.append({"tool": tool, "selector": f["selector"],
                            "value": value})
        buttons = {b["id"] for b in info["buttons"]}
        if "submit" in buttons:
            actions.append({"tool": "click", "selector": "#submit"})
        elif "next" in buttons:
            actions.append({"tool": "click", "selector": "#next"})
        else:
            actions.append({"tool": "done"})
        return actions
    return planner


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        yield b
        b.close()


def _run(browser, fixture, mode="batch", **task_over):
    page = browser.new_context().new_page()
    page.set_content(FIXTURES[fixture])
    task = {"submit_selector": "#submit", "critical_fields": [],
            "require_confirmation": True, "answers": ANSWERS}
    task.update(task_over)
    result = run_loop(page, task, make_planner(), mode=mode)
    page.context.close()
    return result


@pytest.mark.parametrize("fixture",
                         ["greenhouse", "ashby", "lever", "workday",
                          "custom_non_ats"])
def test_ats_and_non_ats_complete_batch(browser, fixture):
    r = _run(browser, fixture)
    assert r.completed, f"{fixture}: {r.parked_reason}"
    assert r.deterministic_filled >= 2  # deterministic did real work
    assert r.planner_calls <= 4         # batch: few Gemini calls


def test_deterministic_standing_answers_without_gemini(browser):
    page = browser.new_context().new_page()
    page.set_content(FIXTURES["greenhouse"])
    filled = deterministic_fill(page, {"answers": ANSWERS})
    values = page.evaluate(
        "() => ({auth: document.getElementById('auth').value,"
        " sponsor: document.getElementById('sponsor').value})")
    page.context.close()
    assert filled >= 4
    assert values == {"auth": "Yes", "sponsor": "Yes"}


def test_citizen_standing_answer_maps_to_option_value(browser):
    page = browser.new_context().new_page()
    page.set_content(FIXTURES["ashby"])
    deterministic_fill(page, {"answers": ANSWERS})
    value = page.evaluate("() => document.getElementById('citizen').value")
    page.context.close()
    assert value == "no"  # standing "No" matched option text, value stored


def test_advance_failure_parks_not_loops(browser):
    r = _run(browser, "advance_fails")
    assert not r.completed
    assert "no progress" in r.parked_reason
    assert r.rounds <= 8


def test_captcha_empty_token_blocks_at_gate_only(browser):
    r = _run(browser, "captcha_empty")
    assert not r.completed
    assert any("captcha" in f for f in r.gate_failures)


def test_stop_before_submit_dry_run(browser):
    r = _run(browser, "greenhouse", stop_before_submit=True)
    assert not r.completed and r.ready_to_submit
    assert "dry-run" in r.parked_reason


def test_end_of_page_check_reports_required_and_errors(browser):
    page = browser.new_context().new_page()
    page.set_content(FIXTURES["lever"])
    failures = end_of_page_critical_check(page, {})
    page.context.close()
    assert len(failures) >= 3  # all required empty, reported once at end


def test_planner_done_without_confirmation_parks(browser):
    page = browser.new_context().new_page()
    page.set_content(FIXTURES["lever"])
    r = run_loop(page, {"submit_selector": "#submit",
                        "require_confirmation": True, "answers": {}},
                 lambda info, task: [{"tool": "done"}], mode="batch")
    page.context.close()
    assert not r.completed
    assert "without confirmation" in r.parked_reason

"""Batch loop across ATS-shape fixtures (Greenhouse/Ashby/Lever/Workday/custom).

Real-job dry tests cannot run from this server: Playwright Chromium
cannot tunnel through the egress proxy (ERR_TUNNEL_CONNECTION_FAILED,
verified 2026-12-11), though curl reaches ATS hosts. These fixtures
reproduce each ATS family's structural patterns (card questions, location
autocomplete, multi-step wizard, custom comboboxes) so the loop is
generalized across shapes; live proof is tomorrow's monitored run.
Dry only: no submissions, no API calls. Resume code untouched.
"""
import pytest

pytest.importorskip("playwright")

from gemini_playwright_loop import run_loop
from planner_mode_benchmark import CONFIRM, make_planner

TASK = {"submit_selector": "#submit", "critical_fields": [],
        "require_confirmation": True}

GREENHOUSE = """<html><body><h1>Apply</h1>
<label>First Name <input id=first_name required></label>
<label>Last Name <input id=last_name required></label>
<label>Email <input id=email required></label>
<label>Phone <input id=phone required></label>
<label>Location <input id=location required></label>
<label>Resume <input id=resume type=file></label>
<label>Are you authorized? <select id=auth required>
<option value=''>Select</option><option value=yes>Yes</option>
<option value=no>No</option></select></label>
<label>Sponsorship? <select id=sponsor required>
<option value=''>Select</option><option value=yes>Yes</option>
<option value=no>No</option></select></label>
<label>Why us <textarea id=why required></textarea></label>
<button id=submit onclick="if([...document.querySelectorAll(
'input,select,textarea')].some(i=>i.required&&!i.value))return;
document.body.innerHTML='CONFIRM'">Submit Application</button>
</body></html>""".replace("CONFIRM", CONFIRM)

ASHBY = """<html><body><h1>Application</h1>
<label>Name <input id=name required></label>
<label>Email <input id=email required></label>
<label>LinkedIn <input id=linkedin required></label>
<label>Location <input id=location required></label>
<div>Work authorization
<label><input type=radio name=wa id=wa_yes value=yes> Yes</label>
<label><input type=radio name=wa id=wa_no value=no> No</label></div>
<label>Start date <input id=start required></label>
<button id=submit onclick="if(!document.getElementById('name').value
||!document.getElementById('email').value)return;
document.body.innerHTML='CONFIRM'">Submit</button>
</body></html>""".replace("CONFIRM", CONFIRM)

LEVER = """<html><body><h1>Apply for this job</h1>
<label>Full name <input id=name required></label>
<label>Email <input id=email required></label>
<label>Phone <input id=phone required></label>
<label>Current location <input id=location required></label>
<label>Current company <input id=company required></label>
<label>Additional information <textarea id=comments required></textarea></label>
<label>Work auth <select id=auth required><option value=''>Select</option>
<option value=yes>Yes</option><option value=no>No</option></select></label>
<button id=submit onclick="if([...document.querySelectorAll(
'input,select,textarea')].some(i=>i.required&&!i.value))return;
document.body.innerHTML='CONFIRM'">Submit application</button>
</body></html>""".replace("CONFIRM", CONFIRM)

WORKDAY = """<html><body><h1>My Information</h1><div id=step></div>
<button id=next>Next</button>
<button id=submit style='display:none'>Submit</button>
<script>
let step=0; const pages=[
 `<label>First <input id=first required></label>
  <label>Last <input id=last required></label>
  <label>Email <input id=email required></label>
  <label>Phone <input id=phone required></label>`,
 `<label>Employer <input id=employer required></label>
  <label>Title <input id=title required></label>
  <label>School <input id=school required></label>
  <label>Degree <select id=degree required><option value=''>Select</option>
  <option value=ms>MS</option><option value=bs>BS</option></select></label>`,
 `<label>Authorized <select id=auth required><option value=''>Select</option>
  <option value=yes>Yes</option><option value=no>No</option></select></label>
  <label>Sponsorship <select id=sponsor required><option value=''>Select</option>
  <option value=yes>Yes</option><option value=no>No</option></select></label>`];
function render(){document.getElementById('step').innerHTML=pages[step];
 document.getElementById('next').style.display=step<pages.length-1?'':'none';
 document.getElementById('submit').style.display=step<pages.length-1?'none':'';}
render();
document.getElementById('next').onclick=()=>{
 if([...document.querySelectorAll('input,select')].some(i=>i.required&&!i.value))return;
 step++;render();};
document.getElementById('submit').onclick=()=>{
 if([...document.querySelectorAll('input,select')].some(i=>i.required&&!i.value))return;
 document.body.innerHTML='CONFIRM';};
</script></body></html>""".replace("CONFIRM", CONFIRM)

CUSTOM = """<html><body><h1>Careers</h1>
<label>Your name <input id=name required></label>
<label>Email <input id=email required></label>
<input id=roleinput aria-label="Role">
<ul role=listbox><li role=option>Robotics Engineer</li>
<li role=option>ML Engineer</li></ul>
<label>Portfolio <input id=portfolio required></label>
<label><input type=checkbox id=consent> I agree</label>
<button id=submit onclick="if(!document.getElementById('name').value
||!document.getElementById('email').value
||!document.getElementById('consent').checked)return;
document.body.innerHTML='CONFIRM'">Apply</button>
<script>document.querySelectorAll('[role=option]').forEach(o=>
o.onclick=()=>{document.getElementById('roleinput').value=o.textContent});
</script></body></html>""".replace("CONFIRM", CONFIRM)

ATS_FIXTURES = {"greenhouse": GREENHOUSE, "ashby": ASHBY, "lever": LEVER,
                "workday": WORKDAY, "custom": CUSTOM}


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.mark.parametrize("ats", list(ATS_FIXTURES))
@pytest.mark.parametrize("imperfect", [False, True])
def test_batch_loop_completes_ats_shape(browser, ats, imperfect):
    page = browser.new_context().new_page()
    page.set_content(ATS_FIXTURES[ats])
    r = run_loop(page, TASK, make_planner(imperfect, seed=2), mode="batch")
    page.context.close()
    assert r.completed, f"{ats} imperfect={imperfect}: {r.parked_reason}"

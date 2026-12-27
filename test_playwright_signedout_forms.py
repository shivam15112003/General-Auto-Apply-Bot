"""Playwright signed-out browser: navigation, form filling, multi-image.

Fixture pages only (no sign-in, no live sites, no submissions). Proves the
standalone Playwright Chromium context the bot can use signed-out for
navigation/filling, multiple screenshots in one session, and multiple
file uploads. Live-site reachability from this server is limited by the
egress proxy (Chromium tunnel fails); on the user's laptop there is no
such proxy. Signed-out Gemini multi-image attachment is NOT proven here
and is not wired.
"""

import pytest

pytest.importorskip("playwright")

PAGE1 = """data:text/html,<html><body><h1>Apply step 1</h1>
<label>Full name <input id=name></label>
<label>Country <select id=country><option value="">Pick</option>
<option value=us>United States</option><option value=in>India</option></select></label>
<label>City <input id=city list=cities></label>
<datalist id=cities><option value=Tempe><option value=Phoenix></datalist>
<input id=roleinput aria-label="Role input">
<ul role=listbox><li role=option>Robotics Engineer</li>
<li role=option>ML Engineer</li></ul>
<label><input type=checkbox id=relocate> Willing to relocate</label>
<label><input type=radio name=auth id=authyes value=yes> Authorized</label>
<label>Resume <input type=file id=resume></label>
<label>Documents <input type=file id=docs multiple></label>
<button id=next onclick="document.body.innerHTML=
'<h1>Apply step 2</h1><label>Why us <textarea id=why></textarea></label>'">
Next</button>
<script>document.querySelectorAll('[role=option]').forEach(o=>
o.onclick=()=>{document.getElementById('roleinput').value=o.textContent});
</script></body></html>"""


@pytest.fixture(scope="module")
def page():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        pg = browser.new_context().new_page()  # fresh, signed-out
        yield pg
        browser.close()


def test_signedout_navigation_and_filling(page, tmp_path):
    resume = tmp_path / "resume.txt"
    resume.write_text("fixture")
    cover = tmp_path / "cover.txt"
    cover.write_text("fixture")
    page.goto(PAGE1)
    page.fill("#name", "Test Person")
    page.select_option("#country", value="us")
    page.fill("#city", "Tempe")  # datalist combobox
    page.click("text=Robotics Engineer")  # custom combobox option
    page.set_checked("#relocate", True)
    page.set_checked("#authyes", True)
    page.set_input_files("#resume", str(resume))
    page.set_input_files("#docs", [str(resume), str(cover)])  # multi-upload
    assert page.input_value("#name") == "Test Person"
    assert page.input_value("#country") == "us"
    assert page.input_value("#city") == "Tempe"
    assert page.input_value("#roleinput") == "Robotics Engineer"
    assert page.is_checked("#relocate") and page.is_checked("#authyes")
    assert page.evaluate(
        "[...document.getElementById('docs').files].map(f=>f.name)"
    ) == ["resume.txt", "cover.txt"]
    page.click("#next")  # multi-page navigation
    page.wait_for_selector("#why")
    page.fill("#why", "Fixture answer")
    assert page.input_value("#why") == "Fixture answer"


def test_multiple_screenshots_one_session(page, tmp_path):
    page.goto(PAGE1)
    shots = [tmp_path / f"shot{i}.png" for i in range(3)]
    for i, shot in enumerate(shots):
        page.fill("#name", f"Person {i}")
        page.screenshot(path=str(shot))
    assert all(s.stat().st_size > 0 for s in shots)
    assert len({s.read_bytes() for s in shots}) == 3  # distinct captures

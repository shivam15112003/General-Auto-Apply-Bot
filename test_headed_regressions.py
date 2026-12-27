#!/usr/bin/env python3
"""Headed-Windows regression fixtures (2026-12-09 test evidence).

Local fixture pages only: React-Select combobox duplicates, Ashby-style
hidden upload, Lever card label + location autocomplete, Workday listing
classification, bounded captcha parking. No submission, no API calls.
Run: .venv/bin/python test_headed_regressions.py
"""
import os
import urllib.parse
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
from deterministic_gate import (fill_combobox, fill_location_autocomplete,
                                missing_required, page_kind, read_back_fields,
                                standing_answer, try_captcha_bounded,
                                upload_file_verified)

CASES = []


def case(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))
    print(("PASS" if ok else "FAIL"), name, detail)


def load(driver, html):
    driver.get("data:text/html;charset=utf-8," + urllib.parse.quote(html))


COMBO_HTML = """
<title>form</title>
<div aria-hidden="true" style="display:none">
  <label for="country-hidden">Country*</label>
  <input id="country-hidden" required>
</div>
<label for="country">Country*</label>
<div class="select__control"><div class="select__value-container">
  <span class="select__single-value" id="country-sv"></span>
  <input id="country" role="combobox" aria-expanded="false" required
         style="width:220px;height:28px">
</div></div><div id="country-menu"></div>
<label for="auth">Are you legally authorized to work in the United States?*</label>
<div class="select__control"><div class="select__value-container">
  <span class="select__single-value" id="auth-sv"></span>
  <input id="auth" role="combobox" required style="width:220px;height:28px">
</div></div><div id="auth-menu"></div>
<label for="hear">How did you hear about us?*</label>
<div class="select__control"><div class="select__value-container">
  <span class="select__single-value" id="hear-sv"></span>
  <input id="hear" role="combobox" required style="width:220px;height:28px">
</div></div><div id="hear-menu"></div>
<script>
const DATA={country:['Canada','United States of America','United Kingdom'],
  auth:['Yes','No'], hear:['LinkedIn','Company Website','Referral','Other']};
for(const id of Object.keys(DATA)){
  const input=document.getElementById(id), menu=document.getElementById(id+'-menu');
  input.addEventListener('input',()=>{
    const q=input.value.toLowerCase();
    menu.innerHTML=DATA[id].filter(o=>o.toLowerCase().includes(q))
      .map(o=>'<div role="option" style="width:220px;height:24px">'+o+'</div>').join('');
    menu.querySelectorAll('[role=option]').forEach(o=>o.onclick=()=>{
      document.getElementById(id+'-sv').innerText=o.innerText;
      input.value=''; menu.innerHTML='';});
  });
  input.addEventListener('click',()=>input.dispatchEvent(new Event('input')));
}
</script>"""

UPLOAD_HTML = """
<title>apply</title>
<label>Resume*</label>
<button type="button">Attach</button>
<input type="file" id="resume-input" name="resume" required
       style="display:none">
<div id="uploaded"></div>
<script>
document.getElementById('resume-input').addEventListener('change',e=>{
  if(e.target.files.length){
    document.getElementById('uploaded').innerHTML=
      e.target.files[0].name+' <button type="button">Remove</button>';}});
</script>"""

LEVER_HTML = """
<title>lever</title>
<label for="loc">Current location ✱</label>
<input id="loc" name="location" required style="width:260px;height:28px">
<div id="loc-menu"></div>
<div class="application-question">
  <div class="application-label">Will you now or in the future require
    sponsorship for employment visa status? ✱</div>
  <input name="cards[aaa391c9-6765-4d7a-8be4-b814948c8ccb][field0]"
         required style="width:260px;height:28px">
</div>
<script>
const loc=document.getElementById('loc'), menu=document.getElementById('loc-menu');
loc.addEventListener('input',()=>{
  menu.innerHTML=['Tempe, Arizona, United States','Temple, Texas, United States']
    .filter(o=>o.toLowerCase().startsWith(loc.value.toLowerCase()))
    .map(o=>'<div class="pac-item" style="width:260px;height:24px">'+o+'</div>').join('');
  menu.querySelectorAll('.pac-item').forEach(o=>o.onclick=()=>{
    loc.value=o.innerText; menu.innerHTML='';});
});
</script>"""

LISTING_HTML = """
<title>Careers</title><h1>Search jobs</h1>
<label for="s">Search</label><input id="s" required style="width:260px;height:28px">
<a href="/careers/jobs/R7965/">Intern - Bot Controls</a>
<a href="/careers/jobs/R8000/">Robotics Intern</a>"""


def main():
    # Standing answers from the Windows missing list.
    case("standing: CPT spring Yes", standing_answer(
        "Will you require CPT (Curricular Practical Training) work "
        "authorization under an F-1 visa to work in this role?",
        "Spring 2027 intern") == "Yes")
    case("standing: CPT summer post-grad No", standing_answer(
        "Will you require CPT work authorization?",
        "Summer 2027 intern") == "No")
    case("standing: marketing No", standing_answer(
        "You can choose to receive recruitment marketing communications "
        "from us. Select yes or no") == "No")
    case("standing: previous intern No", standing_answer(
        "Have you previously worked as an intern or co-op at SharkNinja?")
        == "No")

    driver = g.create_driver(headless=True, require_persistent_profile=True)
    try:
        # --- React-Select comboboxes + hidden duplicate twin ---
        load(driver, COMBO_HTML)
        miss = [m["label"] for m in missing_required(driver)]
        case("combo: missing reported once per question",
             miss.count("Country*") == 1 and len(miss) == 3, str(miss))
        ok, detail, found = fill_combobox(driver, "Country*", "United States")
        case("combo: country option clicked+verified", ok and
             "United States" in found, f"{detail} found={found!r}")
        ok, detail, found = fill_combobox(
            driver, "Are you legally authorized to work in the United States?*",
            "Yes")
        case("combo: auth Yes verified via single-value",
             ok and found == "Yes", f"{detail} found={found!r}")
        ok, detail, found = fill_combobox(
            driver, "How did you hear about us?*", "Company careers page")
        case("combo: how-hear variant matched", ok and
             found == "Company Website", f"{detail} found={found!r}")
        miss = [m["label"] for m in missing_required(driver)]
        case("combo: nothing missing after fill", miss == [], str(miss))
        rb = {f["label"]: f["value"] for f in read_back_fields(driver)
              if f["visible"]}
        case("readback: single-value captured, input cleared",
             rb.get("Country*") == "United States of America", str(rb))

        # --- Ashby-style hidden resume upload ---
        load(driver, UPLOAD_HTML)
        miss = [m["label"] for m in missing_required(driver)]
        case("upload: hidden required Resume counted missing",
             miss == ["Resume*"], str(miss))
        resume = Path(__file__).parent / "Shivam_technical_AI.pdf"
        ok, evidence = upload_file_verified(driver, resume, label_hint="resume")
        case("upload: attached with evidence", ok, evidence)
        miss = [m["label"] for m in missing_required(driver)]
        case("upload: Resume no longer missing", miss == [], str(miss))

        # --- Lever card label + location autocomplete ---
        load(driver, LEVER_HTML)
        rb = read_back_fields(driver)
        card = [f for f in rb if f["name"].startswith("cards[")]
        case("lever: card question label extracted",
             bool(card) and "sponsorship" in card[0]["label"].lower(),
             str(card)[:200])
        ok, detail, found = fill_location_autocomplete(
            driver, "Current location ✱", "Tempe, Arizona, United States")
        case("lever: location suggestion selected+verified",
             ok and found == "Tempe, Arizona, United States",
             f"{detail} found={found!r}")

        # --- Workday listing classification ---
        load(driver, LISTING_HTML)
        kind = page_kind(driver)
        case("workday: listing page classified listing",
             kind == "listing", kind)

        # --- Captcha bounded parking with reason ---
        load(driver, "<title>c</title><div class='g-recaptcha' "
                     "style='width:300px;height:80px'></div>"
                     "<textarea name='g-recaptcha-response' "
                     "style='display:none'></textarea>")
        out = try_captcha_bounded(driver)
        case("captcha: parked only after bounded attempts",
             "parked after 2 bounded attempts" in out, out)
    finally:
        driver.quit()

    failed = [c for c in CASES if not c[1]]
    print(f"\n{len(CASES)-len(failed)}/{len(CASES)} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()

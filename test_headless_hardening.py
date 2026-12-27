#!/usr/bin/env python3
"""Headless hardening fixtures — portable, dry-run only, zero API calls.

Local fixture pages shaped like Greenhouse / Ashby / Lever / Workday /
custom forms. Covers: headless flags + CDP normalisation, cookie banner,
listing->Apply->form navigation, embedded ATS iframe, multi-page Next
(never Submit), combobox chosen-value readback, hidden upload evidence,
validation veto, confirmation verification (positive/negative/before-
after), captcha inventory + bounded attempts + token verification, and
the stall-proof parallel queue. No submission is ever performed.

Run: .venv/bin/python test_headless_hardening.py   (Windows: .venv\\Scripts\\python)
"""
import os
import tempfile
import time
import urllib.parse
from pathlib import Path

os.environ.setdefault("AUTO_APPLY_BROWSER_ONLY", "1")
os.environ.setdefault("AUTO_APPLY_CAPTCHA_TYPED", "0")  # fixtures only
os.environ.setdefault(
    "AUTO_APPLY_PROFILE_DIR",
    str(Path(__file__).parent / ".browser-runtime/profile-tests"))

import general_auto_apply as g
g.APPLY_REPORT_PATH = Path(tempfile.gettempdir()) / "test_apply_report.md"
from deterministic_gate import (confirmation_evidence, fill_combobox,
                                missing_required, read_back_fields,
                                upload_file_verified)
from headless_hardening import (TargetOutcome, apply_headless_flags,
                                attempt_captcha, captcha_inventory,
                                dismiss_cookie_banner, find_next_button,
                                navigate_to_application,
                                normalise_headless_cdp, run_queue,
                                validation_errors, verify_submission,
                                wait_dom_stable)

CASES = []
TMP = Path(tempfile.mkdtemp(prefix="bot-fixtures-"))


def case(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))
    print(("PASS" if ok else "FAIL"), name, detail)


def page(name, html):
    p = TMP / name
    p.write_text(html, encoding="utf-8")
    return p.as_uri()


FORM_FIELDS = """
<label for=fn>First name*</label><input id=fn required>
<label for=em>Email*</label><input id=em type=email required>
<label for=ph>Phone</label><input id=ph>
<label for=li>LinkedIn</label><input id=li>
"""

GREENHOUSE_FORM = f"""<title>Apply</title><h1>Apply for this job</h1>
{FORM_FIELDS}
<label for=country>Country*</label>
<div class="select__control"><div class="select__value-container">
<span class="select__single-value" id="country-sv"></span>
<input id=country role=combobox required style="width:220px;height:28px">
</div></div><div id=menu></div>
<button type=submit>Submit application</button>
<script>
const inp=document.getElementById('country');
inp.addEventListener('input',()=>{{
  const m=document.getElementById('menu'); m.innerHTML='';
  ['Canada','United States of America'].filter(o=>
    o.toLowerCase().includes(inp.value.toLowerCase())).forEach(o=>{{
    const d=document.createElement('div'); d.setAttribute('role','option');
    d.textContent=o; d.style.cssText='width:220px;height:26px';
    d.onclick=()=>{{document.getElementById('country-sv').textContent=o;
      inp.value=''; m.innerHTML='';}};
    m.appendChild(d);}});}});
</script>"""

LISTING = """<title>Jobs</title><h1>Robotics Engineer</h1>
<p>Great role.</p><input placeholder="Search jobs">
<a href="form.html" style="display:inline-block;width:140px;height:36px">Apply now</a>
<a href="#" style="display:inline-block;width:140px;height:36px">Save job</a>
<div id=cookie style="position:fixed;bottom:0;background:#eee;width:100%">
We use cookies <button onclick="document.getElementById('cookie').remove()"
style="width:120px;height:32px">Reject all</button></div>"""

ASHBY_FORM = f"""<title>Apply</title>{FORM_FIELDS}
<label>Resume*</label>
<input type=file id=autofill accept=".pdf" style="display:none">
<input type=file id=resume required accept=".pdf" style="display:none">
<button type=button style="width:140px;height:34px">Attach resume</button>
<button type=submit>Submit application</button>"""

LEVER_FORM = f"""<title>Apply</title>{FORM_FIELDS}
<div class="application-question"><div class="application-label">
Are you legally authorized to work in the United States?*</div>
<label><input type=radio name=auth value=Yes>Yes</label>
<label><input type=radio name=auth value=No>No</label></div>
<button type=submit>Submit application</button>"""

WORKDAY_PAGE1 = f"""<title>Apply</title>{FORM_FIELDS}
<button type=button style="width:140px;height:36px"
 onclick="location.href='wd2.html'">Next</button>
<button type=submit style="display:none">Submit</button>"""
WORKDAY_PAGE2 = f"""<title>Apply</title>{FORM_FIELDS}
<label for=addr>Address*</label><input id=addr required>
<button type=submit>Submit</button>"""

EMBED = """<title>Careers</title><h1>Join us</h1>
<iframe src="form.html" style="width:900px;height:700px"></iframe>"""


def main():
    # --- launch flags are portable + idempotent ---
    class FakeOpts:
        def __init__(self):
            self.arguments = []
        def add_argument(self, a):
            self.arguments.append(a)
    opts = FakeOpts()
    apply_headless_flags(opts)
    apply_headless_flags(opts)
    case("flags: desktop viewport + no throttling, idempotent",
         "--window-size=1440,1100" in opts.arguments
         and "--disable-background-timer-throttling" in opts.arguments
         and len(opts.arguments) == len(set(opts.arguments)),
         str(opts.arguments))

    page("form.html", GREENHOUSE_FORM)
    listing = page("listing.html", LISTING)
    ashby = page("ashby.html", ASHBY_FORM)
    lever = page("lever.html", LEVER_FORM)
    wd1 = page("wd1.html", WORKDAY_PAGE1)
    page("wd2.html", WORKDAY_PAGE2)
    embed = page("embed.html", EMBED)

    driver = g.create_driver(headless=True, require_persistent_profile=True)
    try:
        applied = normalise_headless_cdp(driver)
        driver.get(listing)
        ua = driver.execute_script("return navigator.userAgent")
        case("cdp: UA has no HeadlessChrome token",
             "HeadlessChrome" not in ua, ua[:80])
        case("cdp: viewport pinned 1440",
             driver.execute_script("return innerWidth") >= 1400,
             str(driver.execute_script("return innerWidth")))
        case("dom: stability wait returns", wait_dom_stable(driver, 5))

        # --- navigation: listing + cookie banner -> Apply -> form ---
        res = navigate_to_application(driver, listing, deadline_s=30)
        case("nav: listing -> Apply -> Greenhouse form",
             res.kind == "form", f"{res.kind} {res.detail} {res.url}")
        case("nav: cookie banner dismissed en route",
             "Reject all" not in (driver.execute_script(
                 "return document.body.innerText") or ""))

        # --- combobox chosen-value readback (typed text cleared) ---
        ok, detail, found = fill_combobox(driver, "Country", "United States")
        case("fill: combobox verified via single-value node",
             ok and found == "United States of America",
             f"{detail} found={found!r}")
        rb = {f["label"].rstrip("*"): f["value"]
              for f in read_back_fields(driver)}
        case("readback: country chosen value present",
             rb.get("Country") == "United States of America", str(rb))

        # --- embedded ATS iframe ---
        res = navigate_to_application(driver, embed, deadline_s=30)
        case("nav: embedded ATS iframe form reached",
             res.kind == "form" and res.in_iframe,
             f"{res.kind} iframe={res.in_iframe} {res.detail}")
        driver.switch_to.default_content()

        # --- Ashby hidden upload evidence ---
        driver.get(ashby)
        resume = Path(__file__).parent / "Shivam_technical_robotics.pdf"
        ok, evidence = upload_file_verified(driver, resume, "resume")
        case("upload: hidden Ashby resume input verified with evidence",
             ok, evidence)
        miss = [m["label"] for m in missing_required(driver)]
        case("missing: uploaded resume not reported missing",
             not any("resume" in m.lower() for m in miss), str(miss))

        # --- Lever card radio ---
        driver.get(lever)
        driver.execute_script(
            "document.querySelector('input[name=auth][value=Yes]').click()")
        miss = [m["label"] for m in missing_required(driver)]
        case("lever: answered card radio not missing",
             not any("authorized" in m.lower() for m in miss), str(miss))

        # --- Workday multi-page: Next found, Submit not chosen ---
        driver.get(wd1)
        nxt = find_next_button(driver)
        case("workday: Next button found (not Submit)",
             nxt is not None and "next" in (nxt.text or "").lower(),
             nxt.text if nxt else "none")

        # --- validation errors veto confirmation boilerplate ---
        driver.get("data:text/html;charset=utf-8," + urllib.parse.quote(
            "<title>x</title><p>Thank you for applying</p>"
            "<div role=alert style='width:300px;height:30px'>"
            "Email is required</div>"
            "<input aria-invalid=true aria-label=Email>"))
        case("verify: validation errors extracted",
             bool(validation_errors(driver)), str(validation_errors(driver)))
        case("verify: errors veto confirmation text",
             confirmation_evidence(driver) == "")
        res = verify_submission(driver, wait_s=0)
        case("verify: status rejected on validation errors",
             res.status == "rejected", res.status)

        # --- confirmation: fresh phrase / before-after / reference id ---
        driver.get("data:text/html;charset=utf-8," + urllib.parse.quote(
            "<title>Done</title><h1>Application received</h1>"
            "<p>Application ID: ABC-12345</p>"))
        res = verify_submission(driver, before_url="file:///form.html",
                                before_text="Apply for this job", wait_s=2)
        case("verify: fresh confirmation + reference confirmed",
             res.status == "confirmed", f"{res.status} {res.evidence}")
        res = verify_submission(
            driver, before_text="application received thank you for applying",
            wait_s=0)
        case("verify: pre-existing boilerplate alone not fresh evidence",
             res.status != "confirmed" or "reference" in res.evidence,
             f"{res.status} {res.evidence}")
        driver.get("data:text/html;charset=utf-8," + urllib.parse.quote(
            "<title>Apply</title><button>Submit application</button>"))
        res = verify_submission(driver, wait_s=1)
        case("verify: form page stays unconfirmed",
             res.status == "unconfirmed", res.status)

        # --- captcha inventory: all kinds + token verification ---
        driver.get("data:text/html;charset=utf-8," + urllib.parse.quote(
            "<title>c</title><div class='g-recaptcha' "
            "style='width:300px;height:80px'></div>"
            "<div class='cf-turnstile' style='width:300px;height:65px'></div>"
            "<label>Enter captcha <input name=captcha_code "
            "style='width:160px;height:28px'></label>"
            "<textarea name='g-recaptcha-response' "
            "style='display:none'></textarea>"))
        inv = captcha_inventory(driver)
        case("captcha: inventory detects recaptcha+turnstile+text",
             {"recaptcha", "turnstile", "text"} <= set(inv["kinds"]),
             str(inv))
        out = attempt_captcha(driver, max_attempts=2)
        case("captcha: bounded attempts then park with reason",
             "parked after 2 bounded attempts" in out, out)
        driver.execute_script(
            "document.querySelector('[name=g-recaptcha-response]').value="
            "'x'.repeat(120)")
        out = attempt_captcha(driver, max_attempts=2)
        case("captcha: issued token recognised, no extra attempts",
             "token already issued" in out, out)
    finally:
        driver.quit()

    # --- stall-proof parallel queue ---
    def worker(t):
        if t == "stall":
            time.sleep(3)
            return TargetOutcome(t, "successful")
        if t == "boom":
            raise RuntimeError("wedged")
        return TargetOutcome(t, "successful" if t != "skip" else "skipped")
    t0 = time.time()
    counts = run_queue(["a", "b", "skip", "boom", "stall"], worker,
                       max_workers=3, per_target_deadline_s=1)
    elapsed = time.time() - t0
    case("queue: stall parks, others complete, counts correct",
         counts.successful == 2 and counts.failed == 1
         and counts.parked == 1 and counts.skipped == 2,
         counts.line())
    case("queue: parallel, deadline bounds total wait", elapsed < 2.5,
         f"{elapsed:.1f}s")

    failed = [c for c in CASES if not c[1]]
    print(f"\n{len(CASES) - len(failed)}/{len(CASES)} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()

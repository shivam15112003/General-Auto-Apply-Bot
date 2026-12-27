#!/usr/bin/env python3
"""Captcha test cases + edge cases — fixtures/local pages only.

Covers detection (reCAPTCHA v2 checkbox + invisible, hCaptcha, Turnstile,
GeeTest, Arkose/FunCaptcha, text/math, slider, image-grid shape, multiple
captchas, iframe-embedded, delayed/interaction-triggered), token fields
(present/absent/empty/pre-filled/short/duplicate/id-only/expired, GeeTest
challenge-vs-validate), bounded attempt logic (typed delegation per kind,
checkbox fallback, solver exceptions, attempt clamping, park-with-reason,
queue continues), false positives (text mention, hidden widget), and the
submit gate (short token never proceeds, invisible-only does not park).

NO live captcha solving, NO submissions, NO API calls. The typed solver is
replaced with a recording fake; token issuance is simulated by fixtures.

Run: .venv/bin/python test_captcha_edge_cases.py
     (Windows: .venv\\Scripts\\python test_captcha_edge_cases.py)
"""
import functools
import http.server
import os
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from pathlib import Path

os.environ.setdefault("AUTO_APPLY_BROWSER_ONLY", "1")
os.environ.setdefault("AUTO_APPLY_CAPTCHA_TYPED", "0")  # fake injected per case
os.environ.setdefault(
    "AUTO_APPLY_PROFILE_DIR",
    str(Path(__file__).parent / ".browser-runtime/profile-tests"))

import general_auto_apply as g
g.APPLY_REPORT_PATH = Path(tempfile.gettempdir()) / "test_apply_report.md"
import headless_hardening as hh
from headless_hardening import (TargetOutcome, attempt_captcha,
                                captcha_inventory, captcha_token_issued,
                                run_queue, validation_errors)
from deterministic_gate import captcha_present, captcha_token_len
import agent_loop as al

CASES = []
TMP = Path(tempfile.mkdtemp(prefix="captcha-fixtures-"))
LONG = "x" * 120


def case(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))
    print(("PASS" if ok else "FAIL"), name, detail)


def data_page(driver, html):
    driver.get("data:text/html;charset=utf-8," + urllib.parse.quote(html))


class FakeClock:
    """attempt_captcha polls with time.time/sleep; fake it so parked
    attempts don't each burn the real 6s token wait in fixtures."""
    def __init__(self):
        self.now = 1000.0
    def time(self):
        return self.now
    def sleep(self, s):
        self.now += max(s, 0.01)


class fast_attempts:
    def __enter__(self):
        self.real = hh.time
        hh.time = FakeClock()
        return self
    def __exit__(self, *a):
        hh.time = self.real


def attempt(driver, **kw):
    with fast_attempts():
        return attempt_captcha(driver, **kw)


class FakeSolver:
    """Recording stand-in for captcha_solver.solve_captcha_by_type."""
    def __init__(self, behaviour="solve"):
        self.calls = []
        self.behaviour = behaviour  # solve | fail | raise
    def solve_captcha_by_type(self, driver, ctype, max_rounds=1):
        self.calls.append(ctype)
        if self.behaviour == "raise":
            raise RuntimeError("solver exploded")
        if self.behaviour == "fail":
            return False
        driver.execute_script("""
          for (const n of ['g-recaptcha-response','h-captcha-response',
                           'cf-turnstile-response','geetest_validate',
                           'fc-token','captcha-token']) {
            const e = document.querySelector('[name="'+n+'"]');
            if (e) e.value = 'x'.repeat(120);
          }
          const t = document.querySelector('[name=captcha_code]');
          if (t) t.value = 'AB12CD';
        """)
        return True


def with_fake_solver(behaviour="solve"):
    fake = FakeSolver(behaviour)
    mod = types.ModuleType("captcha_solver")
    mod.solve_captcha_by_type = fake.solve_captcha_by_type
    sys.modules["captcha_solver"] = mod
    os.environ["AUTO_APPLY_CAPTCHA_TYPED"] = "1"
    return fake


def no_typed():
    os.environ["AUTO_APPLY_CAPTCHA_TYPED"] = "0"
    sys.modules.pop("captcha_solver", None)


W = "style='width:300px;height:80px'"


def main():
    # ---------- local http fixtures (same-origin iframes) ----------
    (TMP / "recaptcha_frame.html").write_text(
        "<label><input type=checkbox id=cb onclick=\""
        "top.document.querySelector('[name=g-recaptcha-response]')"
        ".value='x'.repeat(120)\"> I'm not a robot</label>")
    (TMP / "hcaptcha_frame.html").write_text(
        "<label><input type=checkbox id=cb onclick=\""
        "top.document.querySelector('[name=h-captcha-response]')"
        ".value='x'.repeat(120)\"> I am human</label>")
    (TMP / "embedded_form.html").write_text(
        f"<form><div class='g-recaptcha' {W}></div>"
        "<textarea name='g-recaptcha-response' style='display:none'>"
        "</textarea></form>")
    (TMP / "host.html").write_text(
        "<h1>Careers</h1><iframe src='embedded_form.html' "
        "style='width:900px;height:600px'></iframe>")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler,
                                directory=str(TMP))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    driver = g.create_driver(headless=True, require_persistent_profile=True)
    driver.implicitly_wait(0)  # fixtures: absent elements must not stall
    try:
        # ================= detection: one kind at a time =================
        fixtures = {
            "recaptcha": f"<div class='g-recaptcha' {W}></div>"
                         "<textarea name='g-recaptcha-response' "
                         "style='display:none'></textarea>",
            "hcaptcha": f"<div class='h-captcha' {W}></div>"
                        "<textarea name='h-captcha-response' "
                        "style='display:none'></textarea>",
            "turnstile": f"<div class='cf-turnstile' {W}></div>"
                         "<input type=hidden name='cf-turnstile-response'>",
            "geetest": "<div class='geetest_holder' "
                       "style='width:300px;height:50px'></div>"
                       "<input type=hidden name='geetest_challenge'>"
                       "<input type=hidden name='geetest_validate'>",
            "arkose": "<div id='arkose' style='width:300px;height:80px'>"
                      "</div><input type=hidden name='fc-token'>",
            "text": "<img alt='captcha image' style='width:120px;height:40px'>"
                    "<label>Enter captcha <input name=captcha_code "
                    "style='width:160px;height:28px'></label>",
            "slider": "<div class='captcha-slider' "
                      "style='width:300px;height:40px'>"
                      "<div class='slider-handle' "
                      "style='width:40px;height:40px'></div></div>",
        }
        for kind, html in fixtures.items():
            data_page(driver, f"<title>t</title>{html}")
            inv = captcha_inventory(driver)
            case(f"detect: {kind}", kind in inv["kinds"], str(inv))

        data_page(driver, "<iframe src='arkoselabs_frame.html' "
                          f"{W}></iframe>")
        case("detect: arkose iframe", "arkose" in
             captcha_inventory(driver)["kinds"])
        data_page(driver, "<iframe src='funcaptcha_frame.html' "
                          f"{W}></iframe>")
        case("detect: funcaptcha iframe -> arkose", "arkose" in
             captcha_inventory(driver)["kinds"],
             str(captcha_inventory(driver)))
        data_page(driver, "<div class='g-recaptcha' data-size='invisible'>"
                          "</div><textarea name='g-recaptcha-response' "
                          "style='display:none'></textarea>")
        inv = captcha_inventory(driver)
        case("detect: invisible recaptcha flagged invisible-only",
             "recaptcha" in inv["kinds"] and inv.get("invisible_only"),
             str(inv))
        case("gate: invisible-only does not block submit gate",
             captcha_present(driver) == "", repr(captcha_present(driver)))
        out = attempt(driver, max_attempts=2)
        case("attempt: invisible-only explains, does not park",
             "invisible" in out and "parked" not in out, out)

        data_page(driver, "<label>What is 3 + 4? "
                          "<input name=answer style='width:120px;height:28px'>"
                          "</label>")
        case("detect: math captcha", "text" in
             captcha_inventory(driver)["kinds"],
             str(captcha_inventory(driver)))
        data_page(driver, "<div class='recaptcha-image-grid' "
                          "style='width:300px;height:300px'>"
                          "<img alt='captcha tile'></div>"
                          "<div class='g-recaptcha' " + W + "></div>")
        case("detect: image-grid challenge page",
             "recaptcha" in captcha_inventory(driver)["kinds"])

        # multiple captchas on one page
        data_page(driver, fixtures["recaptcha"] + fixtures["hcaptcha"]
                  + fixtures["turnstile"])
        inv = captcha_inventory(driver)
        case("detect: multiple kinds together",
             {"recaptcha", "hcaptcha", "turnstile"} <= set(inv["kinds"]),
             str(inv))

        # captcha inside same-origin iframe (embedded form)
        driver.get(f"{base}/host.html")
        inv = captcha_inventory(driver)
        case("detect: captcha inside embedded iframe",
             "recaptcha" in inv["kinds"], str(inv))

        # delayed appearance
        data_page(driver, "<title>t</title><div id=slot></div><script>"
                          "setTimeout(()=>{document.getElementById('slot')"
                          ".innerHTML=\"<div class='g-recaptcha' "
                          "style='width:300px;height:80px'></div>\"},700)"
                          "</script>")
        before = captcha_inventory(driver)["kinds"]
        time.sleep(1.0)
        after = captcha_inventory(driver)["kinds"]
        case("detect: delayed captcha appears",
             "recaptcha" not in before and "recaptcha" in after,
             f"before={before} after={after}")

        # appears after interaction
        data_page(driver, "<button id=b style='width:140px;height:36px' "
                          "onclick=\"document.getElementById('slot')"
                          ".innerHTML='<div class=\\'h-captcha\\' "
                          "style=\\'width:300px;height:80px\\'></div>'\">"
                          "Continue</button><div id=slot></div>")
        before = captcha_inventory(driver)["kinds"]
        driver.execute_script("document.getElementById('b').click()")
        after = captcha_inventory(driver)["kinds"]
        case("detect: captcha after interaction",
             "hcaptcha" not in before and "hcaptcha" in after,
             f"before={before} after={after}")

        # ================= false positives =================
        data_page(driver, "<p>We use a captcha to protect this form. "
                          "Please complete the captcha below.</p>"
                          "<input name=email style='width:200px;height:28px'>")
        case("false-positive: 'captcha' text only -> none",
             captcha_inventory(driver)["kinds"] == [],
             str(captcha_inventory(driver)))
        data_page(driver, "<div class='g-recaptcha' style='display:none'>"
                          "</div><div class='h-captcha' "
                          "style='visibility:hidden;width:300px;height:80px'>"
                          "</div>")
        case("false-positive: hidden widgets -> none",
             captcha_inventory(driver)["kinds"] == [],
             str(captcha_inventory(driver)))
        data_page(driver, "<input name=email style='width:200px;height:28px'>"
                          "<button type=submit>Submit</button>")
        case("attempt: no captcha -> none present",
             attempt(driver) == "none present")
        data_page(driver, "<textarea name='g-recaptcha-response' "
                          "style='display:none'></textarea>")
        case("detect: empty token field alone -> no kind",
             captcha_inventory(driver)["kinds"] == []
             and not captcha_token_issued(driver),
             str(captcha_inventory(driver)))

        # ================= token fields =================
        data_page(driver, fixtures["recaptcha"])
        inv = captcha_inventory(driver)
        case("token: present but empty = not issued",
             inv["tokens"].get("g-recaptcha-response") == 0
             and not captcha_token_issued(driver), str(inv))
        driver.execute_script(
            "document.querySelector('[name=g-recaptcha-response]')"
            ".value='short'")
        case("token: short placeholder = not issued",
             not captcha_token_issued(driver))
        driver.execute_script(
            "document.querySelector('[name=g-recaptcha-response]')"
            f".value='{LONG}'")
        case("token: pre-filled long token recognised",
             captcha_token_issued(driver)
             and "token already issued" in attempt(driver))
        # duplicate token fields: second widget filled, first empty
        data_page(driver, f"<div class='g-recaptcha' {W}></div>"
                          "<textarea name='g-recaptcha-response' "
                          "style='display:none'></textarea>"
                          "<textarea name='g-recaptcha-response' "
                          f"style='display:none'>{LONG}</textarea>")
        case("token: duplicate fields, max length wins",
             captcha_token_issued(driver), str(captcha_inventory(driver)))
        # id-only token field
        data_page(driver, f"<div class='g-recaptcha' {W}></div>"
                          "<textarea id='g-recaptcha-response' "
                          f"style='display:none'>{LONG}</textarea>")
        case("token: id-only field recognised", captcha_token_issued(driver),
             str(captcha_inventory(driver)))
        # GeeTest: challenge is pre-solve, validate is the proof
        data_page(driver, fixtures["geetest"])
        driver.execute_script(
            "document.querySelector('[name=geetest_challenge]')"
            f".value='{LONG}'")
        case("token: geetest_challenge alone is NOT solved",
             not captcha_token_issued(driver), str(captcha_inventory(driver)))
        driver.execute_script(
            "document.querySelector('[name=geetest_validate]')"
            f".value='{LONG}'")
        case("token: geetest_validate is solved", captcha_token_issued(driver))
        # token expiry: issued then cleared -> no longer solved
        data_page(driver, fixtures["recaptcha"])
        driver.execute_script(
            "document.querySelector('[name=g-recaptcha-response]')"
            f".value='{LONG}'")
        issued = captcha_token_issued(driver)
        driver.execute_script(
            "document.querySelector('[name=g-recaptcha-response]').value=''")
        case("token: expiry (cleared) -> not solved, attempt parks",
             issued and not captcha_token_issued(driver)
             and "parked" in attempt(driver, max_attempts=1))
        # validation error coexisting with captcha
        data_page(driver, fixtures["hcaptcha"]
                  + "<div role=alert style='width:300px;height:30px'>"
                    "Email is required</div>")
        case("coexist: validation error + captcha both seen",
             "hcaptcha" in captcha_inventory(driver)["kinds"]
             and bool(validation_errors(driver)))

        # ---- live-demo regressions (2026-12-10 real pages) ----
        data_page(driver, "<iframe src='hcaptcha.html#frame=checkbox"
                          "&recaptchacompat=true' " + W + "></iframe>"
                          "<div class='h-captcha' " + W + "></div>"
                          "<input type=submit id='hcaptcha-demo-submit'>")
        inv = captcha_inventory(driver)
        case("live: recaptchacompat param is not a recaptcha kind",
             inv["kinds"] == ["hcaptcha"], str(inv))
        data_page(driver, "<div class='g-recaptcha' " + W + "></div>"
                          "<input type=submit id='recaptcha-demo-submit'>"
                          "<img alt='reCAPTCHA logo' "
                          "style='width:40px;height:40px'>")
        inv = captcha_inventory(driver)
        case("live: submit id + logo img are not a text captcha",
             inv["kinds"] == ["recaptcha"], str(inv))
        data_page(driver, "<div class='cf-turnstile' "
                          "style='width:300px;height:0'></div>"
                          "<input type=hidden name='cf-turnstile-response'>")
        case("live: turnstile 0-height box + token field detected",
             "turnstile" in captcha_inventory(driver)["kinds"],
             str(captcha_inventory(driver)))
        # Lever-style enclave: checkbox iframe nested inside outer iframe
        (TMP / "enclave.html").write_text(
            "<iframe src='recaptcha_frame.html' "
            "style='width:320px;height:90px'></iframe>")
        (TMP / "enclave_host.html").write_text(
            "<iframe src='hcaptcha_enclave.html' "
            "style='width:900px;height:600px'></iframe>"
            "<textarea name='g-recaptcha-response' "
            "style='display:none'></textarea>")
        (TMP / "hcaptcha_enclave.html").write_text(
            "<iframe src='recaptcha_frame.html' "
            "style='width:320px;height:90px'></iframe>")
        driver.get(f"{base}/enclave_host.html")
        out = attempt(driver, max_attempts=2)
        case("live: nested enclave checkbox found and clicked",
             "solved" in out, out)

        data_page(driver, "<iframe src='recaptcha/enterprise/anchor"
                          "?size=invisible' style='width:256px;height:60px'>"
                          "</iframe><textarea name='g-recaptcha-response' "
                          "style='display:none'></textarea>")
        inv = captcha_inventory(driver)
        case("live: enterprise size=invisible anchor is invisible-only",
             inv.get("invisible_only") and captcha_present(driver) == "",
             str(inv))
        data_page(driver, "<div class='h-captcha' "
                          "style='width:300px;height:0'></div>"
                          "<iframe src='hcaptcha-enclave.html#frame=enclave' "
                          "style='width:900px;height:600px'></iframe>"
                          "<textarea name='h-captcha-response' "
                          "style='display:none'></textarea>")
        inv = captcha_inventory(driver)
        case("live: hcaptcha enclave invisible-only, gate proceeds",
             inv.get("invisible_only") and captcha_present(driver) == ""
             and "invisible" in attempt(driver, max_attempts=2), str(inv))

        # ================= attempt logic =================
        no_typed()
        # bounded attempts, park with reason, submit never clicked
        data_page(driver, fixtures["recaptcha"]
                  + "<button type=submit id=s onclick='window.__sub=1'>"
                    "Submit application</button>")
        t0 = time.time()
        out = attempt(driver, max_attempts=2)
        case("attempt: bounded then park with reason",
             "parked after 2 bounded attempts" in out, out)
        case("attempt: submit never clicked during captcha attempts",
             not driver.execute_script("return window.__sub||0"))
        case("attempt: parked attempt is time-bounded",
             time.time() - t0 < 20, f"{time.time()-t0:.1f}s")
        out = attempt(driver, max_attempts=0)
        case("attempt: max_attempts=0 clamped to a real attempt",
             "parked after 0" not in out and "parked" in out, out)

        # typed delegation per kind (fake solver solves via token)
        kind_map = {"recaptcha": "recaptcha_checkbox", "hcaptcha": "hcaptcha",
                    "turnstile": "turnstile", "geetest": "geetest_slider",
                    "arkose": "arkose", "text": "text",
                    "slider": "geetest_slider"}
        for kind, html in fixtures.items():
            extra = ("<input type=hidden name='geetest_validate'>"
                     if kind == "slider" else "")
            if kind in ("recaptcha", "hcaptcha", "turnstile"):
                extra += (f"<iframe src='{kind}_frame.html' "
                          "style='width:320px;height:90px'></iframe>")
            data_page(driver, html + extra)
            fake = with_fake_solver("solve")
            out = attempt(driver, max_attempts=2)
            case(f"typed: {kind} delegated as {kind_map[kind]} + solved",
                 kind_map[kind] in fake.calls and "solved" in out,
                 f"calls={fake.calls} out={out}")
        no_typed()

        # typed solver failing -> bounded, parks, call count == attempts
        data_page(driver, fixtures["hcaptcha"]
                  + "<iframe src='hcaptcha_frame.html' "
                    "style='width:320px;height:90px'></iframe>")
        fake = with_fake_solver("fail")
        out = attempt(driver, max_attempts=2)
        case("typed: failing solver bounded (2 calls) then park",
             len(fake.calls) == 2 and "parked after 2" in out,
             f"calls={fake.calls} out={out}")
        # huge max_attempts is capped
        fake = with_fake_solver("fail")
        out = attempt(driver, max_attempts=1000)
        case("typed: max_attempts capped (no near-infinite loop)",
             len(fake.calls) <= 5 and "parked" in out,
             f"calls={len(fake.calls)} out={out}")
        # solver raising -> no crash, parks with reason
        fake = with_fake_solver("raise")
        out = attempt(driver, max_attempts=2)
        case("typed: solver exception caught, parks, no crash",
             "parked" in out, out)
        no_typed()

        # multiple captchas: one token is not enough
        data_page(driver, fixtures["recaptcha"] + fixtures["hcaptcha"])
        driver.execute_script(
            "document.querySelector('[name=g-recaptcha-response]')"
            f".value='{LONG}'")
        case("multi: one of two tokens filled = not solved",
             not captcha_token_issued(driver), str(captcha_inventory(driver)))
        out = attempt(driver, max_attempts=1)
        case("multi: attempt does not claim solved with one token",
             "parked" in out, out)
        driver.execute_script(
            "document.querySelector('[name=h-captcha-response]')"
            f".value='{LONG}'")
        case("multi: both tokens filled = solved",
             captcha_token_issued(driver))

        # checkbox fallback: real iframe checkbox sets token on click
        (TMP / "checkbox_host.html").write_text(
            "<iframe src='recaptcha_frame.html' "
            "style='width:320px;height:90px'></iframe>"
            "<textarea name='g-recaptcha-response' "
            "style='display:none'></textarea>"
            "<button type=submit id=s disabled>Submit</button>"
            "<script>setInterval(()=>{if(document.querySelector("
            "'[name=g-recaptcha-response]').value.length>20)"
            "document.getElementById('s').disabled=false},200)</script>")
        driver.get(f"{base}/checkbox_host.html")
        out = attempt(driver, max_attempts=2)
        case("checkbox: fallback click issues token -> solved",
             "solved" in out, out)
        time.sleep(0.5)
        case("checkbox: submit enabled only after token",
             driver.execute_script(
                 "return !document.getElementById('s').disabled"))
        # checkbox fallback across multiple captcha iframes
        (TMP / "checkbox_host2.html").write_text(
            "<iframe src='recaptcha_frame.html' "
            "style='width:320px;height:90px'></iframe>"
            "<iframe src='hcaptcha_frame.html' "
            "style='width:320px;height:90px'></iframe>"
            "<textarea name='g-recaptcha-response' "
            "style='display:none'></textarea>"
            "<textarea name='h-captcha-response' "
            "style='display:none'></textarea>")
        driver.get(f"{base}/checkbox_host2.html")
        out = attempt(driver, max_attempts=2)
        case("checkbox: multiple iframes all clicked -> solved",
             "solved" in out, out)
        # solver raises, checkbox fallback still succeeds
        driver.get(f"{base}/checkbox_host.html")
        fake = with_fake_solver("raise")
        out = attempt(driver, max_attempts=2)
        case("fallback: solver exception -> checkbox still solves",
             "solved" in out, out)
        no_typed()
        # headless/headed flag: typed disabled -> checkbox path only
        driver.get(f"{base}/checkbox_host.html")
        fake = with_fake_solver("solve")
        os.environ["AUTO_APPLY_CAPTCHA_TYPED"] = "0"
        out = attempt(driver, max_attempts=2)
        case("flag: AUTO_APPLY_CAPTCHA_TYPED=0 skips typed, checkbox solves",
             fake.calls == [] and "solved" in out,
             f"calls={fake.calls} out={out}")
        no_typed()
    finally:
        driver.quit()
        srv.shutdown()

    # ================= pure-logic edge cases =================
    class DeadDriver:
        def execute_script(self, *a):
            raise RuntimeError("session deleted")
        def find_elements(self, *a):
            raise RuntimeError("session deleted")
    out = attempt_captcha(DeadDriver(), max_attempts=2)
    case("dead driver: parks with error, never 'none present'",
         "none present" not in out and "park" in out, out)
    inv = captcha_inventory(DeadDriver())
    case("dead driver: inventory reports error",
         bool(inv.get("error")), str(inv))

    base_obs = {"captcha": "recaptcha", "captcha_type": "recaptcha",
                "captcha_token_len": 0, "visible_fields": 5,
                "required_missing": [], "has_submit": True}
    case("gate: short token does not proceed",
         al.captcha_gate({**base_obs, "captcha_token_len": 5}, 0)
         ["action"] == "attempt")
    case("gate: long token proceeds",
         al.captcha_gate({**base_obs, "captcha_token_len": 120}, 0)
         ["action"] == "proceed")
    case("gate: exhausted attempts park",
         al.captcha_gate(base_obs, al.CAPTCHA_MAX_ATTEMPTS)
         ["action"] == "park")
    case("decide: short token -> captcha stage, not submit-ready",
         al.page_decision({**base_obs, "captcha_token_len": 5})
         ["action"] == "captcha")
    for ctype in ("recaptcha_checkbox", "recaptcha_image", "recaptcha_audio",
                  "hcaptcha", "turnstile", "geetest_slider", "geetest_click",
                  "shape_match", "arkose", "text", "image_select", "unknown"):
        st = al.captcha_strategy(ctype)
        case(f"strategy: {ctype} bounded + headed note",
             st["max_attempts"] == al.CAPTCHA_MAX_ATTEMPTS
             and bool(st.get("headed")), str(st))

    # queue continues after a parked captcha
    def worker(t):
        if t == "captcha-park":
            return TargetOutcome(t, "parked", "captcha unsolved")
        return TargetOutcome(t, "successful")
    counts = run_queue(["a", "captcha-park", "b"], worker,
                       max_workers=2, per_target_deadline_s=5)
    case("queue: continues after parked captcha",
         counts.successful == 2 and counts.parked == 1, counts.line())

    failed = [c for c in CASES if not c[1]]
    print(f"\n{len(CASES) - len(failed)}/{len(CASES)} passed")
    if failed:
        print("FAILURES:", [c[0] for c in failed])
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()

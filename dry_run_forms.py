#!/usr/bin/env python3
"""Dry-run form tester: deterministic CDP/JS fill, readback, STOP before submit.

No submission, no account creation, no Gemini/API calls. Standing answers +
applicant.json only; judgment/essay fields are left for Gemini-browser
(Auto, manual paste by parent) or Shivam, and reported as unfilled.
"""
import json
import os
import re
import time
from pathlib import Path

os.environ.setdefault("AUTO_APPLY_BROWSER_ONLY", "1")
os.environ.setdefault("AUTO_APPLY_HEADLESS", "1")
try:
    from headless_hardening import local_proxy_if_listening
    _proxy = local_proxy_if_listening()
    if _proxy:
        os.environ.setdefault("AUTO_APPLY_PROXY_SERVER", _proxy)
except Exception:
    pass
os.environ.setdefault("AUTO_APPLY_PROFILE_DIR",
                      str(Path(__file__).parent / ".browser-runtime/profile-dryrun"))

import general_auto_apply as g
from deterministic_gate import (captcha_present, confirmation_evidence,
                                dedupe_status, fill_combobox,
                                fill_location_autocomplete, missing_required,
                                page_kind, read_back_fields, standing_answer,
                                try_captcha_bounded, upload_file_verified)
from agent_loop import (live_posting_gate, observe_page, page_decision,
                        repair_plan, verify_fill)

BASE = Path(__file__).resolve().parent
APPLICANT = json.loads((BASE / "applicant.json").read_text())
P = APPLICANT["profile"]
OUT = BASE / ".browser-runtime/dry_run_results.json"
SHOTS = BASE / ".browser-runtime/dry_run_shots"
SHOTS.mkdir(parents=True, exist_ok=True)

TARGETS = [
    dict(company="SharkNinja", role="Spring 2027: HR Operations & AI Intern",
         ats="Greenhouse", resume="Shivam_technical_AI.pdf",
         url="https://job-boards.greenhouse.io/sharkninjaoperatingllc/jobs/4731594006",
         eligibility="Jan-Jun 2027, enrolled bachelor's/master's or graduated past year; AI role. Verify CPT/full-time 40h + June end vs May 2027 graduation before manual submit."),
    dict(company="Constellation Space", role="Machine Learning Intern (Winter/Spring)",
         ats="Ashby", resume="Shivam_technical_AI.pdf",
         url="https://jobs.ashbyhq.com/constellationspace/b763d4ba-7b77-479b-89a0-f632d9d02f4a/application",
         eligibility="Spring 2027 term open (also winter Nov 2026); ML role. Verify work-auth/CPT wording on live JD before manual submit."),
    dict(company="GrayMatter Robotics",
         role="Robotics Engineering Intern: Systems & Applications - Winter '27",
         ats="Ashby", resume="Shivam_technical_robotics.pdf",
         url="https://jobs.ashbyhq.com/graymatter-robotics/347cbb66-c542-4c41-bdfc-3f9fa242b20b",
         eligibility="Jan-Jun 2027, start by Jan 4, min 16 weeks, bachelor's+ robotics/CS. June end vs May graduation: confirm term end/CPT before manual submit."),
    dict(company="Exowatt", role="Software & AI Spring Intern (Austin, TX)",
         ats="Lever", resume="Shivam_technical_AI.pdf",
         url="https://jobs.lever.co/exowatt/86589116-72a5-44f1-893a-1c688d15f2cf",
         eligibility="Jan 12-Apr 16 2027, graduating Spring 2027 explicitly. Strong fit."),
    dict(company="Anyware Robotics", role="Robotics Infrastructure Software Intern",
         ats="Gusto", resume="Shivam_technical_robotics.pdf",
         url="https://jobs.gusto.com/postings/anyware-robotics-robotics-infrastructure-software-intern-dc52724f-b401-447c-90ba-07c04b433bde",
         eligibility="Spring 2027, 3+ months, BS/MS/PhD CS/robotics/EE. Strong fit."),
    dict(company="Symbotic", role="Intern - Bot Controls (R7965)",
         ats="Workday", resume="Shivam_technical_robotics.pdf",
         url="https://www.symbotic.com/careers/jobs/R7965/",
         eligibility="FORM-MECHANICS ONLY: Summer May-Aug 2027, pursuing Bachelor's/Master's — post-graduation/returning-student eligibility UNVERIFIED, do not manual-submit without confirming. Prior R8113 Robot Perception co-op posting now redirects to search (removed)."),
    dict(company="Human Computer Lab", role="Intern - Software/ML Engineer",
         ats="Ashby", resume="Shivam_technical_robotics.pdf",
         url="https://jobs.ashbyhq.com/human-computer-lab/7d13ae27-1f02-4d9b-8d39-e3d9d67df705",
         eligibility="POSTING GONE: live page says 'Job not found' — not submittable."),
]

FIELD_MAP = [
    (r"first name", P["first_name"]), (r"last name|family name", P["last_name"]),
    (r"full (legal )?name|legal name|candidate name|^name$|your name", P["name"]),
    (r"e-?mail", P["email"]), (r"phone|mobile", P["phone"]),
    (r"linkedin", P["linkedin_url"]), (r"github", P["github_url"]),
    (r"portfolio|website|personal site", P["portfolio_url"]),
    (r"current location|location \(city\)|^location$|city", P["current_location"]),
    (r"address", P["address_line_1"]), (r"zip|postal", P["zip_code"]),
    (r"state|province", P["state"]), (r"country", P["country"]),
    (r"university|school|college", P["current_university"]),
    (r"degree level", "Master's"), (r"degree|major|field of study", P["current_degree"]),
    (r"graduation year", "2027"), (r"graduat", "May 2027"),
    (r"current (company|employer)|employer", P["current_employer"]),
    (r"how did you hear", "Company careers page"),
    (r"start date|available to start|earliest start", "January 2027"),
    (r"pronounce your name", "shee-VAHM SHAR-mah"),
    (r"if you selected other", "N/A"),
]
SKIP = re.compile(r"date of birth|dob|gender|race|ethnic|veteran|disab|"
                  r"social security|ssn|password|salary|compensation|gpa", re.I)

FILL_JS = r"""
const [labelWanted, value, idWanted] = arguments;
const norm=s=>(s||'').replace(/\s+/g,' ').trim().toLowerCase();
const labelFor=el=>{
  let t='';
  if(el.id){const l=document.querySelector('label[for="'+CSS.escape(el.id)+'"]'); if(l)t=l.innerText;}
  if(!t){const l=el.closest('label'); if(l)t=l.innerText;}
  if(!t)t=el.getAttribute('aria-label')||el.getAttribute('aria-labelledby')&&
     (document.getElementById(el.getAttribute('aria-labelledby'))||{}).innerText||'';
  if(!t){let p=el.parentElement; for(let i=0;i<4&&p;i++,p=p.parentElement){
    const h=p.querySelector&&p.querySelector('label,legend,[class*=label i],[class*=question i]');
    if(h&&h.innerText){t=h.innerText;break;}}}
  t=norm(t||el.name||el.placeholder||'');
  const typ=(el.getAttribute('type')||'').toLowerCase();
  if((typ==='radio'||typ==='checkbox')&&t.length<40){
    const q=el.closest('.application-question,fieldset,.section');
    if(q){const h=q.querySelector('.application-label,[class*=label i],[class*=question i],legend');
      let qt=h?norm(h.innerText):'';
      if(!qt||qt.length<15){const m=norm(q.innerText).match(/[^.!?]*\?/);
        if(m)qt=m[0].trim();}
      if(qt&&qt!==t)t=qt+' :: '+t;}}
  return t;
};
const els=[...document.querySelectorAll('input,textarea,select,[role=combobox],[contenteditable=true]')].filter(e=>(e.getAttribute('type')||'')!=='file');
const vis=e=>{const r=e.getBoundingClientRect();
  return r.width>0&&r.height>0&&e.getAttribute('aria-hidden')!=='true';};
const byId=idWanted&&document.getElementById(idWanted);
const el=(byId&&vis(byId)?byId:null) ||
         els.find(e=>vis(e)&&labelFor(e)===norm(labelWanted)) ||
         els.find(e=>vis(e)&&labelFor(e).includes(norm(labelWanted).slice(0,40))) ||
         els.find(e=>labelFor(e)===norm(labelWanted));
if(!el) return 'not-found';
el.scrollIntoView({block:'center'});
const type=(el.getAttribute('type')||el.tagName).toLowerCase();
if(type==='radio'||type==='checkbox'){
  // click the option whose own label matches the answer
  const group=els.filter(e=>(e.getAttribute('type')||'')===type &&
    (e.name===el.name || labelFor(e).includes(norm(labelWanted).slice(0,30))));
  const opt=group.find(e=>norm(labelFor(e))===norm(value)) ||
            group.find(e=>norm(labelFor(e)).endsWith(':: '+norm(value))) ||
            group.find(e=>norm(labelFor(e)).startsWith(norm(value))) ||
            group.find(e=>norm(e.value)===norm(value));
  if(!opt) return 'option-not-found:'+group.map(e=>labelFor(e)).join('|').slice(0,200);
  opt.click(); return 'clicked:'+labelFor(opt);
}
if(el.tagName==='SELECT'){
  const opt=[...el.options].find(o=>norm(o.text)===norm(value)) ||
            [...el.options].find(o=>norm(o.text).includes(norm(value))) ||
            [...el.options].find(o=>norm(value).includes(norm(o.text))&&o.text.trim());
  if(!opt) return 'option-not-found:'+[...el.options].map(o=>o.text).join('|').slice(0,200);
  el.value=opt.value;
  el.dispatchEvent(new Event('input',{bubbles:true}));
  el.dispatchEvent(new Event('change',{bubbles:true}));
  return 'selected:'+opt.text;
}
el.focus();
const proto=el.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
const setter=Object.getOwnPropertyDescriptor(proto,'value');
if(setter&&setter.set&&el.value!==undefined) setter.set.call(el,value);
else if(el.isContentEditable) el.innerText=value;
else el.value=value;
for(const ev of ['input','change','blur'])
  el.dispatchEvent(new Event(ev,{bubbles:true}));
return 'filled';
"""


def value_for(field, context=""):
    label = field.get("label") or field.get("name") or ""
    if SKIP.search(label):
        return None, "skipped-sensitive/voluntary"
    ans = standing_answer(label, context)
    if ans:
        return ans, "standing-answer"
    for pattern, value in FIELD_MAP:
        if re.search(pattern, label, re.I):
            return value, "applicant.json"
    return None, "judgment-needed (Gemini Auto/manual)"


def try_captcha(driver):
    """Bounded attempts + token check, then park with reason."""
    return try_captcha_bounded(driver)

def dry_run(driver, target):
    result = {**target, "dedupe": dedupe_status(target["company"],
                                                target["role"], target["url"])}
    # Portable headless navigation: listing -> Apply -> form, embedded
    # ATS iframes, cookie banners, /apply variants, bounded deadline.
    from headless_hardening import navigate_to_application
    nav = navigate_to_application(driver, target["url"], deadline_s=90)
    result["nav_kind"] = nav.kind
    result["nav_detail"] = nav.detail
    result["landed_url"] = driver.current_url
    result["page_title"] = driver.title
    try:
        _body = (driver.execute_script(
            "return (document.body&&document.body.innerText||'').slice(0,400)") or "")
    except Exception:
        _body = ""
    if "privacy error" in result["page_title"].lower() or \
            "connection is not private" in _body.lower():
        result["blocked"] = "chrome privacy/certificate error (proxy TLS)"
    elif nav.kind in ("login_wall", "bot_wall", "gone"):
        result["blocked"] = f"{nav.kind}: {nav.detail}"
    fields = read_back_fields(driver)
    result["fields_seen"] = len([f for f in fields if f["visible"]])
    result["page_kind"] = page_kind(driver)
    if result["page_kind"] in ("listing", "login_wall", "bot_wall", "gone") \
            and result["fields_seen"] < 3:
        # Workday-style listing/careers page (Search box, job links) or a
        # login wall is a navigation park, NOT missing-required fields.
        result["blocked"] = result.get("blocked") or (
            f"{result['page_kind']}: application form not reached "
            f"({driver.current_url}); park and continue")
        result["filled"], result["unfilled_required"] = [], []
        result["readback"] = [f for f in fields if f["visible"]]
        result["missing_required_after_fill"] = []
        result["captcha"] = try_captcha(driver)
        result["confirmation_evidence"] = "none (correct: not submitted)"
        result["loop_verify_ok"] = True
        result["verified_local_upload"] = None
        result["stopped_at"] = "before submit (dry run)"
        return result
    filled, unfilled = [], []
    seen_labels, deduped, fi = set(), [], 0
    for field in fields:
        if field["type"] == "file":
            field["_file_index"] = fi; fi += 1
        key = ((field["name"] or (field["label"] or "").split(" :: ")[0])
               if field["type"] == "radio"
               else (field["label"] or field["name"]), field["type"])
        if key in seen_labels and field["type"] != "file":
            continue
        seen_labels.add(key); deduped.append(field)
    fields = deduped
    result["verified_local_upload"] = None
    for field in fields:
        label = field["label"] or field["name"]
        if field["type"] == "file":
            # Ashby/Greenhouse hide the real file input behind Attach;
            # visibility must not gate the upload (Windows: Resume missing).
            if re.search(r"cover", label, re.I):
                unfilled.append({"label": label,
                                 "why": "needs maker2 tailored cover letter"})
                continue
            if not re.search(r"resume|cv|attach", label, re.I) and \
                    not field["required"]:
                continue
            if result["verified_local_upload"]:
                continue
            ok, evidence = upload_file_verified(
                driver, BASE / target["resume"], label_hint="resume",
                file_index=field.get("_file_index"))
            result["verified_local_upload"] = bool(ok)
            if ok:
                filled.append({"label": label or "Resume",
                               "value": target["resume"],
                               "source": "base resume (replace with maker2 tailored)",
                               "outcome": f"upload verified: {evidence}"})
            else:
                unfilled.append({"label": label or "Resume",
                                 "why": f"upload unverified: {evidence}"})
            continue
        if not field["visible"] or field["type"] in ("hidden",):
            continue
        if field["value"]:
            continue
        value, source = value_for(
            {**field, "label": label.split(" :: ")[0]}, context=target.get("role", "") + " "
            + target.get("eligibility", ""))
        if value is None:
            if field["required"]:
                unfilled.append({"label": label, "why": source})
            continue
        _combo_label = re.search(
            r"location|country|college|university|school|degree|authori|sponsor|"
            r"cpt|how did|graduat|previously|on-?site|marketing|state|city|"
            r"selected other|communications",
            label, re.I)
        try:
            if re.search(r"current location|location \(city\)", label, re.I):
                ok, detail, found = fill_location_autocomplete(
                    driver, label, value, field.get("id") or "")
                outcome = "filled" if ok else detail
                if ok and found:
                    value = found
            elif field["type"] in ("combobox", "select") or (
                    _combo_label and field["type"] not in ("radio", "checkbox")):
                # React-Select combobox: real keystrokes, poll menu, click
                # option, verify single-value readback. JS-set + fixed sleep
                # is what failed headed on Windows.
                ok, detail, found = fill_combobox(
                    driver, label, value, field.get("id") or "")
                outcome = "filled" if ok else detail
                if ok and found:
                    value = found
            else:
                outcome = driver.execute_script(FILL_JS, label, value,
                                                field.get("id") or "")
        except Exception as exc:
            outcome = f"error:{type(exc).__name__}"
        if str(outcome).startswith(("filled", "selected", "clicked")):
            filled.append({"label": label, "value": value, "source": source,
                           "outcome": outcome})
        elif field["required"]:
            unfilled.append({"label": label, "why": str(outcome)[:200]})
    # Repair pass (agent loop VERIFY -> repair): bounded re-attempt of
    # missing-required fields with verified combobox/location/upload helpers.
    try:
        _ctx = target.get("role", "") + " " + target.get("eligibility", "")
        _missing = missing_required(driver)
        _labels = []
        for _m in _missing:
            _lab = _m.get("label") or ""
            if _lab and _lab not in _labels:
                _labels.append(_lab)
            if _m.get("type") == "file" and not result.get("verified_local_upload"):
                _ok, _ev = upload_file_verified(driver, BASE / target["resume"],
                                                label_hint="resume")
                result["verified_local_upload"] = bool(_ok)
                if _ok:
                    filled.append({"label": _lab or "Resume",
                                   "value": target["resume"],
                                   "source": "repair upload",
                                   "outcome": f"upload verified: {_ev}"})
        for _lab in _labels[:14]:
            if re.search(r"resume|cv|attach|cover", _lab, re.I):
                continue
            _val, _src = value_for({"label": _lab, "type": "combobox",
                                    "required": True}, context=_ctx)
            if not _val:
                continue
            if re.search(r"current location|location \(city\)", _lab, re.I):
                _ok, _detail, _found = fill_location_autocomplete(
                    driver, _lab, _val)
            else:
                _ok, _detail, _found = fill_combobox(driver, _lab, _val)
            if _ok:
                filled.append({"label": _lab, "value": _found or _val,
                               "source": "repair: " + _src,
                               "outcome": _detail})
        if _labels:
            result["repair_attempted"] = _labels
    except Exception as _exc:
        result["repair_error"] = type(_exc).__name__
    result["captcha"] = try_captcha(driver)
    result["filled"] = filled
    result["unfilled_required"] = unfilled
    result["readback"] = [f for f in read_back_fields(driver)
                          if f["visible"] or f["type"] == "file"
                          or str(f.get("value") or "").strip()]
    result["missing_required_after_fill"] = [
        m.get("label") for m in missing_required(driver)]
    result["confirmation_evidence"] = confirmation_evidence(driver) or \
        "none (correct: not submitted)"
    # Agent loop OBSERVE -> DECIDE -> VERIFY evidence (navigation/fill/verify)
    _obs = observe_page(driver)
    result["loop_observation"] = {k: _obs.get(k) for k in
        ("url", "title", "visible_fields", "required_missing", "captcha_type",
         "captcha_token_len", "login_wall", "bot_wall", "has_submit",
         "has_next")}
    result["loop_decision"] = page_decision(_obs)
    _expected = [{"label": f["label"], "value": f["value"]}
                 for f in filled if f.get("value")
                 and not (str(f["value"]).lower().endswith(".pdf")
                          and result.get("verified_local_upload"))]
    _verify = verify_fill(_expected, result["readback"])
    result["loop_verify_ok"] = _verify["ok"]
    result["loop_mismatches"] = _verify["mismatches"]
    result["loop_repair_plan"] = repair_plan(_verify["mismatches"], 0)
    _jd = _obs.get("text_head") or ""
    result["loop_live_gate"] = live_posting_gate(
        _jd, title=target["role"], company=target["company"],
        url=target["url"]) if len(_jd) >= 200 else {
        "allowed": None, "reasons": ["form page text only; JD gate ran "
                                     "at discovery/research time"]}
    shot = SHOTS / (re.sub(r"\W+", "_", target["company"]) + ".png")
    try:
        driver.save_screenshot(str(shot))
        result["screenshot"] = str(shot)
    except Exception:
        pass
    result["stopped_at"] = "before submit (dry run)"
    return result


def classify(r):
    """Dry-run outcome bucket. A dry run is NEVER applied/successful."""
    if r.get("error"):
        return "failed"
    text = " ".join(str(r.get(k) or "") for k in
                    ("page_title", "landed_url", "captcha", "apply_click"))
    if r.get("blocked") or r.get("fields_seen", 0) == 0:
        return "skipped"  # posting gone / bot-check / login wall / no form
    _obs = r.get("loop_observation") or {}
    _filled = len(r.get("filled") or [])
    if _filled == 0 and not _obs.get("has_submit"):
        return "skipped"  # board/listing page (filters only), not a form
    return "dry_run_completed"


def print_summary(results, elapsed):
    buckets = {"dry_run_completed": 0, "skipped": 0, "failed": 0}
    for r in results:
        buckets[classify(r)] += 1
    print("\n" + "=" * 70)
    print("[dry-run summary] applied: 0 | successful: 0 | "
          f"skipped: {buckets['skipped']} | failed: {buckets['failed']} | "
          f"dry-run completed (stopped before submit): "
          f"{buckets['dry_run_completed']} | tested: {len(results)} | "
          f"elapsed: {elapsed:.1f}s")
    print("[dry-run summary] Gemini browser calls: 0 | API calls: 0 "
          "(deterministic fill only)")
    for r in results:
        print(f"[dry-run] {classify(r)}: {r.get('role')} @ {r.get('company')} "
              f"[{r.get('ats')}] fields={r.get('fields_seen')} "
              f"filled={len(r.get('filled') or [])} "
              f"missing_required={r.get('missing_required_after_fill')} "
              f"captcha={r.get('captcha')} time={r.get('seconds')}s — {r.get('url')}")
    print("=" * 70, flush=True)
    return buckets


def main():
    started = time.time()
    driver = g.create_driver(headless=True, require_persistent_profile=True)
    results = []
    try:
        for target in TARGETS:
            print(f"\n=== {target['company']} [{target['ats']}] ===", flush=True)
            t0 = time.time()
            try:
                r = dry_run(driver, target)
            except Exception as exc:
                r = {**target, "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                     "stopped_at": "error before submit (dry run)"}
            r["seconds"] = round(time.time() - t0, 1)
            r["outcome"] = classify(r)
            results.append(r)
            print(json.dumps({k: r.get(k) for k in
                              ("landed_url", "fields_seen", "captcha",
                               "missing_required_after_fill", "error",
                               "outcome", "seconds")},
                             default=str)[:600], flush=True)
            done = sum(1 for x in results if classify(x) == "dry_run_completed")
            skip = sum(1 for x in results if classify(x) == "skipped")
            fail = sum(1 for x in results if classify(x) == "failed")
            print(f"[counts] applied: 0 | successful: 0 | skipped: {skip} | "
                  f"failed: {fail} | dry-run completed: {done} | "
                  f"tested: {len(results)}/{len(TARGETS)}", flush=True)
            OUT.write_text(json.dumps(results, indent=1, default=str))
    finally:
        driver.quit()
    print_summary(results, time.time() - started)
    print("DRY_RUN_DONE", OUT)


if __name__ == "__main__":
    main()

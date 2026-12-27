"""Deterministic-first gate: reduce Gemini/API calls, verify before submit.

Logic Muse uses when filling applications, codified:
- Standing answers / applicant.json direct-fill first; Gemini browser (Auto)
  only for genuine judgment (discovery, docs, novel screening/essays,
  ambiguous options, stuck recovery). API = Hydrogen fallback only after
  Gemini-browser error/recovery exhausted.
- Identical text-only Gemini prompts are cached in-process (planner prompts
  embed page state, so an identical prompt means identical state).
- Pre-submit: read back every field, required fields must be non-empty,
  no submit click while required fields are missing.
- Post-submit: success only on confirmation evidence (page text/URL),
  never on the click alone.
- Captcha: bounded browser/CDP attempts, then shelve + move on.
- Never invent experience/projects/metrics/eligibility.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

# ---------------------------------------------------------------- prompt cache
_PROMPT_CACHE: dict[str, tuple[float, str]] = {}
_PROMPT_CACHE_TTL = 1800.0
GEMINI_CALL_STATS = {"browser": 0, "cache_hits": 0, "api_fallback": 0}


def prompt_cache_key(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8", "replace")).hexdigest()


def cached_gemini_reply(prompt: str, screenshot_b64: str = "",
                        image_paths=None) -> str | None:
    if screenshot_b64 or image_paths:
        return None  # image state differs; never cache vision prompts
    hit = _PROMPT_CACHE.get(prompt_cache_key(prompt))
    if hit and time.time() - hit[0] < _PROMPT_CACHE_TTL:
        GEMINI_CALL_STATS["cache_hits"] += 1
        return hit[1]
    return None


def store_gemini_reply(prompt: str, reply: str, screenshot_b64: str = "",
                       image_paths=None) -> None:
    if reply and not screenshot_b64 and not image_paths:
        _PROMPT_CACHE[prompt_cache_key(prompt)] = (time.time(), reply)


# ---------------------------------------------------------------- standing answers
# Exact-label deterministic answers (verified profile / standing answers).
# Anything not matched here is a judgment question for Gemini browser/manual.
STANDING_ANSWERS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"authori[sz]ed to work (lawfully )?(in|for) (the )?(us|u\.s\.|united states)|legally authorized to work", re.I), "Yes"),
    (re.compile(r"(require|need).*sponsorship|sponsorship.*(now|future)", re.I), "Yes"),
    (re.compile(r"eligibility.*based on a work visa|based on a work visa", re.I), "No"),
    (re.compile(r"(u\.?s\.? citizen|citizen of the united states)", re.I), "No"),
    (re.compile(r"permanent resident", re.I), "No"),
    (re.compile(r"willing to relocate|open to relocation", re.I), "Yes"),
    (re.compile(r"willing to travel", re.I), "Yes"),
    (re.compile(r"temporary housing", re.I), "Yes"),
    (re.compile(r"transportation during the internship", re.I), "No"),
    (re.compile(r"convicted of a felony|felony conviction", re.I), "No"),
    (re.compile(r"how do you pronounce your name|name pronunciation", re.I),
     "shee-VAHM SHAR-mah"),
    (re.compile(r"export control|u\.?s\.? person", re.I),
     "Not a U.S. person, and not a citizen/PR of Cuba, Iran, North Korea, or Syria."),
    (re.compile(r"text message|sms consent|receive texts", re.I), "No"),
    (re.compile(r"consider.*for other (roles|positions|opportunities)", re.I), "No"),
    (re.compile(r"prior government employment|previously.*government employee", re.I), "No"),
    (re.compile(r"driver'?s licen[cs]e", re.I), "Yes"),
    (re.compile(r"english.*(fluent|proficiency)|language.*english", re.I),
     "Fluent / Professional"),
    (re.compile(r"hindi", re.I), "Native / Bilingual"),
    (re.compile(r"require cpt|curricular practical training|need cpt", re.I), "Yes"),
    (re.compile(r"previously (worked|employed)|ever worked (at|for)|prior employment", re.I), "No"),
    (re.compile(r"able to work on-?site|work on-?site at", re.I), "Yes"),
    (re.compile(r"marketing communications|recruitment marketing", re.I), "No"),
    (re.compile(r"favorite snack|favourite snack", re.I), "Pizza"),
]


def standing_answer(label: str, context: str = "") -> str | None:
    text = (label or "").strip()
    if not text:
        return None
    if re.search(r"require cpt|curricular practical training|need cpt",
                 text, re.I):
        # Term-aware, never claiming approval: pre-graduation (start on or
        # before May 2027 graduation) work requires CPT authorization -> Yes.
        # A role starting after graduation runs on OPT, not CPT -> No.
        blob = f"{text} {context or ''}".lower()
        if re.search(r"post[- ]grad|after graduation|summer 2027|fall 2027|"
                     r"june 2027|july 2027|august 2027|full[- ]time role",
                     blob) and not re.search(
                         r"spring 2027|winter 2027|january 2027|february 2027|"
                         r"march 2027|april 2027", blob):
            return "No"
        return "Yes"
    for pattern, answer in STANDING_ANSWERS:
        if pattern.search(text):
            return answer
    return None


def needs_gemini_judgment(label: str, kind: str = "") -> bool:
    """True only for genuine judgment: essays/novel screening/ambiguity."""
    if standing_answer(label) is not None:
        return False
    low = (label or "").lower()
    if kind in ("textarea",) or len(low) > 90:
        return True
    return any(k in low for k in (
        "why ", "describe", "tell us", "essay", "cover letter",
        "years of experience", "how many years", "project", "challenge"))


# ---------------------------------------------------------------- dedupe
def dedupe_status(company: str, role: str, url: str,
                  kit_state: Path | None = None) -> dict:
    """All-list dedupe against main kit history + manual shelf.

    Rejected entries do not block (reapply allowed); every other status and
    manual-shelf entries block. Matches on URL, URL numbers, company+role.
    """
    # Standalone ZIP: prefer explicit env / sibling kit state when present,
    # else the state snapshot bundled in the ZIP (./state), else bot-local
    # history files. Never silently treat "no history found" as "fresh".
    _here = Path(__file__).resolve().parent
    _candidates = [kit_state] if kit_state else [
        Path(os.environ["AUTO_APPLY_KIT_STATE"])
        if os.environ.get("AUTO_APPLY_KIT_STATE") else None,
        _here.parent / "job-apply-kit/state",
        _here / "state",
        _here,
    ]
    kit_state = next((c for c in _candidates
                      if c and (c / "applied_history.json").exists()), None)
    history_source = str(kit_state) if kit_state else ""
    history_warning = "" if kit_state else (
        "WARNING: no applied_history.json found (kit state, bundled state/, "
        "or bot-local); dedupe cannot prove this posting is fresh")
    url_nums = set(re.findall(r"\d{5,}", url or ""))

    def _norm_role(value):
        # "Robotics & Physical AI Spring Intern (Miami)" in history must
        # match the same posting discovered without the location suffix;
        # a missed match here is a double-apply.
        text = re.sub(r"\([^)]*\)", " ", str(value or "").lower())
        return re.sub(r"[^a-z0-9]+", " ", text).strip()

    comp, rol = (company or "").strip().lower(), _norm_role(role)
    hits = []
    for fname in ("applied_history.json", "manual_shelf.json"):
        if kit_state is None:
            break
        path = kit_state / fname
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        lists = data.values() if isinstance(data, dict) else [data]
        for lst in lists:
            if not isinstance(lst, list):
                continue
            for e in lst:
                if not isinstance(e, dict):
                    continue
                status = str(e.get("status") or "").lower()
                e_url = str(e.get("url") or e.get("link") or "")
                e_comp = str(e.get("company") or "").strip().lower()
                e_role = _norm_role(e.get("role") or e.get("title") or "")
                matched = (
                    (url and e_url and url.rstrip("/") == e_url.rstrip("/"))
                    or (url_nums and url_nums & set(re.findall(r"\d{5,}", e_url)))
                    or (comp and rol and e_comp == comp and e_role == rol))
                if matched:
                    hits.append({"file": fname, "status": status or "shelf",
                                 "company": e.get("company"), "role": e.get("role") or e.get("title"),
                                 "url": e_url})
    blocking = [h for h in hits if h["status"] != "rejected"]
    return {"blocked": bool(blocking), "hits": hits,
            "reapply_after_rejection": bool(hits) and not blocking,
            "history_source": history_source,
            "history_warning": history_warning}


# ---------------------------------------------------------------- form readback
_READBACK_JS = r"""
const out=[];
const clean=t=>(t||'').replace(/\s+/g,' ').trim();
const labelFor=el=>{
  let t='';
  if(el.id){const l=document.querySelector('label[for="'+CSS.escape(el.id)+'"]'); if(l)t=l.innerText;}
  if(!t){const l=el.closest('label'); if(l)t=l.innerText;}
  if(!t)t=el.getAttribute('aria-label')||'';
  if(!t&&el.getAttribute('aria-labelledby')){
    t=el.getAttribute('aria-labelledby').split(/\s+/)
      .map(id=>(document.getElementById(id)||{}).innerText||'').join(' ');}
  // Lever-style cards: name="cards[<uuid>][field0]", question text lives in
  // the enclosing question container, not on the input itself.
  if(!t||/^cards\[/.test(t)){
    const q=el.closest('.application-question,[class*=application-question i],fieldset,li,[class*=card i]');
    if(q){const h=q.querySelector('label,legend,.application-label,[class*=label i],[class*=question i],[class*=title i]');
      if(h&&clean(h.innerText).length>2)t=h.innerText;
      else if(clean(q.innerText))t=clean(q.innerText).slice(0,160);}}
  if(!t){let p=el.parentElement; for(let i=0;i<5&&p;i++,p=p.parentElement){
     const h=p.querySelector&&p.querySelector('label,legend,[class*=label i],[class*=question i],[class*=title i]');
     if(h&&clean(h.innerText).length>2){t=h.innerText;break;}
     const prev=p.previousElementSibling;
     if(prev&&clean(prev.innerText).length>2&&clean(prev.innerText).length<300){t=prev.innerText;break;}}}
  t=clean(t||el.name||el.placeholder||'');
  const typ=(el.getAttribute('type')||'').toLowerCase();
  if((typ==='radio'||typ==='checkbox')&&t.length<40){
    const q=el.closest('.application-question,[class*=application-question i],fieldset,.section');
    if(q){const h=q.querySelector('.application-label,[class*=label i],[class*=question i],legend');
      let qt=h?clean(h.innerText):'';
      if(!qt||qt.length<15){
        const txt=clean(q.innerText);
        const m=txt.match(/[^.!?]*\?\s*✱?/);
        if(m)qt=clean(m[0]);}
      if(qt&&qt.toLowerCase()!==t.toLowerCase())t=qt+' :: '+t;}}
  return t.slice(0,200);
};
const comboValue=(el,label)=>{
  // React-Select / Greenhouse combobox: after a real option click the input
  // value CLEARS and the chosen label lives in a sibling single-value node.
  // Reading only el.value therefore reports a correctly filled combobox as
  // missing (headed Windows evidence), while a failed click that leaves
  // typed text in the input falsely reads as filled.
  // el itself often carries role=combobox, so closest() returns the input;
  // the single-value node is a sibling under select__control/value-container.
  // Scope strictly to THIS field's combobox control: climbing generic
  // ancestors leaked one combobox's chosen value into every other field's
  // readback (headless fixture evidence 2026-12-10).
  const isCombo=el.getAttribute('role')==='combobox'
    ||el.hasAttribute('aria-expanded')
    ||el.closest('[class*=select__control i],[class*=Select-control i]');
  if(!isCombo)return '';
  let box=el.closest('[class*=select__control i],[class*=Select-control i],'
    +'[class*=value-container i]')||el.parentElement;
  for(let i=0;i<2&&box;i++,box=box.parentElement){
    const sv=box.querySelector&&box.querySelector(
      '[class*=single-value i],[class*=singleValue i],[class*=selected-value i],'
      +'[class*=value-container i] [class*=value i]');
    if(sv&&clean(sv.innerText)&&!(/^\+\d+$/.test(clean(sv.innerText))&&!/phone|country/i.test(label||'')))return clean(sv.innerText);
    const mv=box.querySelectorAll?box.querySelectorAll('[class*=multi-value__label i]'):[];
    if(mv.length)return [...mv].map(e=>clean(e.innerText)).join(', ');
  }
  return '';
};
const isVisible=el=>{
  const r=el.getBoundingClientRect();
  if(!(r.width>0&&r.height>0))return false;
  let n=el;
  while(n&&n!==document.body){
    const cs=getComputedStyle(n);
    if(cs.visibility==='hidden'||cs.display==='none'||cs.opacity==='0')return false;
    if(n.getAttribute&&n.getAttribute('aria-hidden')==='true')return false;
    n=n.parentElement;}
  return true;
};
const seen=new Set();
for(const el of document.querySelectorAll('input,textarea,select,[role=combobox],[contenteditable=true]')){
  if(seen.has(el))continue; seen.add(el);
  const type=(el.getAttribute('type')||el.tagName).toLowerCase();
  if(['hidden','submit','button','image','reset'].includes(type))continue;
  const visible=isVisible(el);
  const label=labelFor(el);
  let value='';
  if(type==='checkbox'||type==='radio') value=el.checked?'checked':'';
  else if(el.tagName==='SELECT') value=el.selectedOptions&&el.selectedOptions[0]?el.selectedOptions[0].text:'';
  else value=comboValue(el,label)||((el.value!==undefined&&el.value!==null?el.value:el.innerText)||'');
  if(/^\+\d+$/.test(String(value).trim())&&!/phone|country/i.test(label))value='';
  const required=!!(el.required||el.getAttribute('aria-required')==='true'||
     /\*\s*$/.test(label)||/✱/.test(label)||/\(required\)/i.test(label));
  out.push({label,name:el.name||'',id:el.id||'',type,
            value:String(value).trim().slice(0,300),required,visible,
            role:el.getAttribute('role')||'',
            file:type==='file'?(el.files&&el.files.length?el.files[0].name:''):undefined});
}
return out;
"""


def read_back_fields(driver) -> list[dict]:
    try:
        return driver.execute_script(_READBACK_JS) or []
    except Exception:
        return []


def _norm_label(label: str) -> str:
    return re.sub(r"\s+", " ", str(label or "")).strip().lower().rstrip("*✱ ").strip()


def missing_required(driver) -> list[dict]:
    """Required questions still unanswered, each reported ONCE.

    Greenhouse/Ashby render duplicate instances of one question (visible
    combobox + hidden/aria-hidden twin, desktop+mobile). The Windows headed
    run reported every missing combobox twice. Group by normalized label:
    a question is answered if ANY instance holds a value/file; missing only
    if every instance is empty. File inputs are usually visually hidden
    behind an Attach button, so a required Resume counts even when the
    input itself is not visible.
    """
    fields = read_back_fields(driver)
    missing, seen_labels, radio_groups, radio_labels = [], set(), {}, {}
    for f in fields:
        if not f.get("required"):
            continue
        if f["type"] == "radio":
            if not f.get("visible"):
                continue
            key = f["name"] or (f["label"] or "").split(" :: ")[0]
            radio_groups[key] = radio_groups.get(key, False) or bool(f["value"])
            radio_labels[key] = (f["label"] or key).split(" :: ")[0]
            continue
        if f["type"] != "file" and not f.get("visible"):
            continue
        label_key = _norm_label(f.get("label") or f.get("name"))
        if label_key in seen_labels:
            continue
        answered = any(
            _norm_label(g.get("label") or g.get("name")) == label_key
            and (str(g.get("value") or "").strip() or g.get("file"))
            for g in fields)
        if not answered:
            seen_labels.add(label_key)
            missing.append(f)
    for key, answered in radio_groups.items():
        if not answered and _norm_label(key) not in seen_labels:
            missing.append({"label": radio_labels.get(key, str(key)),
                            "type": "radio", "required": True})
    return missing


# ---------------------------------------------------------------- confirmation
_CONFIRMATION = (
    "application received", "application sent", "application submitted",
    "application complete", "thank you for applying",
    "thank you for your application", "your application has been",
    "we've received your application", "we have received your application",
    "submission successful", "successfully submitted",
    "you have successfully applied", "application was submitted",
)


def confirmation_evidence(driver) -> str:
    """Confirmation text/URL after submit; '' means NOT verified submitted.

    Delegates to headless_hardening.verify_submission (instant check):
    expanded confirmation phrases, strict URL patterns, reference IDs,
    and validation errors vetoing boilerplate confirmation text.
    """
    try:
        from headless_hardening import verify_submission
        res = verify_submission(driver, wait_s=0)
        return res.evidence if res.status == "confirmed" else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- captcha policy
CAPTCHA_MAX_ATTEMPTS = 2  # bounded; then shelve with package and move on


def captcha_present(driver) -> str:
    """Any captcha kind present (reCAPTCHA/hCaptcha/Turnstile/GeeTest/
    Arkose/text/slider), '' if none. Inventory-based, headless-safe."""
    try:
        from headless_hardening import captcha_inventory
        inv = captcha_inventory(driver)
        if inv.get("invisible_only"):
            # Invisible reCAPTCHA tokens issue on Submit; no pre-submit
            # token exists to gate on (verification catches challenges).
            return ""
        return ",".join(inv.get("kinds") or [])
    except Exception:
        return ""


# ---------------------------------------------------------------- combobox fill
_OPTION_VARIANTS = {
    "united states": ("united states", "united states of america", "usa",
                      "u.s.a.", "u.s.", "us"),
    "master's": ("master's", "masters", "master", "m.s.", "ms"),
    "company careers page": ("company careers page", "company website",
                             "careers page", "company site", "job board",
                             "online", "internet", "other"),
    "n/a": ("n/a", "not applicable", "none"),
    "yes": ("yes",), "no": ("no",),
}


def _norm_text(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def option_match_score(option: str, value: str) -> int:
    """Score an option label against the wanted answer; 0 = no match."""
    o, v = _norm_text(option), _norm_text(value)
    if not o or not v:
        return 0
    variants = _OPTION_VARIANTS.get(str(value).strip().lower(), ())
    if o == v or o in [_norm_text(x) for x in variants]:
        return 100
    if o.startswith(v) or v.startswith(o):
        return 80
    if v in o or o in v:
        return 60
    # e.g. "Tempe, Arizona, United States" vs "Tempe, AZ, USA"
    head = v.split()[0] if v.split() else ""
    if head and len(head) > 3 and o.startswith(head):
        return 50
    return 0


def _search_term(value: str) -> str:
    low = str(value).strip().lower()
    if low in ("yes", "no"):
        return str(value)
    if "united states" in low:
        return "United States"
    if low.startswith("master"):
        return "Master"
    if "company careers" in low:
        return "Company"
    return str(value).split(",")[0].strip()


_FIND_FIELD_JS = r"""
const [labelWanted, idWanted] = arguments;
const norm=s=>(s||'').replace(/\s+/g,' ').trim().toLowerCase().replace(/[*✱]\s*$/,'');
const labelFor=el=>{
  let t='';
  if(el.id){const l=document.querySelector('label[for="'+CSS.escape(el.id)+'"]'); if(l)t=l.innerText;}
  if(!t){const l=el.closest('label'); if(l)t=l.innerText;}
  if(!t)t=el.getAttribute('aria-label')||'';
  if(!t){let p=el.parentElement; for(let i=0;i<5&&p;i++,p=p.parentElement){
    const h=p.querySelector&&p.querySelector('label,legend,[class*=label i],[class*=question i]');
    if(h&&h.innerText&&h.innerText.trim().length>2){t=h.innerText;break;}}}
  return norm(t||el.name||el.placeholder||'');
};
const vis=el=>{const r=el.getBoundingClientRect();
  return r.width>0&&r.height>0&&getComputedStyle(el).visibility!=='hidden'
    &&el.getAttribute('aria-hidden')!=='true';};
const els=[...document.querySelectorAll('input,textarea,select,[role=combobox]')]
  .filter(e=>(e.getAttribute('type')||'')!=='file');
let cands=els.filter(e=>labelFor(e)===norm(labelWanted));
if(!cands.length)cands=els.filter(e=>labelFor(e).includes(norm(labelWanted).slice(0,40)));
if(idWanted){const byId=document.getElementById(idWanted);
  if(byId&&vis(byId))return byId;}
cands.sort((a,b)=>((vis(b)?2:0)+(b.getAttribute('role')==='combobox'||b.hasAttribute('aria-expanded')?1:0))
                 -((vis(a)?2:0)+(a.getAttribute('role')==='combobox'||a.hasAttribute('aria-expanded')?1:0)));
return cands.find(vis)||cands[0]||null;
"""

_OPTIONS_JS = r"""
const sels='[role=option],[role=listbox] [role=option],[class*=option i],'
  +'[class*=menu i] li,[class*=suggestion i] li,.pac-item,[role=listbox] li';
const seen=new Set(), out=[];
for(const e of document.querySelectorAll(sels)){
  const t=(e.innerText||'').replace(/\s+/g,' ').trim();
  const r=e.getBoundingClientRect();
  if(!t||t.length>140||!(r.width>0&&r.height>0)||seen.has(e))continue;
  seen.add(e); out.push(e);}
return out;
"""


def _field_value(driver, label):
    for f in read_back_fields(driver):
        if _norm_label(f.get("label") or f.get("name")) == _norm_label(label) \
                and str(f.get("value") or "").strip():
            return str(f["value"]).strip()
    return ""


def fill_combobox(driver, label, value, element_id="", attempts=3):
    """Fill a Greenhouse/React-Select-style combobox and VERIFY selection.

    Strategies, bounded: (1) click, type filter text with real keystrokes,
    poll for the menu, click best-matching option; (2) keyboard
    ArrowDown+Enter; (3) native <select> set. Success requires readback
    evidence (single-value text / selected option), never typed text alone
    when an option menu was involved. Returns (ok, detail, found_value).
    """
    from selenium.webdriver.common.keys import Keys
    detail = "not attempted"
    for attempt in range(1, attempts + 1):
        try:
            el = driver.execute_script(_FIND_FIELD_JS, label, element_id or "")
        except Exception as exc:
            return False, f"find failed: {type(exc).__name__}", ""
        if el is None:
            return False, "field not found", ""
        tag = (el.tag_name or "").lower()
        try:
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'});"
                "window.scrollBy(0,-140)", el)
            if tag == "select":
                opts = driver.execute_script(
                    "return [...arguments[0].options].map(o=>o.text)", el)
                best = max(opts or [], key=lambda o: option_match_score(o, value),
                           default="")
                if not best or option_match_score(best, value) == 0:
                    return False, f"no matching option in {opts!r:.160}", ""
                driver.execute_script(
                    "const el=arguments[0],t=arguments[1];"
                    "const o=[...el.options].find(o=>o.text===t);"
                    "el.value=o.value;"
                    "el.dispatchEvent(new Event('input',{bubbles:true}));"
                    "el.dispatchEvent(new Event('change',{bubbles:true}));",
                    el, best)
                time.sleep(0.4)
                found = _field_value(driver, label)
                return bool(found), f"native select -> {best!r}", found
            try:
                el.click()
            except Exception:
                # Greenhouse sticky header / select overlay intercepts the
                # native click headed; JS-click the control + focus instead.
                driver.execute_script(
                    "const el=arguments[0];"
                    "const ctl=el.closest('[class*=select__control i],"
                    "[class*=control i]')||el;"
                    "ctl.click(); el.focus(); el.click();", el)
            time.sleep(0.4)
            try:
                el.send_keys(Keys.CONTROL, "a")
                el.send_keys(Keys.DELETE)
            except Exception:
                pass
            el.send_keys(_search_term(value))
            # Poll for the async option menu instead of a fixed sleep:
            # headed/Windows rendering is slower than the server dry runs.
            options, deadline = [], time.time() + 3.0
            while time.time() < deadline:
                options = driver.execute_script(_OPTIONS_JS) or []
                scored = [(option_match_score(
                    (o.text or "").strip(), value), o) for o in options]
                scored = [(s, o) for s, o in scored if s > 0]
                if scored:
                    break
                time.sleep(0.3)
            if scored:
                scored.sort(key=lambda x: -x[0])
                best_score, best_el = scored[0]
                best_text = (best_el.text or "").strip()
                try:
                    best_el.click()
                except Exception:
                    driver.execute_script("arguments[0].click()", best_el)
                found = ""
                for _ in range(8):
                    time.sleep(0.35)
                    found = _field_value(driver, label)
                    if found:
                        break
                if found:
                    return True, (f"combobox option clicked (attempt {attempt}, "
                                  f"score {best_score}): {best_text!r}"), found
                detail = f"option {best_text!r} clicked, no readback value"
            elif attempt < attempts:
                # Keyboard fallback: highlight first filtered option, Enter.
                el.send_keys(Keys.ARROW_DOWN)
                time.sleep(0.4)
                el.send_keys(Keys.ENTER)
                time.sleep(0.6)
                found = _field_value(driver, label)
                if found and option_match_score(found, value) > 0:
                    return True, f"keyboard ArrowDown+Enter (attempt {attempt})", found
                detail = "no matching option rendered; keyboard fallback no match"
            else:
                detail = "no matching option rendered"
            try:
                el.send_keys(Keys.ESCAPE)
            except Exception:
                pass
        except Exception as exc:
            detail = f"attempt {attempt} error: {type(exc).__name__}"
            time.sleep(0.5)
    return False, detail, _field_value(driver, label)


def fill_location_autocomplete(driver, label, value, element_id=""):
    """Lever/Greenhouse location autocomplete: type city, pick suggestion.

    Bounded strategies: suggestion click, then ArrowDown+Enter. Verified by
    the input holding a value containing the city after selection (typed
    text alone that the widget rejects/clears does not count).
    """
    from selenium.webdriver.common.keys import Keys
    city = str(value).split(",")[0].strip()
    try:
        el = driver.execute_script(_FIND_FIELD_JS, label, element_id or "")
    except Exception as exc:
        return False, f"find failed: {type(exc).__name__}", ""
    if el is None:
        return False, "location field not found", ""
    detail = "not attempted"
    for attempt in (1, 2):
        try:
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'center'});"
                "window.scrollBy(0,-140)", el)
            el.click()
            el.send_keys(Keys.CONTROL, "a")
            el.send_keys(Keys.DELETE)
            el.send_keys(city)
            options, deadline = [], time.time() + 3.5
            while time.time() < deadline:
                options = driver.execute_script(_OPTIONS_JS) or []
                hits = [o for o in options
                        if re.match(rf"{re.escape(city)}\s*,",
                                    (o.text or "").strip(), re.I)]
                if hits:
                    break
                time.sleep(0.3)
            if hits:
                # Prefer the full "City, State, Country" suggestion.
                hits.sort(key=lambda o: -len(o.text or ""))
                try:
                    hits[0].click()
                except Exception:
                    driver.execute_script("arguments[0].click()", hits[0])
                time.sleep(0.7)
            else:
                el.send_keys(Keys.ARROW_DOWN)
                time.sleep(0.4)
                el.send_keys(Keys.ENTER)
                time.sleep(0.7)
            found = _field_value(driver, label) or \
                (el.get_attribute("value") or "")
            if re.match(rf"{re.escape(city)}\s*,", found.strip(), re.I):
                return True, f"location suggestion selected (attempt {attempt})", found
            detail = (f"autocomplete unresolved after attempt {attempt}: "
                      f"value={found!r}; park for Gemini judgment")
        except Exception as exc:
            detail = f"attempt {attempt} error: {type(exc).__name__}"
    return False, detail, _field_value(driver, label)


def upload_file_verified(driver, path, label_hint="resume", file_index=None):
    """Attach a file and require evidence before reporting it filled.

    Ashby/Greenhouse hide the real <input type=file> behind an Attach
    button, so visibility must not gate the upload. Evidence, any of:
    input.files[0].name, page text showing the basename, or a remove/
    change control appearing next to the upload label.
    Returns (ok, evidence_detail).
    """
    path = Path(path)
    if not path.exists():
        return False, f"file does not exist: {path.name}"
    inputs = driver.find_elements("css selector", "input[type=file]")
    if not inputs:
        return False, "no file input on page"
    def _score(el):
        ident = " ".join(str(el.get_attribute(a) or "") for a in
                         ("id", "name", "aria-label", "accept")).lower()
        score = 0
        if "resume" in ident or "_systemfield_resume" in ident:
            score += 50
        if el.get_attribute("required") or \
                el.get_attribute("aria-required") == "true":
            score += 40
        if label_hint.lower() in ident:
            score += 20
        if "autofill" in ident or "cover" in ident:
            score -= 60  # Ashby autofill input is NOT the Resume field
        return score
    ranked = sorted(inputs, key=_score, reverse=True)
    chosen = ranked[0]
    if file_index is not None and 0 <= file_index < len(inputs) \
            and _score(inputs[file_index]) >= _score(chosen):
        chosen = inputs[file_index]
    try:
        driver.execute_script(
            "const el=arguments[0]; el.style.display='block';"
            "el.style.visibility='visible'; el.style.opacity='1';"
            "el.removeAttribute('hidden');", chosen)
        chosen.send_keys(str(path.resolve()))
    except Exception as exc:
        return False, f"send_keys failed: {type(exc).__name__}"
    deadline = time.time() + 6.0
    while time.time() < deadline:
        try:
            evidence = driver.execute_script(r"""
              const name=arguments[0];
              for(const el of document.querySelectorAll('input[type=file]'))
                if(el.files&&el.files.length&&el.files[0].name===name)
                  return 'input.files: '+name;
              const body=(document.body&&document.body.innerText||'');
              if(body.includes(name))return 'page shows filename: '+name;
              const rm=[...document.querySelectorAll('button,a,[role=button]')]
                .find(e=>/^(remove|change|replace|delete)$/i.test(
                  (e.innerText||'').trim())&&e.getBoundingClientRect().width>0);
              return rm?'remove/change control appeared':'';
            """, path.name) or ""
        except Exception:
            evidence = ""
        if evidence:
            return True, evidence
        time.sleep(0.5)
    return False, "upload sent but no evidence (files/filename/remove control)"


def captcha_token_len(driver) -> int:
    try:
        from headless_hardening import captcha_inventory
        toks = captcha_inventory(driver).get("tokens") or {}
        return max(toks.values(), default=0)
    except Exception:
        return 0


def try_captcha_bounded(driver, max_attempts=CAPTCHA_MAX_ATTEMPTS) -> str:
    """Bounded typed captcha attempts (headed and headless alike).

    Delegates to headless_hardening.attempt_captcha: typed solvers for
    hosted checkbox/image/audio/slider/text captchas, checkbox fallback,
    token verification after every attempt. Parking is reported only
    AFTER the bounded attempts, with the reason. Never loops, never
    submits, never claims universal solving.
    """
    try:
        from headless_hardening import attempt_captcha
        return attempt_captcha(driver, max_attempts=max_attempts)
    except Exception as exc:
        return f"captcha attempt error {type(exc).__name__}; parked"

def page_kind(driver) -> str:
    """Classify a landing page so listing/login walls park correctly."""
    try:
        text = (driver.execute_script(
            "return (document.body&&document.body.innerText||'').slice(0,3000)")
            or "").lower()
        url = (driver.current_url or "").lower()
    except Exception:
        return "unknown"
    if any(k in text for k in ("job not found", "no longer available",
                               "position has been filled")):
        return "gone"
    if any(k in text for k in ("verify you are human",
                               "security verification", "checking your browser")):
        return "bot_wall"
    fields = read_back_fields(driver)
    visible = [f for f in fields if f.get("visible")]
    form_fields = [f for f in visible
                   if _norm_label(f.get("label")) not in ("search", "")]
    if len(form_fields) >= 3:
        return "form"
    if any(k in text for k in ("sign in", "log in", "create account")) and \
            any(k in url for k in ("login", "signin", "sign-in", "auth")):
        return "login_wall"
    # Listing/careers page: a Search box and job links, no application form.
    # This is a navigation state, NOT a missing-required "Search" field.
    if "search" in text or "/careers" in url or "myworkdayjobs" in url:
        return "listing"
    return "unknown"

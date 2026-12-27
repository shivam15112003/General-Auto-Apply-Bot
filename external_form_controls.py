"""Browser-scoped external form input. No desktop input or global option search."""

import hashlib
import json
import re
import shutil
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


def upload_basename(path, kind):
    """Return a bounded PDF basename with a stable per-document suffix."""
    name = Path(path).name
    if Path(name).suffix.lower() != ".pdf" or len(name.encode("utf-8")) <= 20:
        return name
    prefix = {"resume": "Resume", "cover": "Cover", "combined": "Docs", "transcript": "Record"}.get(kind, "Doc")
    digest = hashlib.sha256(name.encode("utf-8"))
    source = Path(path)
    if source.is_file():
        digest.update(source.read_bytes())
    token = digest.hexdigest()[:8]
    return f"{prefix}_{token}.pdf"


def attachment_present(path, kind, attached_files):
    names = (Path(path).name, upload_basename(path, kind))
    return any(candidate and candidate in name for name in attached_files for candidate in names)


def stage_upload_path(driver, path, kind):
    source = Path(path).resolve()
    filename = upload_basename(source, kind)
    if filename == source.name:
        return source
    staging = getattr(driver, "_external_upload_staging", None)
    if staging is None:
        staging = TemporaryDirectory(prefix="job-upload-")
        driver._external_upload_staging = staging
    # Native file inputs can read this path only when the employer later submits.
    folder = Path(staging.name) / hashlib.sha256(str(source).encode("utf-8")).hexdigest()
    folder.mkdir(exist_ok=True)
    target = folder / filename
    if not target.exists():
        shutil.copyfile(source, target)
    return target


def cleanup_upload_staging(driver):
    staging = getattr(driver, "_external_upload_staging", None)
    if staging is not None:
        staging.cleanup()
        driver._external_upload_staging = None


def acknowledge_upload_confirmation(driver, error):
    from selenium.common.exceptions import NoAlertPresentException, UnexpectedAlertPresentException

    if not isinstance(error, UnexpectedAlertPresentException):
        return False
    text = str(error.alert_text or "").strip()
    if not re.fullmatch(r"You have uploaded your (?:resume|cover letter|CV) successfully[.!]?", text, re.I):
        return False
    try:
        alert = driver.switch_to.alert
        if alert.text.strip() != text:
            return False
        alert.accept()
    except NoAlertPresentException:
        # Chrome may dismiss it automatically while reporting the exception.
        pass
    return True


_CLOSED_COMBOBOX_VALUE_JS = r"""
const closedChoiceText = el => {
 if(!el || el.getAttribute('role')!=='combobox' || el.getAttribute('aria-expanded')!=='false'
    || el.matches('input,textarea,select') || el.querySelector('input,textarea,select,[role=listbox],[role=menu]')) return '';
 const text=(el.innerText||'').replace(/\s+/g,' ').trim();
 const placeholder=(el.getAttribute('aria-placeholder')||'').trim();
 return text.toLowerCase()===placeholder.toLowerCase()
   || /^(?:(?:please )?(?:select|choose)(?: an?| one| option| a value)*[. …]*)$/i.test(text) ? '' : text;
};
"""


_URL_FIELD_JS = r"""
function isUrlField(e) {
 return e.matches('input[type=url],input[autocomplete=url]') ||
    (e.tagName==='INPUT' && /^urls?\[/i.test(e.name||''));
}
function urlFieldContext(e) {
 const controls='input:not([type=hidden]),textarea,select';
 let context=(e.getAttribute('aria-describedby')||'').split(/\s+/)
   .map(id=>document.getElementById(id)?.textContent||'').join(' ');
 for(let p=e.parentElement,i=0;p&&i<3&&!p.matches('form,body');p=p.parentElement,i++){
   if(p.querySelectorAll(controls).length!==1)break;
   context+=' '+(p.innerText||'');
 }
 return context.slice(0,550);
}
"""


def canonical_form_url(value):
    """Accept a single absolute web URL, including one followed by model prose."""
    text = str(value or "").strip()
    match = re.fullmatch(r"(https?://\S+)(?:\s+[^\r\n]*)?", text, re.I)
    if not match or len(re.findall(r"https?://", text, re.I)) != 1:
        return None
    candidate = match[1]
    try:
        parsed = urlsplit(candidate)
        host = parsed.hostname or ""
        _ = parsed.port
    except ValueError:
        return None
    if parsed.username or parsed.password or not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", host, re.I
    ):
        return None
    return candidate


FIELD_QUESTION_JS = r"""
function fieldQuestion(el) {
 const clean=s=>String(s||'').replace(/\s+/g,' ').trim();
 const refs=node=>clean((node.getAttribute('aria-labelledby')||'').split(/\s+/)
   .map(id=>document.getElementById(id)?.textContent||'').join(' '));
 const explicit=clean(el.labels?.[0]?.textContent)||refs(el)||clean(el.getAttribute('aria-label'));
 if(explicit&&!/^(?:select|choose|search)(?: one)?[. …]*$/i.test(explicit))return explicit;
 if(el.getAttribute('role')!=='combobox')return explicit;
 const control='input:not([type=hidden]),textarea,select,[role=combobox]';
 for(let p=el.parentElement,i=0;p&&p.tagName!=='BODY'&&i<8;p=p.parentElement,i++){
   if(Array.from(p.querySelectorAll(control)).some(n=>n!==el&&!el.contains(n)&&!n.contains(el)&&
     !n.closest('[role=listbox],[role=menu]')))break;
   const labels=Array.from(p.children).filter(n=>!n.contains(el)&&n.getClientRects().length&&
     !n.matches('[role=listbox],[role=menu],[role=status],[role=alert]')&&!n.querySelector(control+', [role=listbox],[role=menu]'))
     .map(n=>clean(n.innerText)).filter(t=>t&&t.length<=600&&!/^(?:select|choose|search)[. …]*$/i.test(t));
   if(labels.length===1)return labels[0];
   if(labels.length>1)break;
 }
 return explicit;
}
"""

_DOCUMENT_INPUT_JS = r"""
function documentInput(el) {
 const wrapper=el.closest('label,[aria-labelledby]');
 const refs=[el,wrapper].filter(Boolean).flatMap(n=>(n.getAttribute('aria-labelledby')||'').split(/\s+/))
   .map(id=>document.getElementById(id)?.textContent||'');
 const identity=[el.id,el.name,el.getAttribute('aria-label'),el.getAttribute('data-testid'),
   wrapper?.getAttribute('data-testid'),...refs, ...Array.from(el.labels||[]).map(n=>n.textContent)]
   .join(' ').replace(/[_-]+/g,' ');
 if(/\b(?:autofill|auto fill|parse resume)\b/i.test(identity))return {kind:'skip',wrapper};
 const kinds=[['cover',/\bcover\b/i],['combined',/\bcombined\b/i],['transcript',/\btranscript\b/i],
   ['resume',/\b(?:resume|curriculum vitae|cv)\b/i]].filter(([,pattern])=>pattern.test(identity));
 return {kind:kinds.length===1?kinds[0][0]:kinds.length?'skip':'',wrapper};
}
function documentScope(input) {
 let owner=input.parentElement;
 for(let p=owner,n=0;p&&n<5&&!p.matches('body,form');p=p.parentElement,n++){
   if(p.querySelectorAll('input[type=file]').length!==1 ||
      p.querySelector('input:not([type=file],[type=hidden]),textarea,select,[role=combobox]'))break;
   owner=p;
 }
 return owner;
}
"""

_COMBOBOX_VALUE_OWNER_JS = r"""
function comboboxValueOwner(el) {
 const root=el.closest('.select__control,[class*="-control"]');
 if(!root)return null;
 const controls='[role=combobox],input:not([type=hidden]),textarea,select';
 if(Array.from(root.querySelectorAll(controls)).some(e=>
   e!==el&&!el.contains(e)&&!e.contains(el)&&!e.closest('[role=listbox],[role=menu]')))return null;
 return root;
}
"""

_WORKDAY_SELECTED_VALUE_JS = r"""
function activeWorkdayPopup(input) {
 const searches = '[data-automation-id="multiSelectContainer"] input[data-automation-id="searchBox"]';
 if (!input.matches(searches)) return null;
 const menus = Array.from(document.querySelectorAll(
   '[data-automation-id="responsiveMonikerPrompt"] [data-automation-id="activeListContainer"][role="listbox"]'
 )).filter(menu => menu.checkVisibility() && !menu.closest('[aria-hidden="true"],[inert]'));
 if (menus.length !== 1) return null;
 if (document.activeElement === input) return menus[0];
 if (!menus[0].contains(document.activeElement)) return null;
 // Moving into a nested menu can focus the listbox. Workday announces the
 // owning search as Expanded through its aria-describedby status node.
 const expanded = Array.from(document.querySelectorAll(searches)).filter(search =>
   search.checkVisibility() && (search.getAttribute('aria-describedby') || '').split(/\s+/).some(id =>
     /^expanded$/i.test(document.getElementById(id)?.textContent.trim() || '')));
 return expanded.length === 1 && expanded[0] === input ? menus[0] : null;
}
function workdaySelectedValue(input) {
 const root = input.closest('[data-automation-id="multiSelectContainer"]');
 if (!root || !input.matches('input') || !['text','search'].includes(input.type)) return null;
 const searches = Array.from(root.querySelectorAll('input')).filter(node =>
   ['text','search'].includes(node.type) && node.closest('[data-automation-id="multiSelectContainer"]') === root);
 if (searches.length !== 1 || searches[0] !== input) return null;
 return Array.from(root.querySelectorAll('[data-automation-id="selectedItemList"] [data-automation-id="selectedItem"]'))
   .filter(item => item.getClientRects().length && item.closest('[data-automation-id="multiSelectContainer"]') === root)
   .map(item => item.textContent.trim()).filter(Boolean).join('; ');
}
"""


_CONTROL_JS = _CLOSED_COMBOBOX_VALUE_JS + FIELD_QUESTION_JS + _COMBOBOX_VALUE_OWNER_JS + _WORKDAY_SELECTED_VALUE_JS + r"""
const el=arguments[0];
if(!el || !el.isConnected) return null;
const leverLocation=el.matches('input[data-qa="location-input"]') &&
 el.parentElement.querySelector('input[type=hidden][name="selectedLocation"]');
let selected='', selectedValues=[];
if(el.tagName==='SELECT') {selectedValues=Array.from(el.selectedOptions).map(o=>o.textContent.trim());selected=selectedValues.join('; ');}
else {
 const root=comboboxValueOwner(el) || el.closest('[role=combobox]') || el;
 const single=root.querySelector('[class*="single-value"],[class*="singleValue"]');
 selected=single ? [single.textContent,...Array.from(single.querySelectorAll('[alt],[title],[aria-label]')).map(n=>n.getAttribute('alt')||n.getAttribute('title')||n.getAttribute('aria-label'))].join(' ') : el.getAttribute('aria-valuetext') || '';
 selectedValues=single?[selected]:Array.from(root.querySelectorAll('[class*="multi-value__label"],[class*="multiValueLabel"]')).map(n=>n.textContent.trim());
 if(!selected && selectedValues.length) selected=selectedValues.join('; ');
}
if(leverLocation?.value) selected=el.value;
const workdaySelection = workdaySelectedValue(el);
if(workdaySelection !== null) selected=workdaySelection;
const ids=(el.getAttribute('aria-controls')||el.getAttribute('aria-owns')||'').split(/\s+/).filter(Boolean);
const popups=ids.map(id=>document.getElementById(id)).filter(Boolean);
if (workdaySelection !== null && !popups.length) {
 const root=el.closest('[data-automation-id="multiSelectContainer"]');
 popups.push(...Array.from(root.querySelectorAll('[role=listbox],[role=menu]'))
   .filter(menu => menu.closest('[data-automation-id="multiSelectContainer"]') === root));
 const portal = activeWorkdayPopup(el);
 if (portal) popups.push(portal);
}
const locationResults=leverLocation && el.parentElement.querySelector('.dropdown-results');
if(locationResults) popups.push(locationResults);
if(!popups.length) {
 for(let p=el.closest('.select__control')?.parentElement||el.parentElement,n=0;p&&n<3;p=p.parentElement,n++) {
  if(p.querySelectorAll('[role=combobox]').length>1) break;
  const owned=Array.from(p.querySelectorAll('[role=listbox],[role=menu]'));
  if(owned.length){popups.push(...owned);break;}
 }
}
const announcement=(el.getAttribute('aria-describedby')||'').split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' ');
let label=fieldQuestion(el);
if(!label)for(let p=el.parentElement,n=0;p&&n<4&&p.tagName!=='BODY';p=p.parentElement,n++){
 const labels=Array.from(p.children).filter(e=>e.tagName==='LABEL'||e.tagName==='LEGEND');
 if(labels.length===1){label=labels[0].textContent;break;}
}
return {selected:selected.trim(), selectedValues, inputValue:el.value||'', announcement, expanded:el.getAttribute('aria-expanded'),
 leverLocation:!!leverLocation, requiresKeyEvents:!!leverLocation || !!el.closest('.select__control'),
 label,
 // Workday-style custom selects are buttons whose committed value is only
 // their visible text ("Bachelors"), not a react-select single-value or
 // aria-valuetext. Keep it separate from `selected` so progress counting is
 // unchanged, but let select_option recognize an already-answered control.
 displayText: el.tagName==='BUTTON' ? (el.innerText||el.textContent||'').replace(/\s+/g,' ').trim() : closedChoiceText(el),
 selectedOptions:popups.flatMap(p=>Array.from(p.querySelectorAll('[role=option][aria-selected=true]')).map(n=>n.textContent.trim())),
 popups, editable:el.tagName==='INPUT' || el.tagName==='TEXTAREA'};
"""


def _norm(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold().replace("’", "'")


_DECLINE_CHOICES = {
    "decline to self-identify",
    "decline to self identify",
    "i don't wish to answer",
    "i do not wish to answer",
    "prefer not to say",
    "prefer not to answer",
}


def _graduation_range_matches(label, option, saved_date):
    if not re.search(r"\b(?:graduation date|date of graduation)\b", label or "", re.I):
        return False
    from datetime import date
    from job_eligibility import DATE_PATTERN, MONTHS

    try:
        expected = date.fromisoformat(str(saved_date))
    except ValueError:
        return False
    match = re.fullmatch(
        r"(?:between\s+)?" + DATE_PATTERN + r"\s*(?:[-–—]|to|through|and)\s*" + DATE_PATTERN,
        str(option).strip(), re.I,
    )
    if not match:
        return False
    start, start_year, end, end_year = match.groups()
    left = (int(start_year), next(i for i, m in enumerate(MONTHS, 1) if m.startswith(start.lower().rstrip("."))))
    right = (int(end_year), next(i for i, m in enumerate(MONTHS, 1) if m.startswith(end.lower().rstrip("."))))
    return left <= (expected.year, expected.month) <= right


def _option_matches(actual, wanted):
    if not _norm(wanted):
        # An empty request is never a committed answer. Without this, a
        # custom button with no display text matched '' and a required
        # dropdown was reported "already selected" (Crowe 2026-11-08).
        return False
    if _norm(actual) == _norm(wanted):
        return True
    if _norm(actual) in _DECLINE_CHOICES and _norm(wanted) in _DECLINE_CHOICES:
        return True
    # Country picker labels may append a dial code; never accept arbitrary prefixes.
    return _norm(re.sub(r"\s*\(?\+\d{1,4}\)?\s*$", "", str(actual))) == _norm(wanted)


def _us_state_option_matches(label, actual, wanted):
    return bool(re.search(r"\bstate\b", str(label), re.I)) and _norm(actual) == _norm(wanted) + ", united states"


def _us_country_option_matches(label, actual, wanted):
    if not re.search(r"\bcountry\b", str(label), re.I):
        return False
    aliases = {"us", "usa", "unitedstates", "unitedstatesofamerica"}
    def country_key(text):
        text = re.sub(r"\s*\(?\+\d{1,4}\)?\s*$", "", str(text or ""))
        return re.sub(r"[^a-z]", "", text.casefold())
    return country_key(actual) in aliases and country_key(wanted) in aliases


_US_REGION_CODES = dict(zip(
    ("alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|"
     "hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|"
     "michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|"
     "new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|"
     "south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|"
     "wisconsin|wyoming|district of columbia").split("|"),
    ("al ak az ar ca co ct de fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj "
     "nm ny nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv wi wy dc").split(),
))


def _location_option_matches(actual, wanted):
    actual_parts = [_norm(part) for part in str(actual or "").split(",")]
    wanted_parts = [_norm(part) for part in str(wanted or "").split(",")]
    if len(actual_parts) != 3 or len(wanted_parts) not in (2, 3):
        return False
    if not _us_country_option_matches("country", actual_parts[2], "United States"):
        return False
    if len(wanted_parts) == 3 and not _us_country_option_matches("country", wanted_parts[2], "United States"):
        return False
    region = _US_REGION_CODES.get(wanted_parts[1], wanted_parts[1])
    return (region in _US_REGION_CODES.values() and actual_parts[0] == wanted_parts[0]
            and _US_REGION_CODES.get(actual_parts[1], actual_parts[1]) == region)


# Greenhouse "Discipline"-style comboboxes only accept a fixed option list. When
# the planner asks for a value that is not in the list (live run 2026-11-02:
# "Robotics and Autonomous Systems" against "Engineering"), map it to the
# closest real option instead of abandoning a required field and stalling the
# whole form.
_DISCIPLINE_OPTION_FALLBACKS = (
    (
        (
            "robot",
            "autonomous",
            "mechatronic",
            "mechanical",
            "electrical",
            "aerospace",
            "civil",
            "industrial",
            "manufacturing",
        ),
        ("engineering",),
    ),
    (
        (
            "computer science",
            "software",
            "artificial intelligence",
            "machine learning",
            "data science",
            "information systems",
        ),
        ("computer science",),
    ),
    (("mathematics", "statistics", "applied math"), ("mathematics", "statistics")),
    (("physics",), ("physics", "physical sciences")),
    (("chemistry", "biology", "biochem"), ("chemistry", "biology")),
    (
        ("economics", "finance", "business"),
        ("economics", "business", "business administration"),
    ),
)


def _closest_discipline_option(value, options):
    """Return a real option that unambiguously matches the requested value."""
    wanted = _norm(value)
    if not wanted:
        return ""
    normalized = {_norm(opt): opt for opt in options if str(opt or "").strip()}
    for triggers, preferred in _DISCIPLINE_OPTION_FALLBACKS:
        if not any(trigger in wanted for trigger in triggers):
            continue
        for want in preferred:
            for norm_opt, opt in normalized.items():
                if norm_opt == want:
                    return opt
    return ""


def click_element(driver, element, *, alternate_points=False):
    if not alternate_points:
        from playwright_field_actions import run_element_action

        executed = run_element_action(driver, element, "click")
        if executed is not None:
            return executed
    point = driver.execute_script(
        r"""
      const el=arguments[0];
      if(!el?.isConnected || el.matches(':disabled') || el.closest('[aria-disabled=true]')) return null;
      const r=el.getBoundingClientRect();
      const left=Math.max(0,r.left), right=Math.min(innerWidth,r.right);
      const top=Math.max(0,r.top), bottom=Math.min(innerHeight,r.bottom);
      if(right<=left || bottom<=top)return null;
      const positions=arguments[1] ? [[.5,.5],[.2,.5],[.8,.5],[.5,.2],[.5,.8],
        [.2,.2],[.8,.2],[.2,.8],[.8,.8]] : [[.5,.5]];
      for(const [px,py] of positions){
        const x=left+(right-left)*px,y=top+(bottom-top)*py;
        const hit=document.elementFromPoint(x,y);
        if(!el.contains(hit))continue;
        const owner=hit.closest('a,button,input,[role=button]');
        if(hit===el || !arguments[1] || !owner || owner===el)return {x,y};
      }
      return null;
    """,
        element,
        alternate_points,
    )
    if not point:
        return False
    params = {**point, "button": "left", "clickCount": 1}
    driver.execute_cdp_cmd(
        "Input.dispatchMouseEvent", {"type": "mousePressed", **params}
    )
    driver.execute_cdp_cmd(
        "Input.dispatchMouseEvent", {"type": "mouseReleased", **params}
    )
    return True


def is_final_apply_control(driver, element=None, *, target_token=None):
    """An Apply CTA is final only when it submits an applicant-details form."""
    return driver.execute_script(
        FIELD_QUESTION_JS + r"""
        const e=arguments[0]||window.__jobTailorGroundedTargets?.[arguments[1]];
        if(!e?.isConnected || !e.matches('button[type=submit i],input[type=submit i]'))return false;
        const label=(e.innerText||e.value||e.getAttribute('aria-label')||'').trim().replace(/\s+/g,' ');
        if(!/^(?:apply|apply now|apply for this job)$/i.test(label) || !e.form)return false;
        const fields=Array.from(e.form.elements).filter(field=>
          field.matches('input:not([type=hidden],[type=submit]),textarea,select')&&!field.disabled);
        if(fields.some(field=>field.type==='password'))return false;
        const identity=field=>[
          field.name,field.id,fieldQuestion(field),field.getAttribute('autocomplete')
        ].join(' ').replace(/[_-]+/g,' ');
        return fields.some(field=>field.type==='email'||/\be[ -]?mail\b/i.test(identity(field))) &&
          fields.some(field=>field.type==='file'||/\b(?:name|given name|family name)\b/i.test(identity(field)));
        """,
        element, target_token,
    ) is True


def optional_messaging_optin(driver, action):
    if action.get("action") != "click" or not action.get("_target_token"):
        return False
    label = str(action.get("target_desc") or "").lower()
    if not re.search(r"text messag|\bsms\b|marketing|newsletter", label) or re.search(
        r"\bno\b|decline|do not|don.t", label
    ):
        return False
    return bool(
        driver.execute_script(
            r"""
      const e=window.__jobTailorGroundedTargets?.[arguments[0]];
      if(!e||!['radio','checkbox'].includes(e.type))return false;
      const group=e.closest('fieldset,[role=radiogroup],[role=group]');
      return !e.required&&e.getAttribute('aria-required')!=='true'&&
        !(group&&(group.getAttribute('aria-required')==='true'||group.querySelector('input[required]')));
    """,
            action["_target_token"],
        )
    )


def application_data_consent(driver, action):
    """Recognize the live recruitment privacy checkbox, not unrelated agreements."""
    if action.get("action") != "click" or not action.get("_target_token"):
        return False
    if re.search(
        r"\b(?:certify|attest|personalized emails|terms of|terms and conditions|legal agreement)\b",
        str(action.get("_application_agreement") or ""), re.I,
    ):
        return False
    return bool(
        driver.execute_script(
            r"""
      const e=window.__jobTailorGroundedTargets?.[arguments[0]];
      if(!e||!(e.type==='checkbox'||e.getAttribute('role')==='checkbox'))return false;
      for(let p=e.parentElement,n=0;p&&n<5&&p.tagName!=='BODY';p=p.parentElement,n++){
        const text=(p.textContent+' '+Array.from(p.querySelectorAll('a')).map(a=>a.href).join(' ')).toLowerCase();
        if(/background check|credit check|arbitration|non.compet|employment (?:agreement|contract)|waiv.{0,20}rights/.test(text))return false;
        if(/privacy (?:notice|policy)|privacy-notice|personal data.{0,100}recruit|data.{0,40}processing/.test(text))return true;
      }
      return false;
    """,
            action["_target_token"],
        )
    )


_LEGAL_AGREEMENT_LABEL = re.compile(
    r"\b(?:terms (?:and conditions|of (?:use|service))|legal agreement|"
    r"i (?:hereby )?(?:certify|attest)|i consent to (?:the )?processing|"
    r"keep me informed with personalized emails)\b",
    re.IGNORECASE,
)


def is_application_agreement(label):
    return bool(_LEGAL_AGREEMENT_LABEL.search(str(label or "")))


def required_application_agreements(state):
    """Read required legal checkboxes from the form, including visually styled inputs."""
    return [
        field["label"]
        for field in state.get("fields", [])
        if field.get("type") == "checkbox"
        and field.get("required")
        and not field.get("value")
        and is_application_agreement(field.get("label", ""))
    ]


_NUMERIC_VALIDATION_JS = r"""
function numericValidationError(input, form) {
 const state=input.validity;
 if(state.valid) return false;
 // Custom application widgets can have no native form submission or step.
 // The browser's implicit integer step does not apply to those widgets.
 return !(state.stepMismatch && !input.hasAttribute('step') &&
   (!form || form.noValidate) && !state.badInput && !state.rangeOverflow &&
   !state.rangeUnderflow && !state.valueMissing && !state.customError);
}
"""


def numeric_input_value(value, *, gpa=False):
    """Format a known value for a native numeric control."""
    text = str(value).strip()
    if gpa:
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:/|out of)\s*\d+(?:\.\d+)?", text, re.I)
        if match:
            text = match[1]
    return text if re.fullmatch(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)", text) else None


def fill_element(driver, element, value):
    from playwright_field_actions import run_element_action

    if driver.execute_script(
        _NUMERIC_VALIDATION_JS + """
        const [input, value] = arguments;
        if (input.type !== 'number') return true;
        const probe = input.cloneNode();
        probe.value = value;
        return Boolean(probe.value) && !numericValidationError(probe, input.form);
        """, element, str(value),
    ) is False:
        return False
    executed = run_element_action(driver, element, "fill", str(value))
    if executed is not None:
        return executed
    editable = driver.execute_script(
        r"""
      const e=arguments[0];
      if(!e?.isConnected || e.disabled || e.readOnly) return false;
      e.focus(); if(e.select) e.select();
      return document.activeElement===e;
    """,
        element,
    )
    if not editable:
        return False
    try:
        is_number = driver.execute_script("return arguments[0].type === 'number';", element) is True
        if not is_number:
            driver.execute_cdp_cmd("Input.insertText", {"text": str(value)})
        if driver.execute_script(
            "return arguments[0].value===arguments[1];", element, str(value)
        ):
            return True
        return bool(
            driver.execute_script(
                r"""
          const e=arguments[0],value=arguments[1];
          if(!e?.isConnected || e.disabled || e.readOnly) return false;
          const proto=e.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
          Object.getOwnPropertyDescriptor(proto,'value').set.call(e,value);
          e.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertFromPaste',data:value}));
          e.dispatchEvent(new Event('change',{bubbles:true}));
          return e.value===value;
        """,
                element,
                str(value),
            )
        )
    except Exception:
        return False


_LOGIN_PAIR_JS = r"""
      const rendered=e=>!!e.getClientRects().length&&!e.disabled;
      const inView=e=>{const r=e.getBoundingClientRect();
        return r.bottom>0&&r.right>0&&r.top<innerHeight&&r.left<innerWidth;};
      const hit=e=>{
        const r=e.getBoundingClientRect();
        const x=r.left+r.width/2, y=r.top+r.height/2;
        if (x<0||y<0||x>=innerWidth||y>=innerHeight) return false;
        const top=document.elementFromPoint(x,y);
        return !!top && (top===e || e.contains(top) || top.contains(e));
      };
      const allInputs=Array.from(document.querySelectorAll('input'));
      const score=e=>{
        let s=0;
        if (inView(e)) s+=4;
        if (hit(e)) s+=8;
        if (document.activeElement===e) s+=16;
        // Later in the DOM is normally the topmost dialog copy.
        s += allInputs.indexOf(e)*0.001;
        return s;
      };
      const emails=allInputs.filter(rendered).filter(e=>
        e.type==='email'||/email/i.test([e.name,e.autocomplete,e.getAttribute('aria-label'),
          Array.from(e.labels||[]).map(l=>l.textContent).join(' ')].join(' ')));
      const passwords=Array.from(document.querySelectorAll('input[type=password]')).filter(rendered);
      if(!emails.length||!passwords.length) return null;
      const scope=e=>e.closest('form,[role="dialog"],[aria-modal="true"]');
      // Only pair fields that are actually the interactive top layer. Workday
      // keeps hidden panels (Forgot Password, Create Account) mounted, and
      // pairing across panels would type the login password into a reset form.
      const pick=(requireHit)=>{
        let best=null;
        for(const em of emails) for(const pw of passwords){
          if(requireHit&&!(hit(em)&&hit(pw))) continue;
          const shared=scope(em)&&scope(em)===scope(pw)?20:0;
          if(!shared) continue;
          const s=score(em)+score(pw)+shared;
          if(!best||s>best.score) best={score:s,email:em,password:pw};
        }
        return best;
      };
      const best=pick(true)||pick(false);
      return best?{email:best.email,password:best.password}:null;
"""


def fill_local_login(driver, values):
    """Use local credentials rather than trusting unrelated Chrome autofill.

    Workday renders the sign-in form twice (the step panel plus a stacked
    dialog), so requiring exactly one email and one password refused every
    attempt. Pick the topmost hit-testable pair instead.
    """
    email, password = values.get("{{LOGIN_EMAIL}}"), values.get("{{SITE_PASSWORD}}")
    if not email or not password:
        return False
    fields = driver.execute_script(_LOGIN_PAIR_JS)
    if not fields:
        return False
    if not fill_element(driver, fields["email"], email):
        return False
    # Committing the email can re-render the password node; re-select it.
    fields = driver.execute_script(_LOGIN_PAIR_JS) or fields
    if not fill_element(driver, fields["password"], password):
        return False
    final = driver.execute_script(_LOGIN_PAIR_JS)
    if not final:
        return False
    return bool(
        driver.execute_script(
            "return String(arguments[0].value||'')===arguments[2]"
            "&&String(arguments[1].value||'')===arguments[3];",
            final["email"],
            final["password"],
            email,
            password,
        )
    )


def select_option(driver, target, value, timeout=3.0):
    """Only act on options owned by this control, then verify its committed value."""
    from education_consistency import equivalent_degree_options

    if not str(value or "").strip():
        return False, "no option value requested"
    state = driver.execute_script(_CONTROL_JS, target) or {}
    question = state.get("label") or ""
    selected = state.get("selected") or state.get("displayText")
    if (
        _option_matches(state.get("selected"), value)
        or _option_matches(state.get("displayText"), value)
        or _graduation_range_matches(question, state.get("selected") or state.get("displayText"), value)
        or (selected and equivalent_degree_options(question, value, [selected]))
        or any(_option_matches(text, value) for text in state.get("selectedValues", []))
        or _us_country_option_matches(state.get("label"), state.get("selected"), value)
        or (state.get("leverLocation") and _location_option_matches(state.get("selected"), value))
    ):
        return True, f"already selected: {value}"
    if re.fullmatch(r"\+\d{1,4}", str(state.get("selected") or "").strip()):
        if click_element(driver, target):
            selected_state = driver.execute_script(_CONTROL_JS, target) or {}
            from external_agent_controller import execute_browser_key

            execute_browser_key(driver, {"key": "Escape"})
            if any(
                _option_matches(text, value)
                for text in selected_state.get("selectedOptions") or []
            ):
                return True, f"already selected: {value}"
    native_labels = driver.execute_script(
        "return arguments[0].tagName==='SELECT'?Array.from(arguments[0].options).filter(o=>!o.disabled).map(o=>o.textContent.trim()):null;",
        target,
    )
    if native_labels is not None:
        equivalent = [label for label in native_labels if _option_matches(label, value)]
        if not equivalent:
            equivalent = [label for label in native_labels
                          if _us_country_option_matches(state.get("label"), label, value)]
        if not equivalent:
            equivalent = [label for label in native_labels
                          if _graduation_range_matches(question, label, value)]
        if not equivalent:
            equivalent = equivalent_degree_options(question, value, native_labels)
        if len(equivalent) == 1:
            value = equivalent[0]
        else:
            # Native selects skipped the discipline fallback that comboboxes
            # get below, so "Robotics" against an Engineering/Computer Science
            # list failed the whole application (Parallel Systems 2026-11-10).
            fallback = _closest_discipline_option(value, native_labels)
            if fallback:
                value = fallback
        from playwright_field_actions import run_element_action

        executed = run_element_action(driver, target, "select", str(value))
        if executed is not None:
            return executed, "native option verified" if executed else "no unique exact native option"
    native = driver.execute_script(
        r"""
      const e=arguments[0], wanted=arguments[1].trim().toLowerCase();
      if(e.tagName!=='SELECT') return null;
      const matches=Array.from(e.options).filter(o=>!o.disabled &&
        (o.textContent.trim().toLowerCase()===wanted || o.value.toLowerCase()===wanted));
      if(matches.length!==1) return false;
      e.value=matches[0].value;
      e.dispatchEvent(new Event('input',{bubbles:true}));
      e.dispatchEvent(new Event('change',{bubbles:true}));
      return e.selectedOptions[0]===matches[0];
    """,
        target,
        str(value),
    )
    if native is not None:
        return bool(
            native
        ), "native option verified" if native else "no unique exact native option"
    # Close an unrelated phone-country popup before opening the intended combobox.
    from external_agent_controller import execute_browser_key

    execute_browser_key(driver, {"key": "Escape"})
    driver.execute_script(
        "arguments[0].scrollIntoView({block:'center',behavior:'instant'});", target
    )
    if not click_element(driver, target):
        wrapper = driver.execute_script(
            """const e=arguments[0], w=e.closest('.select__control,[class*="-control"]');
            return w && w.querySelectorAll('[role=combobox]').length===1
            && w.querySelector('[role=combobox]')===e ? w : null;""", target,
        )
        if wrapper is None or not click_element(driver, wrapper):
            return False, "intended dropdown is covered or outside the viewport"
    state = driver.execute_script(_CONTROL_JS, target) or {}
    deadline = time.monotonic() + (max(timeout, 8.0) if state.get("editable") else timeout)
    search_at = time.monotonic() + 0.3
    search_terms = []
    if state.get("editable") and _norm(value) not in _DECLINE_CHOICES:
        if re.search(r"\b(city|location)\b", state.get("label", ""), re.I) and "," in str(value):
            search_terms.append(str(value).split(",", 1)[0].strip())
        search_terms.append(value)
    options_seen = []
    while time.monotonic() < deadline:
        state = driver.execute_script(_CONTROL_JS, target) or {}
        matches = []
        options_seen = []
        all_options = []
        for popup in state.get("popups") or []:
            options = (
                driver.execute_script(
                    r"""
              const popup=arguments[0];
              return Array.from(popup.querySelectorAll(popup.matches('.dropdown-results')
                  ? ':scope > .dropdown-location' : '[role=option],[role=menuitem]'))
                .filter(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0})
                .map(e=>{
                  const named=e.querySelector('[data-option-label],[class*="ResultName"],[class*="OptionLabel"]');
                  const leaf=Array.from(e.querySelectorAll('*')).find(n=>!n.children.length&&n.textContent.trim());
                  return {el:e,text:(e.innerText||e.textContent||'').replace(/\s+/g,' ').trim(),
                    label:(e.getAttribute('aria-label')||named?.textContent||leaf?.textContent||e.textContent||'').replace(/\s+/g,' ').trim()};
                });
            """,
                    popup,
                )
                or []
            )
            options_seen.extend(o.get("label") or o["text"] for o in options)
            all_options.extend(options)
            matches.extend(
                o
                for o in options
                if _option_matches(o.get("label"), value)
                or _option_matches(o["text"], value)
            )
        if not matches and re.search(
            r"\b(city|location)\b", state.get("label", ""), re.I
        ):
            matches = [o for o in all_options if _location_option_matches(
                o.get("label") or o["text"], value
            )]
            # Accept a unique fully qualified city, never a similarly named town.
            if not matches and not state.get("leverLocation") and len(str(value).split(",")) >= 2:
                matches = [
                    o
                    for o in all_options
                    if _norm(o.get("label") or o["text"]).startswith(_norm(value) + ",")
                ]
        if not matches:
            matches = [o for o in all_options if _us_state_option_matches(
                state.get("label", ""), o.get("label") or o["text"], value
            )]
        if not matches:
            matches = [o for o in all_options if _us_country_option_matches(
                state.get("label", ""), o.get("label") or o["text"], value
            )]
        if not matches:
            matches = [o for o in all_options if _graduation_range_matches(
                question, o.get("label") or o["text"], value
            )]
        if not matches:
            equivalent = equivalent_degree_options(
                question, value, [o.get("label") or o["text"] for o in all_options]
            )
            matches = [o for o in all_options if (o.get("label") or o["text"]) in equivalent]
        if len(matches) == 1:
            committed_value = matches[0].get("label") or matches[0]["text"]
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'nearest',behavior:'instant'});",
                matches[0]["el"],
            )
            if not click_element(driver, matches[0]["el"]):
                return False, "associated option is covered"
            verify_deadline = time.monotonic() + 1.0
            while time.monotonic() < verify_deadline:
                committed = driver.execute_script(_CONTROL_JS, target) or {}
                announced = _norm(committed.get("announcement"))
                if (
                    _option_matches(committed.get("selected"), committed_value)
                    or _option_matches(committed.get("displayText"), committed_value)
                    or any(
                        _option_matches(text, committed_value)
                        for text in committed.get("selectedValues", [])
                    )
                    or (
                        _norm(matches[0]["text"]) in announced
                        and "selected" in announced
                    )
                    or (
                        committed.get("expanded") == "false"
                        and _option_matches(
                            committed.get("inputValue"), committed_value
                        )
                    )
                ):
                    return True, f"committed dropdown value verified: {committed_value}"
                time.sleep(0.05)
            # Dial-code-only displays hide the country name; verify the selected
            # option in this control's own menu instead of assuming +1 means US.
            if re.fullmatch(
                r"\+\d{1,4}", str(committed.get("selected") or "").strip()
            ) and click_element(driver, target):
                checked = driver.execute_script(_CONTROL_JS, target) or {}
                execute_browser_key(driver, {"key": "Escape"})
                if any(
                    _option_matches(text, value)
                    for text in checked.get("selectedOptions") or []
                ):
                    return True, f"committed country option verified: {value}"
            return (
                False,
                "option click did not update intended dropdown; committed="
                + str(committed.get("selected", "")),
            )
        if len(matches) > 1:
            return False, "ambiguous options in intended dropdown"
        if search_terms and time.monotonic() >= search_at:
            term = search_terms.pop(0)
            if state.get("requiresKeyEvents"):
                from selenium.webdriver.common.keys import Keys

                target.send_keys(Keys.CONTROL, "a", Keys.NULL, str(term))
            else:
                fill_element(driver, target, term)
            search_at = time.monotonic() + 2
        time.sleep(0.1)
    if state.get("editable"):
        # Remove an unsuccessful search so the next observation sees real choices.
        fill_element(driver, target, "")
        time.sleep(0.2)
        state = driver.execute_script(_CONTROL_JS, target) or {}
        options_seen = []
        for popup in state.get("popups") or []:
            options_seen.extend(
                driver.execute_script(
                    "return Array.from(arguments[0].querySelectorAll('[role=option]')).map(e=>e.textContent.trim());",
                    popup,
                )
                or []
            )
    fallback = _closest_discipline_option(value, options_seen)
    if fallback and _norm(fallback) != _norm(value):
        ok, message = select_option(driver, target, fallback, timeout=timeout)
        if ok:
            return True, f"{message} (mapped {value!r} -> {fallback!r})"
    return (
        False,
        "Requested option does not exist. Do not repeat it or submit. Choose an exact option from this control after reviewing its wording: "
        + "; ".join(options_seen[:80])[:6000],
    )


def progress_state(driver):
    raw = (
        driver.execute_script(_CLOSED_COMBOBOX_VALUE_JS + FIELD_QUESTION_JS + _DOCUMENT_INPUT_JS + _URL_FIELD_JS + _COMBOBOX_VALUE_OWNER_JS + _NUMERIC_VALIDATION_JS + _WORKDAY_SELECTED_VALUE_JS + r"""
      const rows=[], uploads=[], attachedInputFiles=[], grouped=new Set();
      const fieldLabel = e => {
        if(e.labels?.length)return e.labels[0];
        for(let p=e.parentElement,n=0;p&&n<4&&p.tagName!=='BODY';p=p.parentElement,n++){
          const labels=Array.from(p.children).filter(x=>x.tagName==='LABEL'||x.tagName==='LEGEND');
          if(labels.length===1)return labels[0];
        }
        return null;
      };
      const isRequired=(e,label)=>e.required||e.getAttribute('aria-required')==='true'||
        /(?:^|[\s_])required(?:[\s_]|$)/i.test(label?.className||'')||/\*\s*$/.test(label?.textContent||'');
      for(const e of document.querySelectorAll('input,textarea,select,[role=combobox],[role=checkbox]')) {
        const role=e.getAttribute('role');
        if(['hidden','submit'].includes(e.type) || (e.type==='button' && !['combobox','checkbox'].includes(role))) continue;
        if(e.disabled) continue;
        if(e.matches('[role=combobox]') && e.querySelector('input,textarea,select')) continue;
        if(e.type==='checkbox' && e.parentElement.querySelector('button[aria-pressed]'))continue;
        if(e.closest('[role=listbox],[role=menu],.iti__dropdown-content') || /__search-input$/.test(e.id)) continue;
        const r=e.getBoundingClientRect(),style=getComputedStyle(e);
        const visibleChoice=['checkbox','radio'].includes(e.type)&&Array.from(e.labels||[]).some(l=>l.getClientRects().length&&getComputedStyle(l).visibility!=='hidden');
        if(e.type!=='file' && !visibleChoice && (!r.width || !r.height || style.visibility==='hidden' || (style.opacity==='0' && e.getAttribute('role')!=='combobox'))) continue;
        const label=fieldLabel(e);
        let name=fieldQuestion(e)||label?.textContent ||
          (e.getAttribute('aria-labelledby')||'').split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' ').trim() ||
          e.getAttribute('aria-label') || e.placeholder || e.name || e.id;
        if(e.tagName==='SELECT'){
          const hint=(e.options[0]?.textContent||'').replace(/\.+$/,'').trim();
          if(/^(month|year)$/i.test(hint)&&!new RegExp(hint,'i').test(name))name+=' '+hint;
        }
        let value=e.type==='password' ? !!e.value : e.value;
        if(e.matches('input[data-qa="location-input"]')) {
          const chosen=e.parentElement.querySelector('input[type=hidden][name="selectedLocation"]');
          if(chosen && !chosen.value)value='';
        }
        if(e.type==='file') {
          const documentInfo=documentInput(e);
          if(documentInfo.kind==='skip') continue;
          const uploadLabel=documentInfo.kind||[e.id,e.name,name].join(' ');
          if(documentInfo.kind)name=documentInfo.kind;
          const files=Array.from(e.files||[]).map(f=>f.name);
          for(const chip of documentScope(e)?.querySelectorAll('[aria-label^="Preview file:"]')||[]){
            const verified=window.__jobTailorUploadChips?.get(chip);
            if(verified && chip.getAttribute('aria-label')===verified.label)files.push(verified.filename);
          }
          value=files.join(';');
          attachedInputFiles.push(...files);
          uploads.push(uploadLabel);
        }
        if(e.getAttribute('role')==='combobox' || e.closest('[role=combobox]')) {
          const owner=e.closest('[role=combobox]');
          const root=comboboxValueOwner(e);
          if(root){
            value=root.querySelector('[class*="single-value"],[class*="singleValue"]')?.textContent || '';
            if(!value)value=Array.from(root.querySelectorAll('[class*="multi-value__label"],[class*="multiValueLabel"]')).map(n=>n.textContent.trim()).join('; ');
          }
          else if(owner?.getAttribute('aria-expanded')==='true') value='';
          else value=owner?.getAttribute('aria-valuetext') || closedChoiceText(owner) || value || '';
        }
        const workdaySelection=workdaySelectedValue(e);
        if(workdaySelection !== null)value=workdaySelection;
        if(['checkbox','radio'].includes(e.type)) value=e.checked;
        else if(role==='checkbox') value=e.getAttribute('aria-checked')==='true';
        const required=isRequired(e,label)||e.closest('[role=combobox]')?.getAttribute('aria-required')==='true';
        if(['checkbox','radio'].includes(e.type) && e.name){
          const choices=Array.from((e.closest('[data-field-path],fieldset,[role=radiogroup],[role=group]')||e.form||document).querySelectorAll('input')).filter(n=>
            n.type===e.type&&n.name===e.name&&!n.disabled&&(n.getClientRects().length||Array.from(n.labels||[]).some(l=>l.getClientRects().length)));
          if(choices.length>1){
            if(grouped.has(choices[0]))continue;
            grouped.add(choices[0]);
            const group=e.closest('[data-field-path],fieldset,[role=radiogroup],[role=group]');
            const groupLabel=group?.querySelector(':scope > label,:scope > legend');
            const smsChoice=e.type==='radio'&&e.name==='communicationConsent'&&group?.querySelector('input[type=tel]');
            const question=smsChoice?'Text message consent':
              groupLabel?.textContent||group?.getAttribute('aria-label')||e.getAttribute('description')||e.name;
            rows.push({id:choices[0].id,label:question.trim(),value:choices.filter(n=>n.checked).map(n=>fieldLabel(n)?.textContent||n.value).join('; '),required:!!(group&&isRequired(group,groupLabel))||choices.some(n=>isRequired(n,fieldLabel(n)))});
            continue;
          }
        }
        const urlField=isUrlField(e);
        const invalid=e.getAttribute('aria-invalid')==='true'||(e.willValidate&&e.validity&&
          (e.type==='number'?numericValidationError(e,e.form):
            !e.validity.valid && !(workdaySelection && e.validity.valueMissing)));
        rows.push({id:e.id||e.name,label:(name||'').replace(/\s+/g,' ').trim(),value,required,
          type:role==='checkbox'?'checkbox':urlField?'url':e.type||role||'',invalid});
      }
      for(const group of document.querySelectorAll('[data-field-path],fieldset,[role=radiogroup]')){
        const buttons=Array.from(group.querySelectorAll('button[aria-pressed]'));
        if(!buttons.length||buttons.some(b=>b.closest('[data-field-path],fieldset,[role=radiogroup]')!==group))continue;
        const label=group.querySelector(':scope > label,:scope > legend');
        const selected=buttons.find(b=>b.getAttribute('aria-pressed')==='true');
        rows.push({id:group.getAttribute('data-field-path')||group.id,label:label?.textContent?.trim()||group.getAttribute('aria-label')||'',value:selected?.textContent?.trim()||'',required:isRequired(group,label)});
      }
      // Multi-select questions can use different names for each checkbox.
      // Their required marker belongs to the heading, not the individual options.
      for(const heading of document.querySelectorAll('label,legend')){
        if(!heading.getClientRects().length||heading.querySelector('input')||!isRequired(heading,heading))continue;
        let scope=heading.parentElement;
        for(let n=0;scope&&scope.tagName!=='BODY'&&n<4;n++,scope=scope.parentElement){
          if(scope.querySelector('input:not([type=checkbox]),textarea,select'))break;
          const choices=Array.from(scope.querySelectorAll('input[type=checkbox]')).filter(e=>
            !e.disabled&&(e.getClientRects().length||Array.from(e.labels||[]).some(l=>l.getClientRects().length)));
          if(choices.length<2)continue;
          const headings=Array.from(scope.querySelectorAll('label,legend')).filter(e=>!e.querySelector('input')&&isRequired(e,e));
          if(headings.length!==1||headings[0]!==heading)break;
          const ids=new Set(choices.map(e=>e.id||e.name).filter(Boolean));
          for(let i=rows.length-1;i>=0;i--)if(ids.has(rows[i].id))rows.splice(i,1);
          rows.push({id:scope.id||heading.id||choices[0].id,label:heading.textContent.trim(),
            value:choices.filter(e=>e.checked).map(e=>fieldLabel(e)?.textContent||e.value).join('; '),required:true});
          break;
        }
      }
      const attachmentText=Array.from(document.querySelectorAll('body *')).filter(e=>!e.children.length && e.getClientRects().length).map(e=>e.textContent).join('\n');
      const attachments=attachmentText.match(/[A-Za-z0-9_. -]+\.(?:pdf|docx?)\b/gi)||[];
      const documentControls=Array.from(document.querySelectorAll('label,legend,button,[role=button]'))
        .filter(e=>e.getClientRects().length && /resume|curriculum vitae|\bcv\b|cover letter|transcript/i.test(e.textContent||''))
        .filter(e=>/upload|attach|drop|browse|choose|select/i.test(e.textContent||''))
        .map(e=>e.textContent.trim());
      return {url:location.href,rows,uploads,documentControls,attachments:[...new Set([...attachedInputFiles,...attachments.map(s=>s.trim())])]};
    """)
        or {}
    )
    rows = raw.get("rows") or []
    invalid = [
        row["label"] for row in rows if row.get("value") and (
            row.get("invalid")
            or (row.get("type") == "url" and canonical_form_url(row["value"]) != row["value"])
        )
    ]
    missing = [r["label"] for r in rows if r.get("required") and not r.get("value")]
    return {
        "digest": hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest(),
        "filled": sum(bool(r.get("value")) for r in rows),
        "missing": missing,
        "invalid": invalid,
        "total": len(rows),
        "url": raw.get("url", ""),
        "attached_files": raw.get("attachments") or [],
        "fields": rows,
        "requested_documents": requested_document_kinds(raw),
    }


def requested_document_kinds(raw):
    kinds = []
    for label in list(raw.get('uploads') or []) + list(raw.get('documentControls') or []):
        label = str(label).lower()
        kind = ('cover' if 'cover' in label else 'transcript' if 'transcript' in label
                else 'combined' if 'combined' in label else 'resume')
        if kind not in kinds:
            kinds.append(kind)
    return kinds


def dismiss_browser_popup(driver):
    from external_agent_controller import execute_browser_key

    popups = (
        driver.execute_script(r"""
      return Array.from(document.querySelectorAll('dialog,[role=dialog],[aria-modal=true],[role=listbox],[role=menu]'))
        .filter(e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden'});
    """)
        or []
    )
    if not popups:
        execute_browser_key(driver, {"key": "Escape"})
        return (
            False,
            "Escape dispatched, but no identified popup closure verified; target an exact visible Close control",
        )
    popup = popups[-1]
    close = (
        driver.execute_script(
            r"""
      return Array.from(arguments[0].querySelectorAll('button,[role=button]')).filter(e=>{
        const name=(e.getAttribute('aria-label')||e.getAttribute('title')||e.innerText||'').trim();
        return /^(close(?: (?:dialog|popup|window))?|dismiss|not now|no thanks|[×✕])$/i.test(name)&&e.getClientRects().length&&!e.disabled;
      });
    """,
            popup,
        )
        or []
    )
    if len(close) == 1:
        click_element(driver, close[0])
    else:
        execute_browser_key(driver, {"key": "Escape"})
    deadline = time.monotonic() + 1
    from selenium.common.exceptions import StaleElementReferenceException

    while time.monotonic() < deadline:
        try:
            remaining = driver.execute_script(
                "const e=arguments[0],r=e.getBoundingClientRect(),s=getComputedStyle(e);return e.isConnected&&r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden';",
                popup,
            )
        except StaleElementReferenceException:
            remaining = False
        if not remaining:
            return True, "browser popup closure verified"
        time.sleep(0.1)
    return (
        False,
        "popup is still visible; use its exact Close control instead of repeating Escape",
    )


def execute_background_action(driver, action, ctx, *, validate_only=False):
    from external_agent_controller import (
        execute_browser_key,
        execute_browser_navigation,
    )

    verb = action.get("action")
    if verb == "dismiss":
        return dismiss_browser_popup(driver)
    if verb in ("key", "press"):
        return execute_browser_key(driver, action)
    if verb in (
        "switch_tab",
        "open_tab",
        "close_tab",
        "navigate",
        "url",
        "back",
        "forward",
        "reload",
    ):
        return execute_browser_navigation(driver, action)
    if verb == "scroll":
        amount = int(action.get("scroll_amount") or 500)
        if str(action.get("scroll_direction")).lower() == "up":
            amount = -amount
        moved = driver.execute_script(
            r"""
          const amount=arguments[0],root=document.scrollingElement;
          const can=e=>e&&e.scrollHeight>e.clientHeight+1&&(amount>0?e.scrollTop+e.clientHeight<e.scrollHeight-1:e.scrollTop>0);
          let target=can(root)?root:null;
          if(!target)for(let e=document.elementFromPoint(innerWidth/2,innerHeight/2);e&&e!==root;e=e.parentElement){
            if(can(e)&&/auto|scroll/.test(getComputedStyle(e).overflowY)){target=e;break;}
          }
          if(!target)return false;
          const before=target.scrollTop;
          target.scrollBy({top:amount,behavior:'instant'});
          return Math.abs(target.scrollTop-before)>1;
        """,
            amount,
        )
        return (
            (True, "browser scroll movement verified")
            if moved
            else (
                False,
                "Scroll boundary reached; no movement occurred. Stop repeating page scrolls and inspect the visible controls or locate the exact missing field.",
            )
        )
    if verb == "wait":
        time.sleep(0.2)
        return True, "browser observation wait"
    if verb == "upload":
        kind = action.get("file")
        path = Path((ctx.get("upload_paths") or {}).get(kind) or "")
        if not path.is_file():
            return False, "configured application document is missing"
        inputs = (
            driver.execute_script(
                _DOCUMENT_INPUT_JS + r"""
          const kind=arguments[0];
          const inputs=Array.from(document.querySelectorAll('input[type=file]'))
            .filter(e=>!e.disabled).map(e=>({el:e,kind:documentInput(e).kind}))
            .filter(item=>item.kind!=='skip');
          const named=inputs.filter(item=>item.kind===kind);
          if(named.length)return named.map(item=>item.el);
          return inputs.length===1 && !inputs[0].kind ? [inputs[0].el] : [];
        """,
                kind,
            )
            or []
        )
        if len(inputs) != 1:
            return (
                False,
                "upload input is not uniquely identified for the requested document",
            )
        target = inputs[0]
        attachment_js = _DOCUMENT_INPUT_JS + r"""
          const [filename, kind, justUploaded]=arguments;
          const controls=Array.from(document.querySelectorAll('input[type=file]'));
          const matching=controls.filter(e=>documentInput(e).kind===kind);
          const input=matching.length===1?matching[0]:
             controls.length===1 && !documentInput(controls[0]).kind?controls[0]:null;
          if(!input)return false;
          const scope=documentScope(input);
          if(scope?.querySelector('[role=progressbar]'))return false;
          if(Array.from(input.files||[]).some(f=>f.name===filename))return true;
          if((scope?.innerText||'').includes(filename))return true;
          const chips=Array.from(scope?.querySelectorAll('[aria-label^="Preview file:"]')||[]);
          if(chips.length===1){
            const chip=chips[0], label=chip.getAttribute('aria-label'), shown=label.slice('Preview file:'.length).trim();
            const shortened=shown.match(/^(.{6,})(?:\.\.\.|…)(\.[a-z0-9]+)$/i);
            const verified=window.__jobTailorUploadChips?.get(chip);
            if(verified?.filename===filename && verified.label===label)return true;
            if(shown===filename || (justUploaded && shortened && filename.startsWith(shortened[1]) && filename.endsWith(shortened[2]))){
              (window.__jobTailorUploadChips ||= new WeakMap()).set(chip,{filename,label});
              return true;
            }
          }
          return false;
        """
        filename = upload_basename(path, kind)
        for existing_name in dict.fromkeys((filename, path.name)):
            if driver.execute_script(attachment_js, existing_name, kind, False):
                return True, "already attached: " + existing_name
        before_upload = driver.execute_script(
            _DOCUMENT_INPUT_JS + """
            return Boolean(documentScope(arguments[0])?.querySelector('[aria-label^="Preview file:"]'));
            """, target,
        )
        from playwright_field_actions import run_element_action

        staged = str(stage_upload_path(driver, path, kind))
        if run_element_action(driver, target, "upload", staged) is None:
            target.send_keys(staged)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if driver.execute_script(attachment_js, filename, kind, not before_upload):
                return True, "committed browser file attachment verified: " + filename
            time.sleep(0.1)
        return False, "upload did not produce the expected attachment name"
    if verb not in ("click", "paste", "type", "select"):
        return False, "background mode requires explicit browser-scoped form actions"
    if not action.get("_external_grounded"):
        return False, "background form input requires a verified accessibility target"
    if not action.get("_target_token"):
        return (
            False,
            "Browser input requires the verified live node handle; re-observe.",
        )
    target = driver.execute_script(
        r"""
      const node=window.__jobTailorGroundedTargets?.[arguments[0]];
      if(!node?.isConnected || node.disabled || node.getAttribute('aria-disabled')==='true')return null;
      const r=node.getBoundingClientRect(),root=node.getRootNode();
      const hit=(root.elementFromPoint?root:document).elementFromPoint(r.x+r.width/2,r.y+r.height/2);
      return hit===node || node.contains(hit) ? node : null;
    """,
        action["_target_token"],
    )
    if target is None:
        return False, "browser target disappeared"
    url_field = verb in ("paste", "type") and driver.execute_script(
        _URL_FIELD_JS + "return isUrlField(arguments[0]);", target
    ) is True
    if url_field:
        raw_url = str(action.get("text") or "").strip()
        address = canonical_form_url(raw_url)
        if raw_url and not address:
            return False, "Use one complete HTTP(S) URL in this field."
        action["text"] = address or ""
    records = ctx.get("education_records") or []
    if records and verb in ("paste", "type", "select", "click"):
        info = (
            driver.execute_script(
                r"""
          const e=arguments[0];
          function label(n){
            if(!n)return '';
            if(n.labels?.length)return n.labels[0].textContent;
            for(let p=n.parentElement,i=0;p&&i<4&&p.tagName!=='BODY';p=p.parentElement,i++){
              const labels=Array.from(p.children).filter(x=>x.tagName==='LABEL'||x.tagName==='LEGEND');
              if(labels.length===1)return labels[0].textContent;
            }
            return n.getAttribute('aria-label')||n.getAttribute('placeholder')||'';
          }
          const option=e.closest('[role=option]');
          return {label:option?label(document.activeElement):label(e),
            option:!!option,text:option?.innerText||''};
        """,
                target,
            )
            or {}
        )
        from education_consistency import is_school_label, completed_degree_issue

        if verb in ('paste', 'type', 'select'):
            issue = completed_degree_issue(info.get('label', ''), str(action.get('text') or ''), records)
            if issue:
                return False, issue

        if is_school_label(info.get("label", "")):
            value = (
                info.get("text", "")
                if info.get("option")
                else str(action.get("text") or "")
            )
            if value:
                from education_consistency import school_value_issue

                issue = school_value_issue(value, records)
                if issue:
                    return (
                        False,
                        issue
                        + ". Correct the school; never substitute a similar option.",
                    )
    if validate_only:
        return (
            True,
            "Live target and source-backed field value verified without executing input",
        )
    if verb == "click":
        if action.get("_select_choice"):
            selected_script = (
                "const e=arguments[0];return e.matches('input[type=radio],input[type=checkbox]')"
                "?e.checked:['radio','checkbox'].includes(e.getAttribute('role'))"
                "?e.getAttribute('aria-checked')==='true':null;"
            )
            selected = driver.execute_script(selected_script, target)
            if selected is None:
                return False, "Captured choice is no longer a radio or checkbox"
            desired = action.get("_choice_checked", True)
            if selected == desired:
                return True, "requested choice state already committed; kept value"
            if driver.execute_script(
                "return arguments[0].matches('input[type=radio],input[type=checkbox]')"
                " && arguments[0].checkVisibility({opacityProperty:true});", target,
            ) is True:
                from playwright_field_actions import run_element_action

                checked = run_element_action(driver, target, "set_checked", desired)
                if checked is not None:
                    return checked, "requested choice state verified" if checked else "choice selection did not commit"
            if not click_element(driver, target):
                return False, "choice click could not reach the intended control"
            committed = driver.execute_script(selected_script, target)
            return committed == desired, "requested choice state verified" if committed == desired else "choice selection did not commit"
        if (
            driver.execute_script(
                "return arguments[0].matches('button[aria-pressed=true]') && /^(yes|no)$/i.test(arguments[0].textContent.trim()) && !!arguments[0].closest('[data-field-path],fieldset,[role=radiogroup]');",
                target,
            )
            is True
        ):
            return (
                True,
                "requested boolean answer already selected; kept committed value",
            )
        return click_element(driver, target), "browser-only click dispatched"
    value = str(action.get("text") or "")
    role = driver.execute_script(
        "const e=arguments[0]; if(e.type==='number')return 'number'; return e.matches('input[data-qa=location-input]')"
        " && e.parentElement.querySelector('input[name=selectedLocation]')"
        " ? 'combobox' : e.getAttribute('role');", target,
    )
    if verb == "select" or role == "combobox":
        return select_option(driver, target, value)
    if role == "number":
        is_gpa = driver.execute_script(
            FIELD_QUESTION_JS + "return /\\b(?:gpa|grade point average)\\b/i.test(fieldQuestion(arguments[0]) || '');",
            target,
        ) is True
        value = numeric_input_value(value, gpa=is_gpa)
        if value is None:
            return False, "Use one number in this field. Include neither a scale suffix nor units."
    from external_date_picker import commit_date_field

    date_result = commit_date_field(driver, target, value)
    if date_result is not None:
        return date_result
    if not fill_element(driver, target, value):
        if role == "number":
            return False, "The numeric field did not accept this value; check its allowed range and step."
        return False, "browser input could not focus the intended field"
    if url_field and driver.execute_script(
        "const e=arguments[0]; return e.getAttribute('aria-invalid')==='true'||(e.willValidate&&!e.validity.valid);",
        target,
    ) is True:
        return False, "The employer form did not accept this URL."
    landed = driver.execute_script("return arguments[0].value;", target)
    is_phone = "phone" in str(action.get("target_desc") or "").lower()
    ok = str(landed) == value or (
        is_phone and re.sub(r"\D", "", str(landed)) == re.sub(r"\D", "", value)
    )
    return (
        ok,
        "browser field value verified" if ok else "browser field value did not match",
    )


def next_required_field(state):
    """Choose the first unresolved field by the portal's own readback."""
    fields = state.get("fields", [])
    if any(row.get("type") == "password" or re.search(
        r"\b(?:verification|security|one.time) (?:code|passcode)\b", row.get("label") or "", re.I,
    ) for row in fields):
        return None
    invalid = set(state.get("invalid", []))
    for row in fields:
        label = row.get("label")
        if label and row.get("type") != "search" and (
            (row.get("required") and not row.get("value")) or label in invalid
        ):
            return {**row, "unique_label": sum(f.get("label") == label for f in fields) == 1}
    return None


def matches_focused_field(focus, label, dom_id=""):
    if focus.get("id") and dom_id and focus["id"] == dom_id:
        return True
    clean = lambda s: re.sub(r"[^a-z0-9]+", " ", str(s or "").casefold()).strip()
    return focus.get("unique_label", True) and clean(focus["label"]) == clean(label)


def focused_field_owns_option(driver, focus, token):
    """Check live option ownership when its accessible name is just the answer."""
    if not focus.get("id") or not token:
        return False
    try:
        return driver.execute_script(_WORKDAY_SELECTED_VALUE_JS + r"""
const field = document.getElementById(arguments[0]);
const option = window.__jobTailorGroundedTargets?.[arguments[1]];
if (!field || !option?.isConnected || !option.matches('[role=option],[role=menuitem]')) return false;
const root = field.closest('[data-automation-id="multiSelectContainer"],[role=combobox]');
for (const el of [field, root].filter(Boolean)) {
  const ids = [el.getAttribute('aria-controls'), el.getAttribute('aria-owns')].join(' ').trim().split(/\s+/);
  if (ids.some(id => id && document.getElementById(id)?.contains(option))) return true;
}
return Boolean((root && root.contains(option) &&
  option.closest('[data-automation-id="multiSelectContainer"],[role=combobox]') === root)
  || activeWorkdayPopup(field)?.contains(option));
""", focus["id"], token) is True
    except Exception:
        return False


def position_focused_field(driver, field):
    return driver.execute_script(FIELD_QUESTION_JS + r"""
const {id,label,unique_label}=arguments[0];
const clean=s=>String(s||'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();
let target=id && (document.getElementById(id)||[...document.querySelectorAll('[data-field-path]')]
  .find(e=>e.getAttribute('data-field-path')===id));
if(!target && unique_label){
  target=[...document.querySelectorAll('input,textarea,select,[role=combobox],legend')]
    .find(e=>e.getClientRects().length && clean(fieldQuestion(e)||e.textContent)===clean(label));
}
if(!target)return false;
const r=target.getBoundingClientRect();
if(r.bottom>0 && r.top<innerHeight && r.width && r.height)return false;
target.scrollIntoView({block:'center',behavior:'instant'});
return true;
""", field) is True


def attach_missing_documents(driver, state, paths, attempted, *, single=False):
    """Attach configured documents once without waiting for the planner to notice."""
    changed, messages = False, []
    if not state.get("requested_documents") or not driver.execute_script(
        "return Array.from(document.querySelectorAll('input[type=file]')).some(e=>!e.disabled);"
    ):
        return changed, messages
    for kind in state.get("requested_documents", []):
        path = Path(paths.get(kind) or "")
        if not path.is_file() or attachment_present(path, kind, state.get("attached_files", [])):
            continue
        key = (state.get("url", ""), kind, str(path.resolve()))
        if key in attempted:
            continue
        attempted.add(key)
        ok, message = execute_background_action(
            driver, {"action": "upload", "file": kind}, {"upload_paths": paths}
        )
        changed = changed or ok
        messages.append(f"{kind}: {message}")
        if single:
            break
    return changed, messages


def recover_missing_field(driver, state, relocation_preference, attempted):
    """Locate missing controls by live identity, using only an explicit saved answer."""
    from job_criteria import standing_answer_for

    fields = [
        f for f in state.get("fields", []) if f.get("required") and not f.get("value")
    ]
    focus_key = ("focused-missing-field", state.get("digest"))
    if focus_key in attempted:
        return None
    for field in fields:
        key = (state.get("digest"), field.get("id"), field.get("label"))
        if key in attempted:
            continue
        attempted.add(key)
        target = driver.execute_script(
            r"""
          const id=arguments[0],name=arguments[1];
          const clean=t=>String(t||'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();
          if(id){const e=document.getElementById(id)||Array.from(document.querySelectorAll('[data-field-path]')).find(e=>e.getAttribute('data-field-path')===id);if(e)return e;}
          const labels=Array.from(document.querySelectorAll('label,legend')).filter(e=>clean(e.textContent)===clean(name));
          if(labels.length!==1)return null;
          const label=labels[0];
          return label.control||label.closest('[data-field-path],fieldset,[role=radiogroup]')||label.parentElement;
        """,
            field.get("id") or "",
            field.get("label") or "",
        )
        if target is None:
            continue
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center',behavior:'instant'});", target
        )
        answer = None
        raw = str(relocation_preference or "").strip().casefold()
        if (
            relocation_preference is True
            or raw == "yes"
            or (raw.startswith("yes") and "anywhere" in raw)
        ):
            answer = "yes"
        elif (
            relocation_preference is False
            or raw == "no"
            or raw.startswith("not willing")
        ):
            answer = "no"
        is_relocation = bool(re.search(r"relocat", field.get("label", ""), re.I))
        if not is_relocation:
            answer = (standing_answer_for(field.get("label", "")) or "").casefold()
        if field.get("type") == "checkbox" and answer == "yes" and not re.search(
            r"\b(agree|accept|terms|consent|certify|attest|acknowledge|privacy)\b",
            field.get("label", ""), re.I,
        ):
            # A styled native checkbox may have a zero-sized box. Its
            # associated label is actionable only when it has no other action.
            checkbox_target = driver.execute_script(
                r"""
                const input=arguments[0];
                if(!input.matches('input[type=checkbox],[role=checkbox]')||input.matches(':disabled,[aria-disabled=true]'))return null;
                if(input.checked===true||input.getAttribute('aria-checked')==='true')return null;
                const normalize=text=>String(text||'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();
                const names=Array.from(input.labels||[]).map(label=>label.textContent);
                names.push(input.getAttribute('aria-label'));
                names.push((input.getAttribute('aria-labelledby')||'').split(/\s+/)
                    .map(id=>document.getElementById(id)?.textContent||'').join(' '));
                if(!names.some(name=>normalize(name)===normalize(arguments[1])))return null;
                const r=input.getBoundingClientRect(),style=getComputedStyle(input);
                if(r.width>0&&r.height>0&&style.opacity!=='0')return input;
                const labels=Array.from(input.labels||[]).filter(label=>
                    label.control===input && label.getClientRects().length &&
                    !label.querySelector('a,button,[role=button],[role=link]'));
                return labels.length===1 ? labels[0] : null;
                """,
                target,
                field["label"],
            )
            if checkbox_target is not None:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center',behavior:'instant'});",
                    checkbox_target,
                )
                if click_element(driver, checkbox_target) and driver.execute_script(
                    "const e=arguments[0]; return e.checked===true || e.getAttribute('aria-checked')==='true';",
                    target,
                ):
                    return {
                        "changed": True,
                        "label": field["label"],
                        "message": "Saved checkbox answer selected and verified",
                    }
        if answer in {"yes", "no"}:
            buttons = (
                driver.execute_script(
                    r"""
              return Array.from(arguments[0].querySelectorAll('button[aria-pressed]')).filter(e=>
                (e.getAttribute('data-option')||e.textContent).trim().toLowerCase()===arguments[1]);
            """,
                    target,
                    answer,
                )
                or []
            )
            if len(buttons) == 1 and click_element(driver, buttons[0]):
                if driver.execute_script(
                    "return arguments[0].getAttribute('aria-pressed')==='true';",
                    buttons[0],
                ):
                    return {
                        "changed": True,
                        "label": field["label"],
                        "message": "Saved answer selected and verified",
                    }
        attempted.add(focus_key)
        return {
            "changed": False,
            "label": field.get("label", ""),
            "message": "Located the exact missing field; reobserve it before continuing",
        }
    return None


class FormProgressMonitor:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.last_change = clock()
        self.digest = None
        self.same_turns = 0
        self.state = {}

    def update(self, state, new_turn=False):
        if state.get("digest") != self.digest:
            self.last_change = self.clock()
            self.same_turns = 0
            self.digest = state.get("digest")
        elif new_turn:
            self.same_turns += 1
        self.state = state

    def status(self):
        seconds = int(self.clock() - self.last_change)
        stalled = self.same_turns >= 2 or seconds >= 90
        return {
            "stalled": stalled,
            "seconds_without_progress": seconds,
            "unchanged_turns": self.same_turns,
            "filled": self.state.get("filled", 0),
            "required_missing": self.state.get("missing", []),
        }

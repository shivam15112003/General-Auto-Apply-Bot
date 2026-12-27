"""Commit complete dates and close their popup without changing other answers."""

from datetime import datetime
import time


_PROBE_JS = r"""
const visible=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return e.isConnected&&r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden';};
const label=e=>Array.from(e.labels||[]).map(l=>l.textContent).join(' ')||e.getAttribute('aria-label')||e.name||'';
const dateField=e=>e.tagName==='INPUT'&&!e.disabled&&visible(e)&&
  (e.type==='date'||/\bdate\b|mm\s*[/.-]\s*dd|yyyy/i.test([label(e),e.placeholder,e.getAttribute('aria-label')].join(' ')));
const roots=Array.from(document.querySelectorAll('.react-datepicker,.flatpickr-calendar.open,.pika-single:not(.is-hidden),[role=dialog] [role=grid],[role=dialog][aria-label*="calendar" i],[role=dialog][aria-label*="date picker" i]'))
  .filter(e=>visible(e)&&(e.closest('.react-datepicker-popper,.react-datepicker__portal,[role=dialog]')||['absolute','fixed'].includes(getComputedStyle(e).position)));
if(!roots.length)return null;
const inputs=Array.from(document.querySelectorAll('input')).filter(dateField);
for(const popup of roots){
  let owners=inputs.filter(e=>!popup.contains(e));
  const associated=owners.filter(e=>(e.getAttribute('aria-controls')||e.getAttribute('aria-owns')||'').split(/\s+/).some(id=>id&&(popup.id===id||popup.contains(document.getElementById(id)))));
  const focused=owners.filter(e=>e===document.activeElement||e.getAttribute('aria-expanded')==='true');
  if(associated.length)owners=associated;
  else if(focused.length)owners=focused;
  if(owners.length!==1)continue;
  const owner=owners[0];
  if(!owner.value.trim()||owner.getAttribute('aria-invalid')==='true'||owner.validity?.badInput||owner.validity?.valid===false)continue;
  return {popup,owner,key:owner.id||owner.name||label(owner),value:owner.value,label:label(owner)};
}
return null;
"""

_GUARD_JS = r"""
const popup=arguments[0],owner=arguments[1],token=arguments[2];
const values=()=>JSON.stringify(Array.from(document.querySelectorAll('input,textarea,select')).filter(e=>!popup.contains(e)&&!['hidden','file','password','submit','button'].includes(e.type)).map(e=>[e.id,e.name,e.type,e.value,e.checked]));
window.__jobTailorDatePopupGuard={popup,owner,token,value:owner.value,state:values(),values};
return true;
"""

_CHECK_JS = r"""
const g=window.__jobTailorDatePopupGuard;
if(!g||g.token!==arguments[0])return null;
const r=g.popup.getBoundingClientRect(),s=getComputedStyle(g.popup);
const visible=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);return e.isConnected&&r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden';};
const replacements=Array.from(document.querySelectorAll('.react-datepicker,.flatpickr-calendar.open,.pika-single:not(.is-hidden),[role=dialog] [role=grid],[role=dialog][aria-label*="calendar" i],[role=dialog][aria-label*="date picker" i]'))
  .some(e=>visible(e)&&(e.closest('.react-datepicker-popper,.react-datepicker__portal,[role=dialog]')||['absolute','fixed'].includes(getComputedStyle(e).position)));
const open=(g.popup.isConnected&&r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden')||replacements;
let owner=g.owner;
if(!owner.isConnected&&owner.id)owner=document.getElementById(owner.id);
return {closed:!open,preserved:!!owner?.isConnected&&owner.value===g.value&&g.values()===g.state};
"""

_OUTSIDE_JS = r"""
const g=window.__jobTailorDatePopupGuard;
if(!g||g.token!==arguments[0])return null;
const scope=g.owner.closest('dialog,[role=dialog],[aria-modal=true]')||document.body;
const safe=e=>e&&scope.contains(e)&&!g.popup.contains(e)&&!e.closest('.react-datepicker,.react-datepicker-popper,.flatpickr-calendar,.pika-single,[role=grid],a,button,input,textarea,select,label,[role=button],[role=tab],[role=option],[role=checkbox],[onclick]');
for(const heading of scope.querySelectorAll('h1,h2,h3,legend')){
  if(!safe(heading))continue;
  const r=heading.getBoundingClientRect(),x=r.left+r.width/2,y=r.top+r.height/2;
  const hit=document.elementFromPoint(x,y);
  if(x>0&&y>0&&x<innerWidth&&y<innerHeight&&(hit===heading||heading.contains(hit)))return {x,y};
}
for(const [x,y] of [[8,8],[innerWidth-8,8],[8,innerHeight/2],[innerWidth-8,innerHeight/2]]){
  const e=document.elementFromPoint(x,y);
  if(safe(e)&&e.matches('body,main,section,article,div'))return {x,y};
}
return null;
"""


def _complete_date(value):
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def commit_date_field(driver, target, value):
    """Return None for unrelated controls, otherwise report a verified date commit."""
    kind = driver.execute_script(r"""
      const e=arguments[0];
      if(e.tagName!=='INPUT')return '';
      if(e.type==='date')return 'iso';
      if(e.type==='text' && (e.matches('.ashby-application-form-input-date')
          || /^pick (?:a )?date\.{0,3}$/i.test(e.placeholder.trim())
          || /^mm\s*\/\s*dd\s*\/\s*yyyy$/i.test(e.placeholder.trim())))return 'us';
      return '';
    """, target)
    if not kind:
        return None
    parsed = _complete_date(value)
    if parsed is None:
        return False, "This date picker requires a known day, month, and year; enter YYYY-MM-DD or leave it for review."
    expected = parsed.isoformat() if kind == "iso" else parsed.strftime("%m/%d/%Y")
    current = driver.execute_script("""
      const e=arguments[0];
      return e!==document.activeElement && e.validity.valid && e.getAttribute('aria-invalid')!=='true' ? e.value : '';
    """, target)
    if _complete_date(current) == parsed:
        return True, "Date already committed"
    if kind == "iso":
        driver.execute_script("""
          const e=arguments[0];
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(e,arguments[1]);
          e.dispatchEvent(new Event('input',{bubbles:true}));
          e.dispatchEvent(new Event('change',{bubbles:true}));
        """, target, expected)
    else:
        from external_form_controls import fill_element

        if not fill_element(driver, target, expected):
            return False, "Could not enter the complete date in the intended input."
        popup = recover_committed_date_picker(driver, set())
        if popup.get("blocked") or (popup.get("reason") and not popup.get("changed")):
            return False, popup["reason"]
    committed = driver.execute_script("""
      const e=arguments[0];
      if(e===document.activeElement)e.blur();
      return e.isConnected && e.validity.valid && e.getAttribute('aria-invalid')!=='true' ? e.value : '';
    """, target)
    if _complete_date(committed) != parsed:
        return False, "The date did not persist after the picker closed."
    return True, f"Committed date verified: {parsed.isoformat()}"


def recover_committed_date_picker(driver, attempted):
    probe = driver.execute_script(_PROBE_JS)
    if not isinstance(probe, dict):
        attempted.difference_update(key for key in list(attempted)
                                    if isinstance(key, tuple) and key and key[0] == 'date-popup-close')
        return {'changed': False}
    key = ('date-popup-close', driver.current_url, probe['key'], probe['value'])
    count = sum((*key, index) in attempted for index in (1, 2))
    if count >= 2:
        return {'changed': False, 'blocked': True,
                'reason': 'The committed date calendar remains open after two browser-only recovery attempts; preserve the form for review.'}
    attempted.add((*key, count + 1))
    token = str(time.time_ns())
    driver.execute_script(_GUARD_JS, probe['popup'], probe['owner'], token)

    def checked():
        result = driver.execute_script(_CHECK_JS, token)
        return result if isinstance(result, dict) else {}

    def wait_closed():
        deadline = time.monotonic() + .6
        while time.monotonic() < deadline:
            state = checked()
            if state.get('closed'):
                return bool(state.get('preserved'))
            time.sleep(.05)
        return False

    def success(reason):
        attempted.difference_update((*key, index) for index in (1, 2))
        return {'changed': True, 'reason': reason}

    try:
        from external_agent_controller import execute_browser_key

        driver.execute_script('arguments[0].focus({preventScroll:true});', probe['owner'])
        execute_browser_key(driver, {'key': 'Escape'})
        if wait_closed():
            return success('Committed date calendar closed; all form values preserved.')
        state = checked()
        if state.get('closed') or state.get('preserved') is False:
            return {'changed': True, 'blocked': True,
                    'reason': 'Calendar recovery changed form state unexpectedly; recheck the saved answers before continuing.'}
        point = driver.execute_script(_OUTSIDE_JS, token)
        if isinstance(point, dict) and 'x' in point and 'y' in point:
            params = {**point, 'button': 'left', 'clickCount': 1}
            driver.execute_cdp_cmd('Input.dispatchMouseEvent', {'type': 'mousePressed', **params})
            driver.execute_cdp_cmd('Input.dispatchMouseEvent', {'type': 'mouseReleased', **params})
            if wait_closed():
                return success('Committed date calendar closed with a safe outside click; all form values preserved.')
        return {'changed': False, 'reason': 'Committed calendar still covers the form; handle that popup before any other field.'}
    finally:
        driver.execute_script('if(window.__jobTailorDatePopupGuard?.token===arguments[0])delete window.__jobTailorDatePopupGuard;', token)

"""Read only the Gemini response belonging to the acknowledged new prompt."""

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit


SNAPSHOT_JS = r"""
const cache=window.__jobTailorGeminiReplyIds ||= {next:0,ids:new WeakMap()};
let nodes=[];
for(const selector of ['model-response','[data-message-author-role="model"]',
  '.conversation-container .model-response-text','.response-container']) {
  nodes=Array.from(document.querySelectorAll(selector));if(nodes.length)break;
}
let queries=0;
for(const selector of ['user-query','[data-message-author-role="user"]','[data-test-id="user-message"]']) {
  queries=document.querySelectorAll(selector).length;if(queries)break;
}
return {document:performance.timeOrigin,url:location.href,queries,
  responses:nodes.map(el=>{
    if(!cache.ids.has(el))cache.ids.set(el,++cache.next);
    const content=el.querySelector('message-content,.markdown-main-panel')||el;
    const blocks=Array.from(content.querySelectorAll('pre code,pre,code-block code,.code-block code'));
    const code=blocks.at(-1)?.textContent?.trim()||'';
    const text=/^[\[{]/.test(code)?code:(content.innerText||'').trim();
    return {id:cache.ids.get(el),text};
  })};
"""


class GeminiReplyTimeout(RuntimeError):
    pass


def snapshot(driver):
    state = driver.execute_script(SNAPSHOT_JS)
    if not isinstance(state, dict) or not isinstance(state.get('responses'), list):
        raise RuntimeError('Gemini response inventory is unavailable')
    return state


def fresh_text(baseline, current):
    before_url, now_url = urlsplit(baseline.get('url', '')), urlsplit(current.get('url', ''))
    new_chat = (before_url.netloc == now_url.netloc and before_url.path.rstrip('/') == '/app'
                and now_url.path.startswith('/app/'))
    if current.get('document') != baseline.get('document') or (current.get('url') != baseline.get('url') and not new_chat):
        raise RuntimeError('Gemini document changed while awaiting its response')
    if current.get('queries', 0) <= baseline.get('queries', 0):
        return ''
    nodes = current['responses']
    if not nodes:
        return ''
    latest = nodes[-1]
    text = str(latest.get('text') or '').strip()
    if text.lower() in ('gemini said', 'gemini said:', 'thinking', 'searching the web'):
        return ''
    previous = baseline['responses']
    by_id = {node['id']: node.get('text', '') for node in previous}
    if latest['id'] in by_id:
        return text if text != by_id[latest['id']] else ''
    # A rerendered old answer is not the new reply. Identical new replies are
    # valid when the conversation has appended another response container.
    if len(nodes) <= len(previous) and text in by_id.values():
        return ''
    return text


def complete_json(text):
    text = re.sub(r'^\s*Gemini said:?\s*', '', text, flags=re.I)
    text = re.sub(r'^\s*JSON\s*\n', '', text, flags=re.I)
    text = re.sub(r'^\s*BEGIN_JSON\s*', '', text, flags=re.I)
    text = re.sub(r'\s*END_JSON\s*$', '', text, flags=re.I)
    cleaned = re.sub(r'^\s*(?:Gemini said:?\s*)?```(?:json)?\s*', '', text, flags=re.I)
    cleaned = re.sub(r'\s*```\s*$', '', cleaned).strip()
    try:
        from json_syntax import quote_object_keys
        return isinstance(json.loads(quote_object_keys(cleaned)), (dict, list))
    except (ValueError, TypeError):
        return False


def requires_json(prompt):
    # A prohibition such as "plain text, no JSON" is not a JSON contract.
    positive = re.sub(r"\b(?:no|not|without)\s+json\b|\b(?:do not|don't|never)\s+(?:return|use|output)\s+json\b",
                      '', prompt, flags=re.I)
    return bool(re.search(r'\bjson\b', positive, re.I))


def _save_diagnostic(driver, folder, state, reason):
    if folder is None:
        return
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stem = str(time.time_ns())
    (folder / f'{stem}.json').write_text(json.dumps({'reason': reason, 'state': state}, indent=2), encoding='utf-8')
    try:
        (folder / f'{stem}.png').write_bytes(driver.get_screenshot_as_png())
    except Exception:
        pass


def wait_for_response(driver, baseline, *, prompt='', timeout=100, is_generating=lambda: False,
                      failure_reason=lambda text: '', log=print, diagnostic_dir=None,
                      clock=time.monotonic, sleep=time.sleep, idle_timeout=None,
                      response_validator=None):
    try:
        idle_timeout = max(15.0, float(idle_timeout if idle_timeout is not None else os.environ.get('AUTO_APPLY_GEMINI_IDLE_SECONDS', '60')))
    except (TypeError, ValueError):
        idle_timeout = 60.0
    start = clock()
    changed, heartbeat, last = start, start, ''
    state = baseline
    wants_json = response_validator is not None or requires_json(prompt)
    valid_response = response_validator if response_validator is not None else complete_json
    while clock() - start < timeout:
        state = snapshot(driver)
        text = fresh_text(baseline, state)
        if text != last:
            last, changed = text, clock()
        stable = clock() - changed
        if text and stable >= 2:
            failure = failure_reason(text)
            accepted = valid_response(text) and (response_validator is None or not is_generating())
            if accepted or failure or (not wants_json and stable >= 3 and not is_generating()):
                if diagnostic_dir is not None:
                    folder = Path(diagnostic_dir)
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / f'{time.time_ns()}.response.txt').write_text(text, encoding='utf-8')
                return text
            if wants_json and stable >= 5 and not is_generating():
                _save_diagnostic(driver, diagnostic_dir, state, 'invalid_json_response')
                raise GeminiReplyTimeout('Gemini finished without parseable JSON; reload required')
        if stable >= idle_timeout:
            _save_diagnostic(driver, diagnostic_dir, state, 'response_no_progress')
            raise GeminiReplyTimeout(f'Gemini reply made no progress for {idle_timeout:g}s; reload required')
        if clock() - heartbeat >= 15:
            phase = 'receiving reply' if text else 'waiting for new response'
            log(f'[gemini-response] {phase}; elapsed={int(clock()-start)}s chars={len(text)} complete_json={valid_response(text)}')
            heartbeat = clock()
        sleep(.25)
    _save_diagnostic(driver, diagnostic_dir, state, 'new_response_timeout')
    raise GeminiReplyTimeout(f'No complete new Gemini response within {timeout:g}s; diagnostic saved')

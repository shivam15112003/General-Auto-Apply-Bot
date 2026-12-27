"""Question-scoped identity for repeated radio and checkbox labels."""

import re


def named_navigation_candidates(description, refs):
    text = str(description or '').strip()
    match = re.fullmatch(
        r"(?:(?:click|open|select)(?:\s+on)?\s+(?:the\s+)?)?"
        r"(.+?)\s+(button|link|tab)"
        r"(?:\s+(?:at\s+(?:the\s+)?(?:top|bottom)(?:\s+of\s+(?:the\s+)?(?:page|job posting))?"
        r"|to\s+open\s+(?:the\s+)?(?:job\s+)?application\s+form"
        r"|next\s+to\s+(?:the\s+)?Overview\s+tab))?",
        text, re.I,
    )
    if not match:
        return []
    normalize = lambda value: re.sub(r'[^a-z0-9]+', ' ', str(value).lower()).strip()
    name, role = normalize(match[1].strip('"\'')), match[2].lower()
    return [(ref, target) for ref, target in refs.items()
            if target.get('role') == role and normalize(target.get('name', '')) == name]


CHOICE_METADATA_JS = r"""function(){
 const e=this, clean=t=>String(t||'').replace(/\s+/g,' ').trim();
 const option=clean(e.labels?.[0]?.textContent||e.getAttribute('aria-label')||e.textContent);
 if(e.type==='radio'&&e.name==='communicationConsent'&&e.closest('[data-field-path]')?.querySelector('input[type=tel]')){
   const answer=option.match(/^(Yes|No)\b/i);
   if(answer)return {option_name:answer[1],group_name:'Text message consent'};
 }
 let question='';
 for(let p=e.parentElement,n=0;p&&n<7&&p.tagName!=='BODY';p=p.parentElement,n++){
   const labelled=clean((p.getAttribute('aria-labelledby')||'').split(/\s+/).map(id=>document.getElementById(id)?.textContent||'').join(' '));
   const heading=Array.from(p.children).find(x=>['LEGEND','LABEL'].includes(x.tagName)&&!x.contains(e)&&!x.querySelector('input'));
   const choices=Array.from(p.querySelectorAll('input[type=radio],input[type=checkbox]'));
   if(!choices.includes(e))continue;
   if(choices.some(x=>x.type!==e.type||(e.type==='radio'&&x.name!==e.name)))break;
   question=labelled||clean(p.getAttribute('aria-label'))||clean(heading?.textContent);
   if(!question&&choices.length>1){
     question=clean(Array.from(p.children).filter(x=>!x.querySelector('input')&&!x.matches('input,label,svg')).map(x=>x.textContent).join(' '));
   }
   if(question&&question!==option)break;
 }
 return {option_name:option,group_name:question};
}"""


def scoped_choice_candidates(description, refs, roles):
    """Resolve an exact option with enough context to identify its question."""
    text = str(description or '').lower()
    choice = re.search(r'\b(yes|no|unsure)\b', text)
    plain = re.sub(r'[^a-z0-9]+', ' ', text).strip()
    named_toggle = re.fullmatch(r'(?:check|uncheck|deselect) (?:the )?(.+?) checkbox', plain)
    if named_toggle:
        exact = [(ref, target) for ref, target in refs.items()
                 if 'checkbox' in roles and target.get('role') == 'checkbox' and not target.get('invalid_reason')
                 and re.sub(r'[^a-z0-9]+', ' ', str(target.get('option_name') or '').lower()).strip() == named_toggle[1]]
        return exact if len(exact) == 1 else []
    plain = re.sub(r'^(?:click(?: on)?|select|check|uncheck|deselect) (?:the )?', '', plain)
    bare = re.fullmatch(r'(.+?)(?: location)? (checkbox|radio(?: button)?)', plain)
    if bare and bare[1] not in {"yes", "no", "unsure", "other"}:
        role = 'checkbox' if bare[2] == 'checkbox' else 'radio'
        if role in roles:
            return [
                (ref, target) for ref, target in refs.items()
                if target.get('role') == role
                and re.sub(r'[^a-z0-9]+', ' ', str(target.get('option_name') or '').lower()).strip() == bare[1]
            ]
    stop = set('yes no unsure radio button checkbox option click select check uncheck deselect under for the a an of to in is are do does your you and or it this that with'.split())
    def words(value):
        return {word.rstrip('s') for word in re.findall(r'[a-z0-9]+', str(value).lower()) if word not in stop}
    context = words(text)
    scored = []
    for ref, target in refs.items():
        if target.get('role') not in roles or target.get('role') not in ('radio', 'checkbox', 'button') or target.get('invalid_reason'):
            continue
        option = str(target.get('option_name') or '').strip().lower()
        question = target.get('group_name') or ''
        if target.get('role') == 'button':
            scoped = re.match(r'^(yes|no)\s+button\s+for\s+(.+)', str(target.get('name') or ''), re.I)
            if not scoped:
                continue
            option, question = scoped.group(1).lower(), scoped.group(2)
        if not question:
            continue
        if choice:
            if not re.match(r'^'+choice.group(1)+r'\b', option):
                continue
        else:
            exact_option = re.sub(r'[^a-z0-9]+', ' ', option).strip()
            if not exact_option or not re.match(r'^'+re.escape(exact_option)+r'\s+(?:checkbox|radio(?: button)?|option)\b', plain):
                continue
        overlap = (context if choice else context - words(option)) & words(question)
        if len(overlap) >= 2:
            scored.append((len(overlap), ref, target))
    scored.sort(key=lambda item:item[0], reverse=True)
    if scored and (len(scored)==1 or scored[0][0]>scored[1][0]):
        return [(scored[0][1],scored[0][2])]
    return []

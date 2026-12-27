"""Restore a reviewed draft only to the same job and applicant."""

from urllib.parse import urlsplit,parse_qsl,urlencode
import re
from external_form_controls import fill_element, select_option, click_element


def _job_key(url):
    parts=urlsplit(url)
    path=parts.path.rstrip('/')
    if path.endswith('/application'):
        path=path[:-12]
    if parts.hostname in ('job-boards.greenhouse.io', 'boards.greenhouse.io'):
        posting = re.fullmatch(r'/([a-zA-Z0-9_-]+)/jobs/(\d+)', path)
        if posting:
            return parts.scheme, parts.netloc, posting[1].lower(), posting[2]
        if path == '/embed/job_app':
            params = parse_qsl(parts.query, keep_blank_values=True)
            boards = [value for key, value in params if key == 'for']
            tokens = [value for key, value in params if key == 'token']
            if (len(boards) == len(tokens) == 1
                    and re.fullmatch(r'[a-zA-Z0-9_-]+', boards[0])
                    and re.fullmatch(r'\d+', tokens[0])):
                return parts.scheme, parts.netloc, boards[0].lower(), tokens[0]
    query=[(key,value) for key,value in parse_qsl(parts.query,keep_blank_values=True)
           if not key.lower().startswith('utm_') and key.lower() not in ('gh_src','source','referrer','lever-source','lever-origin')]
    return parts.scheme,parts.netloc,path,urlencode(sorted(query))


def validate_draft(audit, expected_url, expected_email):
    saved_url=audit.get('url') or audit.get('form_progress',{}).get('url','')
    target=urlsplit(saved_url)
    if target.scheme not in ('https','http') or not target.netloc or target.username or target.password or _job_key(saved_url)!=_job_key(expected_url):
        raise ValueError('Draft does not belong to this job URL')
    fields=audit.get('form_progress',{}).get('fields') or audit.get('fields') or []
    emails=[str(r.get('value','')).strip().lower() for r in fields if 'email' in str(r.get('label','')).lower() and r.get('value')]
    if not emails or any(value!=expected_email.lower() for value in emails):
        raise ValueError('Draft applicant email does not match')
    return fields


def restore_draft(driver, audit, expected_url, expected_email, log=print, *, native_choices=False):
    fields=validate_draft(audit,expected_url,expected_email)
    if _job_key(driver.current_url)!=_job_key(expected_url):
        raise ValueError('Current browser is on another job URL')
    restored=0
    for row in fields:
        value=row.get('value')
        if not isinstance(value,str) or not value.strip():
            continue
        target=driver.execute_script(r"""
          const row=arguments[0],norm=s=>String(s||'').replace(/\s+/g,' ').trim().toLowerCase();
          const label=e=>{
            if(e.labels?.length)return e.labels[0].textContent;
            for(let p=e.parentElement,n=0;p&&n<4&&p.tagName!=='BODY';p=p.parentElement,n++){
              const labels=Array.from(p.children).filter(x=>x.tagName==='LABEL'||x.tagName==='LEGEND');
              if(labels.length===1)return labels[0].textContent;
            }return e.getAttribute('aria-label')||'';
          };
          const controls=Array.from(document.querySelectorAll('input,textarea,select')).filter(e=>
            !e.disabled&&!['password','hidden','file','checkbox','radio','submit','button'].includes(e.type)&&e.getClientRects().length);
          const exact=controls.filter(e=>row.id&&(e.id===row.id||e.name===row.id));
          if(exact.length===1)return {element:exact[0],kind:'field'};
          const named=controls.filter(e=>{
            let name=label(e);
            if(e.tagName==='SELECT'){
              const hint=(e.options[0]?.textContent||'').replace(/\.+$/,'').trim();
              if(/^(month|year)$/i.test(hint)&&!new RegExp(hint,'i').test(name))name+=' '+hint;
            }return norm(name)===norm(row.label);
          });
          if(named.length===1)return {element:named[0],kind:'field'};
          const groups=Array.from(document.querySelectorAll('[data-field-path],fieldset,[role=radiogroup]')).filter(g=>{
            const text=g.querySelector(':scope > label,:scope > legend')?.textContent||'';
            return norm(text)===norm(row.label);
          });
          if(groups.length===1){
            const buttons=Array.from(groups[0].querySelectorAll('button[aria-pressed]')).filter(b=>norm(b.textContent)===norm(row.value));
            if(buttons.length===1)return {element:buttons[0],kind:'choice'};
          }return null;
        """,row)
        if not target:
            continue
        element=target['element']
        driver.execute_script("arguments[0].scrollIntoView({block:'center',behavior:'instant'})",element)
        if target['kind']=='choice':
            if native_choices and element.get_attribute('aria-pressed')!='true':
                driver.execute_script('arguments[0].click()',element)
            ok=element.get_attribute('aria-pressed')=='true' or click_element(driver,element)
            ok=bool(ok and element.get_attribute('aria-pressed')=='true')
        elif element.tag_name.lower()=='select' or element.get_attribute('role')=='combobox':
            ok,_=select_option(driver,element,value,timeout=6)
        else:
            ok=fill_element(driver,element,value)
        if ok:
            restored+=1
        else:
            log('[draft] One control could not be restored; agent will reobserve it')
    log(f'[draft] Restored {restored} verified values; attachments and final submission are not replayed')
    return restored

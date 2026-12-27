"""Apply explicit current-status flags only to the matching source record."""

def set_current_record_flags(driver, facts, *, single=False):
    profile=facts.get('_current_records') or {}
    rules=[]
    if profile.get('currently_enrolled') is True and profile.get('current_university'):
        rules.append({'kind':'education','identity':[profile['current_university']],
                      'pattern':r'still student|currently (?:enrolled|attending|studying)|current student|i (?:currently )?attend'})
    if profile.get('currently_employed') is True and profile.get('current_employer'):
        rules.append({'kind':'employment','identity':[profile['current_employer']],
                      'alternatives':[v for v in (profile.get('current_department'),profile.get('current_job_title')) if v],
                      'pattern':r'still working|currently (?:working|employed|work here)|current (?:job|position|role)|i (?:currently )?work here'})
    changed=[]
    for rule in rules:
        controls=driver.execute_script(r"""
          const rule=arguments[0],clean=s=>String(s||'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();
          const pattern=new RegExp(rule.pattern,'i');
          return Array.from(document.querySelectorAll('input[type=checkbox],[role=checkbox]')).filter(e=>{
            if(e.disabled||!e.getClientRects().length)return false;
            const label=Array.from(e.labels||[]).map(l=>l.textContent).join(' ')||e.getAttribute('aria-label')||e.textContent;
            if(!pattern.test(label))return false;
            for(let p=e.parentElement,n=0;p&&n<8&&p.tagName!=='BODY';p=p.parentElement,n++){
              const toggles=Array.from(p.querySelectorAll('input[type=checkbox],[role=checkbox]')).filter(x=>{
                const l=Array.from(x.labels||[]).map(l=>l.textContent).join(' ')||x.getAttribute('aria-label')||x.textContent;
                return pattern.test(l);
              });
              if(toggles.length>1)return false;
              const copy=p.cloneNode(true);
              copy.querySelectorAll('select,[role=listbox],[role=option]').forEach(e=>e.remove());
              const values=Array.from(p.querySelectorAll('input,select,textarea')).map(x=>x.tagName==='SELECT'?Array.from(x.selectedOptions).map(o=>o.textContent).join(' '):x.value).join(' ');
              const walker=document.createTreeWalker(copy,NodeFilter.SHOW_TEXT),chunks=[];
              while(walker.nextNode())chunks.push(walker.currentNode.textContent);
              const text=clean(chunks.join(' ')+' '+values),has=v=>(' '+text+' ').includes(' '+clean(v)+' ');
              if(rule.identity.every(has)&&(!rule.alternatives?.length||rule.alternatives.some(has)))return true;
            }
            return false;
          });
        """,rule) or []
        for control in controls:
            if driver.execute_script("return arguments[0].checked===true||arguments[0].getAttribute('aria-checked')==='true'",control):
                continue
            driver.execute_script('arguments[0].click()',control)
            if driver.execute_script("return arguments[0].checked===true||arguments[0].getAttribute('aria-checked')==='true'",control):
                changed.append(rule['kind']+' current-status checkbox')
                if single:
                    return changed
    return changed

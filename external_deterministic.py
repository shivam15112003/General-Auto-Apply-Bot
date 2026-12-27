"""Source-backed first pass for external forms; ambiguous fields stay with Gemini."""

import re
from pathlib import Path
from urllib.parse import urlsplit

from education_consistency import (
    MONTHS, completed_degree_answer, current_degree_status_answer, degree_level,
    is_school_label,
)
from external_form_controls import (
    FIELD_QUESTION_JS,
    _CLOSED_COMBOBOX_VALUE_JS,
    _COMBOBOX_VALUE_OWNER_JS,
    _URL_FIELD_JS,
    _WORKDAY_SELECTED_VALUE_JS,
    canonical_form_url,
    click_element,
    fill_element,
    matches_focused_field,
    numeric_input_value,
    is_final_apply_control,
    select_option,
    progress_state,
    recover_missing_field,
)


def norm(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def unconfirmed_visa_eligibility(question, facts):
    label = norm(question)
    expected = facts.get(label)
    return (
        bool(re.search(r"\beligible for\b.*\b(?:tn|h 1b1|e 3|f 1 ead)\b", label))
        and not isinstance(expected, bool)
        and norm(expected) not in ("yes", "no", "n a", "not applicable")
    )


def preferred_sponsorship_option(question, options, facts):
    label = norm(question)
    future = facts.get("future sponsorship required")
    if norm(future) not in {"yes", "true"} or not re.match(
        r"^(?:(?:are|will) you (?:be )?(?:legally )?|do you have (?:the )?)(?:authoriz|eligib|permission|right)",
        label,
    ) or not re.search(r"\bwork\b", label) or re.search(r"\bwithout\b|\bsponsor", label):
        return None
    from job_criteria import standing_answer_for

    authorized = facts.get(label, facts.get("authorized to work in us", standing_answer_for(label)))
    if norm(authorized) not in {"yes", "true"}:
        return None
    matches = {option for option in options if re.match(r"^yes\b", norm(option))
               and re.search(r"\bsponsor", norm(option)) and re.search(r"\bfuture\b", norm(option))
               and re.search(r"\b(?:need|require)\b", norm(option))
               and not re.search(r"\b(?:not|without|never)\b", norm(option))}
    return next(iter(matches)) if len(matches) == 1 else None


def saved_boolean_choice_issue(action, target, facts, choices=()):
    name = target.get("name", "")
    scoped = re.match(r"^(yes|no)\s+(?:button|radio)\s+for\s+(.+)", name, re.I)
    question = target.get("group_name") or (
        scoped.group(2) if scoped else name if target.get("role") == "combobox" else ""
    )
    actual = (
        action.get("text")
        or target.get("option_name")
        or (scoped.group(1) if scoped else "")
    )
    expected = desired_value({"label": question}, facts, []) if question else None
    preferred = preferred_sponsorship_option(question, choices, facts)
    if preferred and actual and norm(actual) != norm(preferred):
        return "Select the available answer that confirms authorization and future sponsorship."
    if unconfirmed_visa_eligibility(question, facts):
        return "This specific visa eligibility question needs a confirmed applicant answer."
    if isinstance(expected, bool):
        expected = "Yes" if expected else "No"
    if (
        norm(expected) in ("yes", "no")
        and norm(actual) in ("yes", "no")
        and norm(actual) != norm(expected)
    ):
        return "Choice conflicts with the explicit saved answer; keep the source-backed answer for this exact question."
    return ""


def source_facts(data, resume_path="", cover_path=""):
    facts = {}
    facts["_current_records"] = {
        key: (data.get("profile") or {}).get(key)
        for key in (
            "currently_enrolled",
            "current_university",
            "currently_employed",
            "current_employer",
            "current_department",
            "current_job_title",
        )
    }
    for section in ("profile", "answers"):
        for key, value in (data.get(section) or {}).items():
            if (
                isinstance(value, (str, int, float, bool))
                and value != ""
                and not re.search(
                    r"password|secret|token|verification|\botp\b", key, re.I
                )
            ):
                facts[norm(key)] = value
    sponsorship = (data.get("work_authorization") or {}).get("future_sponsorship_required")
    if isinstance(sponsorship, bool):
        facts["future sponsorship required"] = sponsorship
    if (data.get('profile') or {}).get('email'):
        facts['email'] = str(data['profile']['email']).strip()
        facts['email address'] = facts['email']
    facts["relocation"] = (data.get("answers") or {}).get(
        "willing_to_relocate", (data.get("preferences") or {}).get("relocation")
    )
    aliases = {
        "first name": ("first name", "given name"),
        "last name": ("last name", "surname", "family name"),
        "email": ("email", "email address"),
        "phone": (
            "phone",
            "phone number",
            "mobile phone",
            "mobile number",
            "mobile phone number",
        ),
        "linkedin url": ("linkedin", "linkedin profile", "linkedin profile url"),
        "github url": ("github", "github profile", "github profile url"),
        "portfolio url": (
            "portfolio",
            "portfolio website",
            "website",
            "personal website",
        ),
        "country": ("country", "country region"),
        "city": ("city", "current city"),
        "address line 1": ("address line 1", "street address", "address"),
        "address line 2": ("address line 2", "apartment suite"),
        "state": ("state", "state province"),
        "zip code": ("zip code", "postal code", "zip postal code"),
    }
    for key, labels in aliases.items():
        value = next((facts[name] for name in (key, *labels) if name in facts), None)
        if value is not None:
            for label in labels:
                facts[label] = value
    full_name = facts.get("full name") or facts.get("name")
    if full_name:
        facts.setdefault("full name", full_name)
        facts.setdefault("name", full_name)
        facts.setdefault("legal name", full_name)
        facts.setdefault("full legal name", full_name)
        parts = str(full_name).split(maxsplit=1)
        if len(parts) == 2:
            facts.setdefault("first name", parts[0])
            facts.setdefault("last name", parts[1])
    if facts.get("city") and facts.get("state"):
        city_state = str(facts["city"]) + ", " + str(facts["state"])
        for label in (
            "location city",
            "city and state",
            "location city and state of residence",
        ):
            facts[label] = city_state
        facts.setdefault("location", facts.get("current location") or city_state)
    elif facts.get("current location"):
        facts.setdefault("location", facts["current location"])
    for path, kind in ((resume_path, "resume"), (cover_path, "cover")):
        if not path or not Path(path).is_file():
            continue
        try:
            from PyPDF2 import PdfReader

            text = "\n".join(
                page.extract_text() or "" for page in PdfReader(path).pages
            )
            if kind == "cover":
                facts["cover letter"] = text.strip()
            else:
                for label, heading, ending in (
                    ("summary", "SUMMARY", "EDUCATION|EXPERIENCE|SKILLS"),
                    (
                        "skills",
                        "TECHNICAL SKILLS(?: AND CERTIFICATIONS)?",
                        "ACADEMIC PROJECTS|PROJECTS|EXPERIENCE",
                    ),
                ):
                    match = re.search(
                        r"(?ims)^\s*"
                        + heading
                        + r"\s*$\s*(.*?)(?=^\s*(?:"
                        + ending
                        + r")\b|\Z)",
                        text,
                    )
                    if match:
                        facts[label] = match.group(1).strip()
        except Exception:
            pass
    # Standing answers fill only the gaps: a value saved in applicant.json
    # always wins over the generic default.
    try:
        from job_criteria import apply_standing_answers

        apply_standing_answers(facts)
    except Exception:
        pass
    return facts


FIELDS_JS = FIELD_QUESTION_JS + _CLOSED_COMBOBOX_VALUE_JS + _URL_FIELD_JS + _COMBOBOX_VALUE_OWNER_JS + _WORKDAY_SELECTED_VALUE_JS + r"""
const entries=Array.from(document.querySelectorAll('.ashby-application-form-input-education-entry,[data-education-index]'));
function label(e){
 let name=fieldQuestion(e);
 if(!name)for(let p=e.parentElement,i=0;p&&i<4&&p.tagName!=='BODY';p=p.parentElement,i++){
   const labels=Array.from(p.children).filter(n=>n.tagName==='LABEL'||n.tagName==='LEGEND');
   if(labels.length===1){name=labels[0].textContent;break;}
 }
 if(e.tagName==='SELECT'){
   const hint=(e.options[0]?.textContent||'').replace(/\.+$/,'').trim();
   if(/^(month|year)$/i.test(hint)&&!new RegExp(hint,'i').test(name))name+=' '+hint;
 }
 return name.replace(/\s+/g,' ').trim();
}
return Array.from(document.querySelectorAll('input,textarea,select,[role=combobox][aria-required="true"]')).filter(e=>
 !e.disabled&&!e.readOnly&&!['password','hidden','file','checkbox','radio','submit','button','search'].includes(e.type)&&
 e.getAttribute('aria-disabled')!=='true'&&!e.querySelector('input,select,textarea')&&
 e.getClientRects().length&&!e.closest('[role=listbox],[role=menu]')).map(e=>{
 const entry=e.closest('.ashby-application-form-input-education-entry,[data-education-index]');
 const ongoing=entry&&Array.from(entry.querySelectorAll('input[type=checkbox],[role=checkbox]')).some(c=>
   /still student|currently enrolled|currently attending|current student/i.test(Array.from(c.labels||[]).map(l=>l.textContent).join(' ')||c.getAttribute('aria-label')||c.textContent)&&
   (c.checked===true||c.getAttribute('aria-checked')==='true'));
 const selected=e.tagName==='SELECT'?Array.from(e.selectedOptions).filter(o=>o.value).map(o=>o.textContent.trim()).join('; '):
   e.getAttribute('role')==='combobox'?comboboxValueOwner(e)?.querySelector('[class*="single-value"],[class*="singleValue"]')?.textContent:'';
 const chosenLocation=e.matches('input[data-qa="location-input"]') && e.parentElement.querySelector('input[name="selectedLocation"]');
 const workdaySelection=workdaySelectedValue(e);
 return {el:e,label:label(e),value:workdaySelection??(chosenLocation&&!chosenLocation.value?'':selected||closedChoiceText(e)||e.value||''),expanded:e.getAttribute('aria-expanded'),id:e.id||e.name||'',role:chosenLocation||workdaySelection!==null?'combobox':e.getAttribute('role')||'',
   url:isUrlField(e),required:e.required||e.getAttribute('aria-required')==='true',
   context:isUrlField(e)?urlFieldContext(e):'',
   tag:e.tagName,input_type:e.type,ongoing:!!ongoing,education:!!e.closest('[data-field-path*="education" i]')||!!entry,
   education_index:entry?Math.max(0,entries.indexOf(entry)):0};
});
"""


def desired_value(field, facts, records):
    label = re.sub(r" (?:optional|required)$", "", norm(field["label"]))
    label = re.sub(r"^(?:please )?(?:provide|enter) (?:your )?", "", label)
    label = re.sub(r"^your ", "", label)
    if re.fullmatch(
        r"(?:when (?:is the earliest you can|can you) start full time"
        r"|(?:what is your )?earliest full time start(?: date)?)", label
    ) and facts.get("earliest full time start"):
        return facts["earliest full time start"]
    if re.fullmatch(r"(?:what is your )?(?:gpa|grade point average)", label):
        index = field.get("education_index", 0)
        value = (records[index].get("gpa") if index < len(records) else None) if field.get("education") else facts.get("gpa")
        return numeric_input_value(value, gpa=True) if value and field.get("input_type") == "number" else value
    if re.fullmatch(r"(?:what is your )?(?:(?:anticipated|ancitipated|expected|estimated|projected) )?graduation (?:season|term)(?: and year)?", label):
        if field.get("education"):
            return None
        month, year = facts.get("graduation month"), facts.get("graduation year")
        if str(month).isdigit() and str(year).isdigit():
            month = int(month)
            season = ("Spring" if 2 <= month <= 5 else "Summer" if 6 <= month <= 8
                      else "Fall" if 9 <= month <= 11 else None)
            if season:
                return f"{season} {year}"
        return None
    if field.get("url"):
        if re.search(r"\bgithub\b", label):
            return facts.get("github url")
        if re.search(r"\blinkedin\b", label):
            return facts.get("linkedin url")
        if re.search(r"\b(?:portfolio|work sample|public artifact)\b", label + " " + norm(field.get("context"))):
            return facts.get("portfolio url")
    if label == "current location" and facts.get("current location"):
        location = facts["current location"]
        if "," not in str(location) and facts.get("city") and facts.get("state"):
            return ", ".join(str(facts[key]) for key in ("city", "state", "country") if facts.get(key))
    graduation_question = re.fullmatch(
        r"(?:(?:expected|anticipated|estimated|projected) )?"
        r"(?:graduation date|date of graduation)(?: (?:mm dd yyyy|yyyy mm dd))?",
        label,
    ) or (field.get("role") == "combobox" and re.search(
        r"\b(?:provide|select|enter) (?:your )?(?:expected|anticipated|estimated|projected) graduation date\b",
        label,
    ))
    if graduation_question:
        date = facts.get("graduation date")
        if date and field.get("education"):
            index = field.get("education_index", 0)
            record = records[index] if index < len(records) else {}
            if (record.get("end_year"), record.get("end_month")) != (
                str(facts.get("graduation year")), facts.get("graduation month")
            ):
                return None
        return date
    if re.fullmatch(
        r"are you currently enrolled in (?:a |an )?(?:msc|ms|master s|masters) or (?:phd|doctoral) program", label
    ) and facts.get("currently enrolled") is True and degree_level(facts.get("current degree")) == "master":
        return True
    if label in (
        "are you currently enrolled in an undergraduate or graduate degree program",
        "are you currently enrolled in a degree program",
    ):
        return facts.get("currently enrolled")
    current_status = current_degree_status_answer(label, records)
    if current_status:
        return current_status
    completed = completed_degree_answer(label, records)
    if completed:
        return completed
    index = field.get("education_index", 0)
    record = records[index] if index < len(records) else None
    if record and (
        field.get("education")
        or is_school_label(label)
        or label in ("degree", "degree type", "field of study")
    ):
        if is_school_label(label):
            return record["school"]
        if label in ("degree", "degree type"):
            return record["degree"]
        if label in ("field of study", "major"):
            parts = re.split(r"\s+in\s+", record["degree"], maxsplit=1, flags=re.I)
            return parts[1] if len(parts) == 2 else None
        if label in ("gpa", "grade point average"):
            return record.get("gpa")
        for which in ("start", "end"):
            if which == "end" and field.get("ongoing"):
                continue
            if label == which + " date month":
                return MONTHS[record[which + "_month"] - 1].capitalize()
            if label == which + " date year":
                return record[which + "_year"]
    value = facts.get(label)
    if value is None:
        # Rule 14: the same standing answers must reach forms the LLM never
        # sees. High-precision match only; unknown labels stay with Gemini.
        try:
            from job_criteria import standing_answer_for

            value = standing_answer_for(label)
        except Exception:  # noqa: BLE001 - optional in isolation
            value = None
    return value


def company_website_source_option(label, options, domain, source_category=""):
    """Resolve a first-party careers site to the portal's actual option."""
    if not domain or "." not in domain:
        return None
    brand = domain.split(".")[0].replace("-", " ")
    question = norm(label)
    if re.search(r"\bhow did you (?:hear|find|learn)\b", question):
        wanted = {"company website", "employer website", "company careers website", f"{brand} source"}
    elif question in {"source", "specific source", "source details"} and norm(source_category) == f"{brand} source":
        wanted = {norm(domain), norm(f"www.{domain}")}
    else:
        return None
    matches = [option for option in options if norm(option) in wanted]
    if len(matches) == 1:
        return matches[0]
    exact = [option for option in matches if norm(option) == "company website"]
    return exact[0] if len(exact) == 1 else None


def _recover_blank_workday_application(driver, attempted):
    from urllib.parse import urlsplit

    url = str(driver.current_url or "")
    if not (urlsplit(url).hostname or "").endswith(".myworkdayjobs.com") or "/apply/autofillWithResume" not in url:
        return None
    state = driver.execute_script(
        "return {ready:document.readyState==='complete',textLength:(document.body?.innerText||'').trim().length,"
        "challenge:/just a moment|verify you are human|checking your browser/i.test(document.title+' '+(document.body?.innerText||''))};"
    )
    if not isinstance(state, dict) or not state.get("ready") or state.get("challenge") or state.get("textLength", 1000) > 500:
        return None
    refreshed = ("blank-workday-refreshed", url)
    base = url.split("/apply/", 1)[0]
    manual = ("workday-manual-fallback", base)
    if refreshed not in attempted:
        attempted.add(refreshed)
        driver.refresh()
        return "reloaded blank Workday autofill page"
    if manual not in attempted:
        attempted.add(manual)
        driver.get(base)
        return "returned to Workday posting to try Apply Manually"
    return None


def first_pass(driver, facts, records, attempted, *, focus=None, single=False):
    from ongoing_records import set_current_record_flags
    from external_date_picker import commit_date_field, recover_committed_date_picker

    date_popup = recover_committed_date_picker(driver, attempted)
    if date_popup.get('changed') or date_popup.get('blocked'):
        return {'changed': date_popup.get('changed', False),
                'filled': [date_popup['reason']] if date_popup.get('changed') else [],
                'failures': [], 'blocking_popup': date_popup.get('reason') if date_popup.get('blocked') else ''}
    if date_popup.get('reason'):
        return {'changed': False, 'filled': [], 'failures': [date_popup['reason']]}
    flags = set_current_record_flags(driver, facts, single=single)
    fields = driver.execute_script(FIELDS_JS) or []
    report = {"changed": bool(flags), "filled": flags, "failures": []}
    if single and flags:
        return report
    if not fields:
        recovered = _recover_blank_workday_application(driver, attempted)
        if recovered:
            report.update(changed=True, filled=[recovered])
            return report
    # Match saved answers to the radio's own question, never a nearby Yes/No.
    from external_control_identity import CHOICE_METADATA_JS

    choices = (
        driver.execute_script(
            """
      const metadata="""
            + CHOICE_METADATA_JS
            + """;
      return Array.from(document.querySelectorAll('input[type=radio],input[type=checkbox]')).filter(e=>
        !e.disabled&&(e.getClientRects().length||Array.from(e.labels||[]).some(l=>l.getClientRects().length)))
        .map(e=>({el:e,checked:e.checked,...metadata.call(e)}));
    """
        )
        or []
    )
    groups = {}
    for choice in choices:
        question = norm(choice.get("group_name"))
        if question:
            groups.setdefault(question, []).append(choice)
    for question, options in groups.items():
        if focus and not matches_focused_field(focus, question):
            continue
        preferred = preferred_sponsorship_option(
            question, (option["option_name"] for option in options), facts
        )
        value = preferred or desired_value({"label": question}, facts, records)
        if value is None:
            continue
        value = ("Yes" if value else "No") if isinstance(value, bool) else str(value)
        matches = [
            choice
            for choice in options
            if norm(choice.get("option_name")) == norm(value)
        ]
        if (
            question in {"degree", "degree type"}
            or ("highest" in question
            and "education" in question
            and "completed" in question)
        ) and degree_level(value):
            matches = [
                choice
                for choice in options
                if degree_level(choice.get("option_name")) == degree_level(value)
            ]
        if len(matches) != 1 or matches[0]["checked"]:
            continue
        key = ("saved-choice", driver.current_url, question, value)
        if key in attempted:
            continue
        attempted.add(key)
        target = matches[0]["el"]
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center',behavior:'instant'});", target
        )
        if click_element(driver, target) and target.is_selected():
            report["changed"] = True
            report["filled"].append(question)
        else:
            report["failures"].append(question + ": saved radio answer not committed")
        if single:
            return report
    button_groups = (
        driver.execute_script("""
      return Array.from(document.querySelectorAll('[data-field-path],fieldset,[role=radiogroup]')).map(g=>{
        const buttons=Array.from(g.querySelectorAll('button[aria-pressed]')).filter(b=>
          b.closest('[data-field-path],fieldset,[role=radiogroup]')===g&&!b.disabled&&b.getClientRects().length);
        return {label:(g.querySelector(':scope > label,:scope > legend')?.textContent||g.getAttribute('aria-label')||'').trim(),
          buttons:buttons.map(b=>({el:b,text:b.textContent.trim(),selected:b.getAttribute('aria-pressed')==='true'}))};
      }).filter(g=>g.label&&g.buttons.length);
    """)
        or []
    )
    for group in button_groups:
        if focus and not matches_focused_field(focus, group["label"]):
            continue
        preferred = preferred_sponsorship_option(
            group["label"], (button["text"] for button in group["buttons"]), facts
        )
        value = preferred or desired_value({"label": group["label"]}, facts, records)
        if value is None:
            continue
        value = ("Yes" if value else "No") if isinstance(value, bool) else str(value)
        matches = [
            button for button in group["buttons"] if norm(button["text"]) == norm(value)
        ]
        if len(matches) != 1 or matches[0]["selected"]:
            continue
        target = matches[0]["el"]
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center',behavior:'instant'});", target
        )
        if (
            click_element(driver, target)
            and target.get_attribute("aria-pressed") == "true"
        ):
            report["changed"] = True
            report["filled"].append(group["label"])
            if single:
                return report
    if not fields:
        targets = (
            driver.execute_script(r"""
          return Array.from(document.querySelectorAll('button,a,[role=tab]')).filter(e=>{
            const name=(e.innerText||e.getAttribute('aria-label')||'').replace(/\s+/g,' ').trim();
            const r=e.getBoundingClientRect();
            const style=getComputedStyle(e);
            return r.width&&r.height&&style.visibility!=='hidden'&&!e.disabled&&e.getAttribute('aria-disabled')!=='true'
              &&!(e.getAttribute('role')==='tab'&&e.getAttribute('aria-selected')==='true')
              &&/^(apply|apply now|apply for this job|apply manually|start application|application|autofill with resume|apply with resume)$/i.test(name);
          });
        """)
            or []
        )
        if len(targets) > 1:
            application_tabs = [el for el in targets
                                if el.get_attribute("role") == "tab" and norm(el.text) == "application"]
            manual_fallback = any(key[0] == "workday-manual-fallback" for key in attempted)
            preferred = [
                el
                for el in targets
                if norm(el.text) in (("apply manually",) if manual_fallback else ("autofill with resume", "apply with resume"))
            ]
            if len(application_tabs) == 1:
                targets = application_tabs
            elif len(preferred) == 1:
                targets = preferred
            elif len({norm(el.text) for el in targets}) == 1:
                buttons = [el for el in targets
                           if el.tag_name.lower() == "button" or el.get_attribute("role") == "button"]
                if len(buttons) == 1:
                    targets = buttons
        if len(targets) == 1:
            if is_final_apply_control(driver, targets[0]):
                return report
            key = ("entry", driver.current_url, norm(targets[0].text))
            if key not in attempted:
                attempted.add(key)
                before = list(driver.window_handles)
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center',behavior:'instant'});",
                    targets[0],
                )
                if click_element(driver, targets[0]):
                    new = [h for h in driver.window_handles if h not in before]
                    if new:
                        driver.switch_to.window(new[-1])
                    report.update(changed=True, filled=["application entry control"])
        return report
    source_domain = ".".join((urlsplit(str(driver.current_url or "")).hostname or "").split(".")[-2:])
    source_questions = [
        field for field in fields
        if field["tag"] == "SELECT" and re.search(r"\bhow did you (?:hear|find|learn)\b", norm(field["label"]))
    ]
    source_category = source_questions[0]["value"] if len(source_questions) == 1 else ""
    for field in fields:
        if focus and not matches_focused_field(focus, field["label"], field["id"]):
            continue
        value = desired_value(field, facts, records)
        if field["tag"] == "SELECT" and len(source_questions) == 1 and (
            field is source_questions[0] or (source_category and norm(field["label"]) in {"source", "specific source", "source details"})
        ):
            options = driver.execute_script(
                "return Array.from(arguments[0].options).filter(o=>o.value&&!o.disabled).map(o=>o.textContent.trim());",
                field["el"],
            ) or []
            if field is source_questions[0] and value == "Company Website":
                value = company_website_source_option(field["label"], options, source_domain)
            elif field is not source_questions[0]:
                linked = driver.execute_script(
                    "return !!arguments[0].form&&arguments[0].form===arguments[1].form;",
                    field["el"], source_questions[0]["el"],
                )
                if linked:
                    value = company_website_source_option(field["label"], options, source_domain, source_category)
        if field.get("url") and value:
            value = canonical_form_url(value)
        clear_invalid_url = (
            field.get("url") and not field.get("required") and not value and field.get("value")
            and canonical_form_url(field["value"]) != field["value"]
        )
        if clear_invalid_url:
            value = canonical_form_url(field["value"]) or ""
        elif value is None or not str(value).strip():
            continue
        value = ("Yes" if value else "No") if isinstance(value, bool) else str(value)
        if field["value"] == value and field.get("expanded") != "true":
            continue
        key = (
            driver.current_url,
            field["id"],
            field["label"],
            field.get("education_index"),
            value,
            field["value"],
        )
        if key in attempted:
            continue
        attempted.add(key)
        try:
            target = field["el"]
            driver.execute_script(
                "arguments[0].scrollIntoView({block:'center',behavior:'instant'});",
                target,
            )
            if field["tag"] == "SELECT" and norm(field["label"]) == "degree":
                options = driver.execute_script(
                    "return Array.from(arguments[0].options).filter(o=>!o.disabled).map(o=>o.textContent.trim());",
                    target,
                )
                compatible = [
                    text
                    for text in options
                    if degree_level(text) == degree_level(value)
                ]
                if len(compatible) == 1:
                    value = compatible[0]
            if field["tag"] == "SELECT" or field.get("role") == "combobox":
                ok, message = select_option(driver, target, value)
                if ok and message.startswith("already selected:"):
                    continue
            else:
                date_result = commit_date_field(driver, target, value)
                if date_result is not None:
                    ok, message = date_result
                    if ok and message == "Date already committed":
                        continue
                else:
                    ok = fill_element(driver, target, value)
                    message = "browser input was not committed"
            if ok:
                report["changed"] = True
                detail = f": {message}" if message.startswith("Committed date verified") else ""
                report["filled"].append(field["label"] + detail)
            else:
                report["failures"].append(field["label"] + ": CDP/browser " + message)
        except Exception as exc:
            report["failures"].append(
                field["label"] + ": CDP/browser " + type(exc).__name__
            )
        if single:
            return report
    preference = facts.get("relocation")
    raw = str(preference or "").strip().lower()
    if (
        isinstance(preference, bool)
        or raw in ("yes", "no")
        or (raw.startswith("yes") and "anywhere" in raw)
    ):
        state = progress_state(driver)
        missing = [
            f
            for f in state["fields"]
            if f.get("required")
            and not f.get("value")
            and re.search(r"relocat", f.get("label", ""), re.I)
        ]
        if missing:
            recovery = recover_missing_field(
                driver, dict(state, fields=missing), preference, attempted
            )
            if recovery:
                report["changed"] = True
                if recovery["changed"]:
                    report["filled"].append(recovery["label"])
    return report

"""Keep school, degree and dates attached to the same source resume record."""

import re

MONTHS = ['january','february','march','april','may','june','july','august','september','october','november','december']


def degree_level(text):
    text=str(text or '').lower()
    return next((level for level, pattern in [('doctor',r'ph\.?d|doctor'),('master',r'master|\bm\.?s\.?\b'),
                 ('bachelor',r'bachelor|\bb\.?tech\b|\bb\.?[as]\.?\b')] if re.search(pattern,text)), '')


def _degree_status_question(label):
    question = str(label or "").casefold()
    return (("highest degree" in question or "degree status" in question)
            and re.search(r"\bor\b", question)
            and re.search(r"\b(?:received|completed|earned)\b", question)
            and re.search(r"\b(?:in progress|currently pursuing)\b", question))


def current_degree_status_answer(label, records, today=None):
    if not _degree_status_question(label):
        return None
    from datetime import date

    today = today or date.today()
    month = (today.year, today.month)
    for record in records:
        if all(str(record.get(key, "")).isdigit() for key in
               ("start_year", "start_month", "end_year", "end_month")):
            start = int(record["start_year"]), int(record["start_month"])
            end = int(record["end_year"]), int(record["end_month"])
            if start <= month <= end and degree_level(record.get("degree")):
                return record["degree"] + " currently pursuing"
    return None


def equivalent_degree_options(label, value, options):
    """Use the degree and completion status together when a portal exposes both."""
    current = _degree_status_question(label)
    completed = re.search(r"\b(?:degree|education|qualification)\b", str(label), re.I) and re.search(
        r"\b(?:completed|earned|attained|awarded|obtained)\b", str(label), re.I
    )
    if not (current or completed) or not degree_level(value):
        return []
    if current and not str(value).endswith(" currently pursuing"):
        return []
    return [
        option for option in options
        if degree_level(option) == degree_level(value)
        and bool(re.search(r"\b(?:pursuing|in progress)\b", option, re.I)) == bool(current)
    ]


def completed_degree_answer(label, records, today=None):
    question = str(label).lower()
    if _degree_status_question(label) or re.search(r'\b(?:will|expected|expect|anticipate|anticipated)\b', question):
        return None
    if not (re.search(r'\b(?:degree|education|qualification)\b', question)
            and re.search(r'\b(?:completed|earned|attained|awarded|obtained)\b', question)):
        return None
    from datetime import date
    today = today or date.today()
    completed = [record for record in records if str(record.get('end_year', '')).isdigit()
        and str(record.get('end_month', '')).isdigit()
        and (int(record['end_year']), int(record['end_month'])) < (today.year, today.month)]
    if not completed:
        return None
    rank = {'bachelor': 1, 'master': 2, 'doctor': 3}
    return max(completed, key=lambda r: (rank.get(r.get('level'), 0), int(r['end_year']), int(r['end_month'])))['degree']


def completed_degree_issue(label, value, records):
    current = current_degree_status_answer(label, records)
    if current and value and not equivalent_degree_options(label, current, [value]):
        return "Choose the in-progress status for " + current.removesuffix(" currently pursuing") + "."
    expected = completed_degree_answer(label, records)
    if expected and value and degree_level(value) != degree_level(expected):
        return 'Highest completed degree must be ' + expected + '; an in-progress degree is not completed.'
    return ''


def source_education_records(text):
    match=re.search(r'(?im)^\s*EDUCATION\s*$',text)
    if not match:
        return []
    section=re.split(r'(?im)^\s*(?:PROFESSIONAL EXPERIENCE|WORK EXPERIENCE|EXPERIENCE|TECHNICAL SKILLS|PROJECTS)\b',text[match.end():])[0]
    lines=[line.strip() for line in section.splitlines() if line.strip()]
    records=[]
    month_pattern='|'.join(m.capitalize() for m in MONTHS)
    for i,line in enumerate(lines):
        level=degree_level(line)
        if not level or i + 1 >= len(lines):
            continue
        date_pattern = r'(' + month_pattern + r')\s+((?:19|20)\d{2})'
        dates = list(re.finditer(date_pattern, line, re.I))
        school_index = i + 1
        degree = line
        if len(dates) >= 2:
            degree = line[:dates[0].start()].strip()
        elif not dates and i + 2 < len(lines) and re.match(date_pattern, lines[i + 1], re.I):
            dates = list(re.finditer(date_pattern, lines[i + 1], re.I))
            school_index = i + 2
        if len(dates) < 2:
            continue
        school_line = lines[school_index]
        school=school_line.split(',')[0].strip()
        if not re.search(r'university|college|institute|school',school,re.I):
            continue
        records.append({'school':school,'degree':degree,'level':level,
                        'start_month':MONTHS.index(dates[0].group(1).lower())+1,'start_year':dates[0].group(2),
                        'end_month':MONTHS.index(dates[1].group(1).lower())+1,'end_year':dates[1].group(2)})
        gpa_text = school_line
        if school_index + 1 < len(lines) and lines[school_index + 1].lower().startswith("gpa"):
            gpa_text += " " + lines[school_index + 1]
        gpa = re.search(r'\bGPA\s*:?\s*(\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?)?)', gpa_text, re.I)
        if gpa:
            records[-1]['gpa'] = re.sub(r'\s+', '', gpa.group(1))
    return records


def is_school_label(label):
    text = re.sub(r'[^a-z0-9]+', ' ', str(label).lower()).strip()
    return bool(re.fullmatch(r'(?:(?:search|current|your) )?(?:schools?|universit(?:y|ies)|institutions?|colleges?|college university|school university)(?: name)?', text))


def _school_matches(value, source):
    def normalize(text):
        return re.sub(r'[^a-z0-9]+', ' ', str(text).casefold()).strip()

    parts = re.split(r'\s*\|\s*', str(source), maxsplit=1)
    institution = normalize(parts[0])
    campus = normalize(parts[1]) if len(parts) > 1 else ''
    candidate = normalize(value)
    if candidate == institution:
        return True
    if not candidate.startswith(institution + ' '):
        return False
    suffix = candidate[len(institution) + 1:]
    if campus:
        return suffix in {campus, f'{campus} campus', f'united states {campus}',
                          f'{campus} united states', f'india {campus}', f'{campus} india'}
    return suffix.startswith('united states ')


def future_enrollment_issue(label, value, records):
    question = str(label).lower()
    if not re.search(r'return(?:ing)?\s+to\s+(?:school|university|college)', question):
        return ''
    if not re.match(r'^yes\b', str(value).strip(), re.I):
        return ''
    term = re.search(r'\b(spring|summer|fall|autumn|winter)\s+(20\d{2})\b', question)
    if not term or not records:
        return ''
    ends = [(int(r['end_year']), int(r['end_month'])) for r in records
            if str(r.get('end_year', '')).isdigit() and str(r.get('end_month', '')).isdigit()]
    requested = (int(term.group(2)), {'spring': 3, 'summer': 6, 'fall': 9, 'autumn': 9, 'winter': 12}[term.group(1)])
    if ends and max(ends) < requested:
        return 'Future enrollment requires applicant confirmation: the requested term is after the latest source graduation date. Current student status does not establish a Yes answer.'
    return ''


def education_issues(fields, records):
    issues=[]
    current=None
    for field in fields:
        label=re.sub(r'[^a-z0-9]+',' ',str(field.get('label') or field.get('id') or '').lower()).strip()
        value=str(field.get('value') or '').strip()
        completed_issue = completed_degree_issue(field.get('label', ''), value, records)
        if completed_issue:
            issues.append(completed_issue)
        enrollment_issue = future_enrollment_issue(field.get('label', ''), value, records)
        if enrollment_issue:
            issues.append(enrollment_issue)
        if is_school_label(label):
            current=next((r for r in records if value and _school_matches(value, r['school'])),None)
            if value and records and current is None:
                issues.append(f"School {value!r} is not in the source education records: "+'; '.join(r['school'] for r in records))
            continue
        if not current or not value:
            continue
        if label=='degree' and degree_level(value)!=current['level']:
            issues.append(f"{current['school']}: degree must match {current['degree']}; current value is {value}")
        for which in ('start','end'):
            if re.fullmatch(which+r'(?: date)? year',label) and value!=str(current[which+'_year']):
                issues.append(f"{current['school']}: {which} year must be {current[which+'_year']}, not {value}")
            if re.fullmatch(which+r'(?: date)? month',label):
                month=next((i+1 for i,m in enumerate(MONTHS) if value.lower().startswith(m[:3])),None)
                if month is None and value.isdigit():
                    month=int(value)
                if month!=current[which+'_month']:
                    issues.append(f"{current['school']}: {which} month must be {MONTHS[current[which+'_month']-1].capitalize()}, not {value}")
    return issues


def school_value_issue(value, records):
    for record in records:
        if _school_matches(value, record['school']):
            return ''
    return 'School must match a source education record; allowed: ' + '; '.join(r['school'] for r in records)

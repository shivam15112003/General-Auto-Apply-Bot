"""Parse an RCM-generated resume's plain text into STRUCTURED entries.

User 2026-06-18: external apply must fill work experience, education, projects
and skills from the TAILORED resume (and cover letter), not leave them blank.
The tailored resume PDF text is already extracted for Gemini's context, but as
one raw blob it is hard to fill repeater form sections (Company / Job title /
Start date / School / Degree / Field of study) from reliably. This module turns
that text into clean structured entries so both Gemini (via an explicit labelled
block) and the deterministic prefill can populate those fields field-by-field.

The parser is intentionally tolerant: RCM's section headers and date formats are
stable ("EXPERIENCE", "EDUCATION", "ACADEMIC PROJECTS", "TECHNICAL SKILLS ...",
dates like "February 2026-Present" / "August 2021-May 2025"), but PDF text
extraction mangles bullets (•/?/-) and dashes (en-dash -> '-' or the replacement
char). Everything degrades gracefully to [] on unrecognised input.
"""

from __future__ import annotations

import re

# A month-year .. month-year|Present date range, e.g. "August 2025-May 2027" or
# "February 2026 - Present". Tolerates en-dash, hyphen, the unicode replacement
# char (PDF mangling) and optional surrounding spaces.
_MONTHS = (
    "January|February|March|April|May|June|July|August|September|October|"
    "November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec"
)
_DATE_TOKEN = rf"(?:(?:{_MONTHS})\.?\s+\d{{4}}|\d{{4}})"
_DASH = r"[‐-―\-−�]"
_DATE_RANGE_RE = re.compile(
    rf"((?:{_DATE_TOKEN}))\s*{_DASH}\s*(Present|Current|Now|(?:{_DATE_TOKEN}))",
    re.IGNORECASE,
)

# Section headers RCM emits (upper-cased in the rendered resume).
_SECTION_HEADERS = {
    "summary": ("summary", "professional summary", "objective"),
    "education": ("education",),
    "experience": ("experience", "work experience", "professional experience",
                   "employment", "employment history"),
    "projects": ("academic projects", "projects", "personal projects",
                 "selected projects"),
    "skills": ("technical skills and certifications", "technical skills",
               "skills", "skills and certifications", "core competencies"),
}

# Bullet markers PDF extraction leaves behind. RCM's bullet glyph is extracted
# inconsistently across PDF tooling as •, ?, the unicode replacement char �, or
# a raw C1 control byte (\x80-\x9f, e.g. \x88) — so accept any of the known
# bullet glyphs OR a single leading symbol/control char followed by whitespace.
_BULLET_RE = re.compile(
    r"^\s*(?:[•▪●‣⁃∙·*\-\?—–�]|[\x80-\x9f])\s+")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("�", " ")).strip(" ,;|")


def _strip_date(line: str) -> tuple[str, str]:
    """Return (line_without_date_range, date_range_text)."""
    m = _DATE_RANGE_RE.search(line)
    if not m:
        return _clean(line), ""
    date = f"{_clean(m.group(1))} - {_clean(m.group(2))}"
    rest = (line[:m.start()] + " " + line[m.end():])
    return _clean(rest), date


def _which_header(line: str) -> str | None:
    low = re.sub(r"[^a-z& ]", "", (line or "").strip().lower()).strip()
    if not low or len(low) > 48:
        return None
    for canon, names in _SECTION_HEADERS.items():
        if low in names:
            return canon
    return None


def _split_sections(text: str) -> dict[str, list[str]]:
    """Group the resume's lines under their section header."""
    sections: dict[str, list[str]] = {}
    current = "header"
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        canon = _which_header(line)
        if canon:
            current = canon
            sections.setdefault(current, [])
            continue
        sections.setdefault(current, []).append(line)
    return sections


def _is_bullet(line: str) -> bool:
    return bool(_BULLET_RE.match(line))


def _bullet_text(line: str) -> str:
    return _clean(_BULLET_RE.sub("", line))


def _parse_experience(lines: list[str]) -> list[dict]:
    """Each entry: title line (has a date range), then a company/location line,
    then bullets until the next entry."""
    entries: list[dict] = []
    cur: dict | None = None
    expecting_company = False
    for line in lines:
        has_date = bool(_DATE_RANGE_RE.search(line))
        if has_date and not _is_bullet(line):
            # New entry header (title + dates).
            if cur:
                entries.append(cur)
            title, date = _strip_date(line)
            cur = {"title": title, "company": "", "location": "",
                   "date": date, "bullets": []}
            expecting_company = True
            continue
        if cur is None:
            continue
        if _is_bullet(line):
            expecting_company = False
            bt = _bullet_text(line)
            if bt:
                cur["bullets"].append(bt)
            continue
        if expecting_company:
            # "Company  Location" — split the last comma-group as location when
            # present, else keep the whole thing as company.
            txt = _clean(line)
            # Strip a trailing "Tech Stack: ..." tail if RCM inlined it.
            txt = re.split(r"\bTech\s*Stack\s*:", txt, maxsplit=1)[0].strip(" ,;|")
            cur["company"] = txt
            expecting_company = False
            continue
        # Continuation of a wrapped bullet.
        if cur["bullets"]:
            cur["bullets"][-1] = _clean(cur["bullets"][-1] + " " + line)
    if cur:
        entries.append(cur)
    return entries


def _parse_education(lines: list[str]) -> list[dict]:
    entries: list[dict] = []
    cur: dict | None = None
    for line in lines:
        has_date = bool(_DATE_RANGE_RE.search(line))
        low = line.lower()
        if has_date and not _is_bullet(line):
            if cur:
                entries.append(cur)
            degree, date = _strip_date(line)
            cur = {"degree": degree, "school": "", "location": "",
                   "gpa": "", "coursework": "", "date": date}
            continue
        if cur is None:
            continue
        if low.startswith("relevant coursework") or low.startswith("coursework"):
            cur["coursework"] = _clean(re.split(r":", line, maxsplit=1)[-1])
            continue
        gpa_m = re.search(r"GPA\s*[:\-]?\s*([0-9.]+\s*/\s*[0-9.]+|[0-9.]+)", line, re.I)
        if gpa_m and not cur["school"]:
            cur["gpa"] = _clean(gpa_m.group(1))
            cur["school"] = _clean(line[:gpa_m.start()])
            continue
        if not cur["school"]:
            cur["school"] = _clean(line)
    if cur:
        entries.append(cur)
    return entries


def _looks_like_project_title(line: str) -> bool:
    """A project header line carries a tools list (via '|' or 'Tech Stack') or
    is a short Title-Case heading — NOT a sentence fragment / wrapped bullet
    (those typically end in a period or are lower-case continuations)."""
    txt = _clean(line)
    if not txt or len(txt) > 90:
        return False
    if "|" in txt or re.search(r"\bTech\s*Stack\b", txt, re.I):
        return True
    if txt.endswith((".", ",", ";")):
        return False
    # Mostly Title Case / no terminal punctuation -> a heading.
    words = [w for w in re.split(r"\s+", txt) if w]
    if not words:
        return False
    capish = sum(1 for w in words if w[:1].isupper() or not w[:1].isalpha())
    return capish >= max(1, len(words) - 1)


def _parse_projects(lines: list[str]) -> list[dict]:
    entries: list[dict] = []
    cur: dict | None = None
    for line in lines:
        if _is_bullet(line):
            if cur is None:
                cur = {"title": "", "tools": "", "bullets": []}
            bt = _bullet_text(line)
            if bt:
                cur["bullets"].append(bt)
            continue
        # Non-bullet, non-title line = wrapped continuation of the last bullet.
        if not _looks_like_project_title(line):
            if cur and cur["bullets"]:
                cur["bullets"][-1] = _clean(cur["bullets"][-1] + " " + line)
            continue
        # New project header (title, optionally + tools after '|' or 'Tech Stack:').
        if cur:
            entries.append(cur)
        title = _clean(line)
        tools = ""
        tm = re.split(r"\bTech\s*Stack\s*:?|\|", title, maxsplit=1)
        if len(tm) == 2:
            title = _clean(tm[0])
            tools = _clean(tm[1])
        # Drop trailing "GitHub Link" / "Demo" markers from the title.
        title = re.sub(r"\b(GitHub Link|GitHub|Demo|Live Demo|Link)\b\s*$", "",
                       title, flags=re.I).strip(" ,;|")
        cur = {"title": title, "tools": tools, "bullets": []}
    if cur:
        entries.append(cur)
    return entries


def _parse_skills(lines: list[str]) -> list[str]:
    skills: list[str] = []
    for line in lines:
        txt = _clean(_BULLET_RE.sub("", line))
        # Drop a leading "Category:" label (e.g. "Programming Languages: ...").
        txt = re.split(r"^[^:]{1,40}:", txt, maxsplit=1)[-1] if ":" in txt[:42] else txt
        # Split on commas / bullets / pipes — NOT '/', so "CI/CD" stays intact.
        for tok in re.split(r"[,•|]| {2,}", txt):
            tok = _clean(tok)
            if tok and len(tok) <= 60 and tok.lower() not in (s.lower() for s in skills):
                skills.append(tok)
    return skills


def parse_structured_resume(text: str) -> dict:
    """Parse RCM resume text into {summary, experience, education, projects,
    skills}. Returns empty collections on unrecognised input (never raises)."""
    out = {"summary": "", "experience": [], "education": [],
           "projects": [], "skills": []}
    if not text or not text.strip():
        return out
    try:
        sections = _split_sections(text)
        if sections.get("summary"):
            out["summary"] = _clean(" ".join(sections["summary"]))
        out["experience"] = _parse_experience(sections.get("experience", []))
        out["education"] = _parse_education(sections.get("education", []))
        out["projects"] = _parse_projects(sections.get("projects", []))
        out["skills"] = _parse_skills(sections.get("skills", []))
    except Exception:
        return out
    return out


def format_structured_block(parsed: dict) -> str:
    """Render the parsed resume as a clean, explicitly-labelled block for the
    Gemini apply prompt so it fills repeater sections field-by-field."""
    if not parsed:
        return ""
    lines: list[str] = []
    exp = parsed.get("experience") or []
    if exp:
        lines.append("WORK EXPERIENCE ENTRIES (fill each as a separate row; "
                     "use the form's 'Add another' to add more rows as needed):")
        for i, e in enumerate(exp, 1):
            lines.append(f"  {i}. Job title: {e.get('title','')}")
            lines.append(f"     Company/Employer: {e.get('company','')}")
            if e.get("location"):
                lines.append(f"     Location: {e.get('location','')}")
            lines.append(f"     Dates: {e.get('date','')}")
            for b in (e.get("bullets") or [])[:6]:
                lines.append(f"     - {b}")
    edu = parsed.get("education") or []
    if edu:
        lines.append("EDUCATION ENTRIES (fill each as a separate row):")
        for i, e in enumerate(edu, 1):
            lines.append(f"  {i}. Degree: {e.get('degree','')}")
            lines.append(f"     School/University: {e.get('school','')}")
            if e.get("gpa"):
                lines.append(f"     GPA: {e.get('gpa','')}")
            lines.append(f"     Dates: {e.get('date','')}")
            if e.get("coursework"):
                lines.append(f"     Relevant coursework: {e.get('coursework','')}")
    proj = parsed.get("projects") or []
    if proj:
        lines.append("PROJECT ENTRIES (fill each as a separate row if the form "
                     "has a projects section):")
        for i, p in enumerate(proj, 1):
            lines.append(f"  {i}. Project: {p.get('title','')}")
            if p.get("tools"):
                lines.append(f"     Tools/Tech: {p.get('tools','')}")
            for b in (p.get("bullets") or [])[:4]:
                lines.append(f"     - {b}")
    skills = parsed.get("skills") or []
    if skills:
        lines.append("SKILLS (use for any skills field; comma-separate when one "
                     "field takes many): " + ", ".join(skills[:50]))
    return "\n".join(lines)

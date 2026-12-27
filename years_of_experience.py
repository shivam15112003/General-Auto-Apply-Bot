#!/usr/bin/env python3
"""
Years-of-Experience Deriver — answer "How many years of X?" questions
automatically from applicant.json work + project history.

LinkedIn screening questions of the form "How many years of [skill]?"
are the single most common Easy Apply blocker because most applicants
don't pre-fill them. By computing the answer from the actual work
timeline, the bot answers these without prompting Gemini.

Algorithm:
  1. Extract the skill keyword from the question
     ("How many years of Python?" → "python")
  2. Sum the duration (in years) of every experience entry whose
     highlights / role / company text mentions the skill.
  3. Also fold in project years (capped per-skill to avoid double-
     counting overlapping projects).
  4. Round to the nearest 0.5 or whole number; cap at total career
     length so we never report YoE > years_since_first_job.

Returns:
  detect_yoe_question(text) -> skill_keyword | ""
  answer_yoe(applicant, skill, *, fallback_total=True) -> str  (e.g. "3")
  maybe_answer(question, applicant) -> str | None

Free; pure local stdlib.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

# Regex that catches the common LinkedIn YoE question patterns.
_YOE_QUESTION_RE = re.compile(
    r"how\s+(?:many|much)\s+years?\s+(?:of\s+)?(?:experience|exp)?\s*(?:with|in|using|of)?\s*([a-z0-9 +#./-]{1,40})",
    re.IGNORECASE,
)
# Some forms ask "Years of experience in X" (no "how many").
_YOE_QUESTION_RE2 = re.compile(
    r"years?\s+(?:of\s+)?(?:experience|exp)\s+(?:with|in|using|of)\s+([a-z0-9 +#./-]{1,40})",
    re.IGNORECASE,
)
# "X experience (years)" — common label form.
_YOE_QUESTION_RE3 = re.compile(
    r"^\s*([a-z0-9 +#./-]{1,30})\s+experience\s*(?:\(?\s*years?\s*\)?)?\s*$",
    re.IGNORECASE,
)

# Anchor words that should NOT be taken as the skill name when they're
# the only match — they always indicate the QUESTION, not the skill.
_SKILL_STOPWORDS = frozenset({
    "experience", "exp", "professional", "industry", "total", "relevant",
    "work", "working", "this", "that", "the", "a", "an", "your",
    # Self-referential words that should NEVER be returned as the skill
    # (would lead to tautology questions like "How many years of years?").
    "year", "years", "yr", "yrs", "month", "months", "mo", "yoe",
    "how", "many", "much", "of", "in", "with", "using",
})

# A short list of well-known multi-word skills so "machine learning" / "data
# science" / "computer vision" survive token-stripping intact.
_KNOWN_MULTI = (
    "machine learning", "deep learning", "data science", "data engineering",
    "computer vision", "natural language", "natural language processing",
    "reinforcement learning", "large language models", "self driving",
    "robot operating system", "software engineering", "site reliability",
    "cyber security",
)


def detect_yoe_question(question: str) -> str:
    """Return the lowercased skill keyword if `question` looks like a YoE
    ask, else empty string."""
    if not question:
        return ""
    q = question.strip().rstrip("?:.")
    q_low = q.lower()
    # Quick reject: no "year" anywhere, no match.
    if "year" not in q_low and "experience" not in q_low:
        return ""
    # Generic "professional/industry/total experience" pattern — match before
    # the specific-skill regexes so the regex doesn't catch "how many years"
    # as the skill.
    if re.search(r"\b(professional|industry|total|overall|relevant|years?\s+of)\s+experience\b", q_low):
        return "professional"
    if re.search(r"how\s+(?:many|much)\s+years?\s+of\s+experience\s*\??$", q_low):
        return "professional"
    # Try each pattern in order; first hit wins.
    for rgx in (_YOE_QUESTION_RE, _YOE_QUESTION_RE2, _YOE_QUESTION_RE3):
        m = rgx.search(q)
        if not m:
            continue
        skill = m.group(1).strip().lower()
        # Drop trailing punctuation/connectors that the regex caught.
        skill = re.sub(r"\b(do you have|have|with|using|of|in)\b", " ", skill)
        skill = re.sub(r"\s+", " ", skill).strip()
        # Reject single-stopword captures.
        toks = [t for t in skill.split() if t]
        if not toks:
            continue
        if all(t in _SKILL_STOPWORDS for t in toks):
            continue
        # Preserve known multi-word skills verbatim.
        for kw in _KNOWN_MULTI:
            if kw in q_low:
                return kw
        # Strip stopwords from the skill phrase.
        skill = " ".join(t for t in toks if t not in _SKILL_STOPWORDS)
        return skill.strip()
    return ""


# ── Date / duration parsing ────────────────────────────────────────────────
_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}

# Match year + optional month: "Jan 2023", "2023", "2023-01", "01/2023"
_DATE_RE = re.compile(
    r"(?:(?P<mname>[A-Za-z]{3,9})\s*[,/-]?\s*)?"
    r"(?:(?P<mnum>0?\d|1[0-2])[/-])?"
    r"(?P<year>(19|20)\d{2})"
)


def _parse_date(s: str) -> tuple[int, int] | None:
    """Return (year, month) or None. Defaults month to 1."""
    if not s:
        return None
    s = str(s).strip()
    if not s:
        return None
    if s.lower() in ("present", "current", "now", "today", "ongoing"):
        n = datetime.now()
        return (n.year, n.month)
    m = _DATE_RE.search(s)
    if not m:
        return None
    year = int(m.group("year"))
    month = 1
    if m.group("mnum"):
        try:
            month = max(1, min(12, int(m.group("mnum"))))
        except Exception:
            pass
    elif m.group("mname"):
        mn = m.group("mname")[:3].lower()
        month = _MONTH_NAMES.get(mn, 1)
    return (year, month)


def _years_between(start: tuple[int, int], end: tuple[int, int]) -> float:
    """Fractional years from `start` (y,m) to `end` (y,m). Capped at 0."""
    sm = start[0] * 12 + start[1]
    em = end[0] * 12 + end[1]
    months = max(0, em - sm)
    return months / 12.0


def _entry_timeframe(entry: dict) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Extract (start, end) from an experience or project entry. Handles a
    bunch of common shapes (timeframe, dates, start_date+end_date,
    'Jan 2022 – Present', 'Jan 2022 - 2024')."""
    # Try explicit start/end keys first.
    for sk, ek in (("start_date", "end_date"),
                    ("start", "end"),
                    ("from", "to")):
        s = entry.get(sk)
        e = entry.get(ek)
        if s:
            ps = _parse_date(s)
            pe = _parse_date(e or "present")
            if ps and pe:
                return (ps, pe)
    # Try a combined timeframe / dates string.
    for k in ("timeframe", "dates", "duration", "period"):
        s = entry.get(k)
        if not s or not isinstance(s, str):
            continue
        # Split on common range separators.
        parts = re.split(r"\s*[-–—to]+\s*", s, maxsplit=1)
        if len(parts) == 2:
            ps = _parse_date(parts[0])
            pe = _parse_date(parts[1])
            if ps and pe:
                return (ps, pe)
        # Single date → treat as both start and end (instantaneous).
        ps = _parse_date(s)
        if ps:
            return (ps, ps)
    return None


# ── Main YoE computation ───────────────────────────────────────────────────
def _entry_text(entry: dict) -> str:
    """Concat searchable text from an entry: role, company, highlights, tech, description."""
    parts: list[str] = []
    for k in ("role", "title", "company", "name", "description", "summary"):
        v = entry.get(k)
        if isinstance(v, str):
            parts.append(v)
    for k in ("highlights", "bullets", "responsibilities", "technologies",
                "tools", "stack", "tech"):
        v = entry.get(k)
        if isinstance(v, list):
            for x in v:
                if isinstance(x, str):
                    parts.append(x)
        elif isinstance(v, str):
            parts.append(v)
    return " ".join(parts).lower()


def _skill_matches(text: str, skill: str) -> bool:
    if not text or not skill:
        return False
    s_low = skill.lower().strip()
    if s_low in text:
        return True
    # For multi-word skills, also accept all tokens individually.
    toks = [t for t in s_low.split() if t]
    if len(toks) > 1:
        return all(t in text for t in toks)
    return False


def _resume_summary_yoe(applicant: dict, skill: str) -> float:
    """Fallback path for applicant.json schemas that use a precomputed
    `resume_summary` block instead of structured experience/project
    arrays. Returns 0.0 if no match.

    Schema (current project):
      resume_summary.total_experience_years: float / str like "1.5"
      resume_summary.skills: list[str]
      resume_summary.resume_text_preview: str (full resume text)
    """
    rs = (applicant or {}).get("resume_summary") or {}
    if not isinstance(rs, dict):
        return 0.0
    try:
        total = float(str(rs.get("total_experience_years") or 0) or 0)
    except Exception:
        total = 0.0
    if total <= 0:
        return 0.0
    skill_low = skill.strip().lower()
    if not skill_low:
        return 0.0
    # Generic professional-experience questions → return full total.
    if skill_low in ("experience", "professional", "industry", "work",
                       "professional experience", "industry experience",
                       "total experience"):
        return total
    # Skill listed in resume_summary.skills → claim full total.
    skills = [s.lower() for s in (rs.get("skills") or []) if isinstance(s, str)]
    if any(_skill_matches(s, skill_low) or _skill_matches(skill_low, s)
           for s in skills):
        return total
    # Skill appears in the resume text preview → claim full total.
    preview = (rs.get("resume_text_preview") or "").lower()
    if preview and _skill_matches(preview, skill_low):
        return total
    return 0.0


def answer_yoe(applicant: dict, skill: str, *,
                fallback_total: bool = True) -> str:
    """Return YoE as an integer-string ("0" / "3" / "5+").

    Two paths:
      1. If applicant.json has structured experience/project entries with
         date ranges, sum the durations where the skill text matches.
      2. Otherwise fall back to `resume_summary.total_experience_years` +
         the skills list (the current project's schema).

    `fallback_total`: if the skill doesn't appear in any entry but the
    user has any work history, return TOTAL years of experience as a
    floor (catches questions like "Years of professional experience?")."""
    if not applicant or not skill:
        return "0"
    skill = skill.strip().lower()
    yoe = 0.0
    earliest: tuple[int, int] | None = None
    latest: tuple[int, int] | None = None
    # Path 1: structured experience array (legacy / explicit applicant.json).
    for entry in (applicant.get("experience") or []):
        if not isinstance(entry, dict):
            continue
        tf = _entry_timeframe(entry)
        if not tf:
            continue
        start, end = tf
        if earliest is None or start < earliest:
            earliest = start
        if latest is None or end > latest:
            latest = end
        text = _entry_text(entry)
        if _skill_matches(text, skill):
            yoe += _years_between(start, end)
    # Projects contribute (capped at 50%).
    for entry in (applicant.get("projects") or []):
        if not isinstance(entry, dict):
            continue
        tf = _entry_timeframe(entry)
        if not tf:
            continue
        text = _entry_text(entry)
        if _skill_matches(text, skill):
            yoe += 0.5 * _years_between(*tf)
    if earliest and latest:
        total_years = _years_between(earliest, latest)
        if yoe > total_years:
            yoe = total_years
        if yoe < 0.05 and fallback_total:
            if skill in ("experience", "professional", "industry", ""):
                yoe = total_years
    # Path 2: resume_summary fallback (covers schemas without structured
    # date entries — the current project ships in this shape).
    if yoe <= 0.05:
        yoe = _resume_summary_yoe(applicant, skill)
    # Round.
    if yoe <= 0.05:
        return "0"
    rounded = int(yoe + 0.5)
    return str(max(0, min(50, rounded)))


def maybe_answer(question: str, applicant: dict) -> str | None:
    """One-shot: detect YoE question, return computed answer, else None.
    Use this from the easy_apply_driver answer lookup before falling back
    to Gemini for unknown questions."""
    skill = detect_yoe_question(question)
    if not skill:
        return None
    return answer_yoe(applicant, skill)


if __name__ == "__main__":
    import argparse, json
    from pathlib import Path
    ap = argparse.ArgumentParser()
    ap.add_argument("question")
    args = ap.parse_args()
    aj = Path(__file__).resolve().parent / "applicant.json"
    applicant = json.loads(aj.read_text(encoding="utf-8")) if aj.exists() else {}
    skill = detect_yoe_question(args.question)
    print(f"Detected skill: {skill!r}")
    if skill:
        print(f"YoE answer: {answer_yoe(applicant, skill)!r}")
    else:
        print("(not a YoE question)")

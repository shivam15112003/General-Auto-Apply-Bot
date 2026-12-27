"""Job-finding criteria and standing application answers — one source of truth.

Every consumer reads from this module so the search prompts, the local
pre-submit gate and the deterministic form filler can never drift apart:

* ``prompt_block()``      -> text appended to discovery and apply prompts
* ``evaluate()``          -> local gate before a job is opened/submitted
* ``standing_answers()``  -> normalised form-question -> saved answer
* ``daily_submission_count`` -> reporting; ``employer_cap`` -> employer limits

The rules are the user's, in their order. A role must pass EVERY rule.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from job_identity import posting_identity, posting_match_reason

BASE_DIR = Path(__file__).resolve().parent
APPLIED_HISTORY = BASE_DIR / "applied_history.json"


def history_candidates():
    """History locations in priority order (standalone ZIP first-class).

    1. $AUTO_APPLY_KIT_STATE/applied_history.json (explicit)
    2. sibling kit state (../job-apply-kit/state) when running in workspace
    3. bundled snapshot state/applied_history.json (in the ZIP)
    4. bot-local applied_history.json (bot's own list history)
    """
    import os
    out = []
    if os.environ.get("AUTO_APPLY_KIT_STATE"):
        out.append(Path(os.environ["AUTO_APPLY_KIT_STATE"]) / "applied_history.json")
    out += [BASE_DIR.parent / "job-apply-kit/state/applied_history.json",
            BASE_DIR / "state/applied_history.json",
            APPLIED_HISTORY]
    return out


def load_history_data():
    """(data, source_path_str, warning). Standalone: works from fresh ZIP."""
    for cand in history_candidates():
        if cand.exists():
            try:
                return json.loads(cand.read_text(encoding="utf-8")), str(cand), ""
            except Exception as exc:
                return None, str(cand), f"WARNING: history unreadable: {exc}"
    return None, "", ("WARNING: no applied_history.json found; daily cap "
                      "and dedupe cannot be verified")

# ── Applicant (verified profile only; never invent beyond this) ──────────────
PROFILE = {
    "degree": "M.S. Robotics and Autonomous Systems (AI)",
    "university": "Arizona State University",
    "graduation": "May 2027 (May 10, 2027)",
    "bachelors": "B.Tech Artificial Intelligence, Amity University Noida, GPA 3.89/4.0",
    "authorized_to_work_us": True,
    "requires_future_sponsorship": True,
    "work_authorization": "F-1: CPT before graduation (part-time or full-time, up to 40 hours/week; approval not confirmed); "
    "OPT after graduation; H-1B sponsorship required long term",
}

# ── Rule 1: season priority ─────────────────────────────────────────────────
# Winter 2026-27 and Spring 2027 first; Summer 2027 only when no
# Winter/Spring role was found in the current candidate batch.
SEASON_PREFERRED = 0
SEASON_FALLBACK = 1
SEASON_UNKNOWN = 2

_WINTER_SPRING_RE = re.compile(
    r"\b(?:winter|spring)\s*(?:20)?2[67]\b"
    r"|\b(?:winter|spring)\s*intern(?:ship)?\b"
    r"|\b(?:january|february|march|april|december)\s+202[67]\b"
    r"|\b(?:jan|feb|mar|apr|dec)\s+202[67]\b",
    re.I,
)
_SUMMER_RE = re.compile(
    r"\bsummer\s*(?:20)?2[67]\b|\bsummer\s+intern(?:ship)?\b"
    r"|\b(?:may|june|july|august)\s+202[67]\b"
    r"|\b(?:may|jun|jul|aug)\s+202[67]\b",
    re.I,
)


def _row_text(row) -> str:
    """Searchable text for a dict, a dataclass/object or a plain string."""
    if isinstance(row, str):
        return row
    if isinstance(row, dict):
        return json.dumps(row, ensure_ascii=False)
    fields = ("title", "description", "location", "company", "why_qualified")
    return " ".join(str(getattr(row, name, "") or "") for name in fields)


def season_rank(text: str) -> int:
    """Lower is better: Winter/Spring 2027 < unknown < Summer 2027."""
    body = str(text or "")
    if _WINTER_SPRING_RE.search(body):
        return SEASON_PREFERRED
    if _SUMMER_RE.search(body):
        return SEASON_FALLBACK
    return SEASON_UNKNOWN


def apply_season_priority(rows, text_of=None):
    """Drop Summer-2027 rows when a Winter/Spring-2027 row exists.

    `rows` is any sequence; `text_of(row)` extracts the searchable text
    (defaults to ``str(row)`` so plain dicts work).
    """
    text_of = text_of or _row_text
    ranked = [(season_rank(text_of(row)), row) for row in rows]
    best = min((rank for rank, _ in ranked), default=SEASON_UNKNOWN)
    if best != SEASON_PREFERRED:
        return list(rows)
    # Keep the preferred Winter/Spring rows and anything whose season is not
    # stated; defer only the explicit Summer 2027 roles.
    return [row for rank, row in ranked if rank != SEASON_FALLBACK]


# ── Rule 2: pre-graduation hours availability ──────────────────────────────
_FULL_TIME_RE = re.compile(
    r"\b(?:full[- ]?time|40\s*(?:hours?|hrs?)(?:\s*(?:per|/)\s*week)?)\b", re.I
)
_PART_TIME_RE = re.compile(r"\b(?:part[- ]?time|20\s*(?:hours?|hrs?))\b", re.I)


def hours_cap_issue(text: str, rank: int | None = None) -> str:
    """Block an explicit post-graduation schedule of 20 hours/week or less."""
    if rank is None:
        rank = season_rank(text)
    if rank != SEASON_FALLBACK:
        return ""
    for match in re.finditer(r"\b(?:(\d{1,2})\s*(?:[–—-]|to)\s*)?(\d{1,2})\s*(?:hours?|hrs?)\s*(?:/|per)\s*week\b", text, re.I):
        if int(match[2]) <= 20:
            return "Post-graduation schedule is 20 hours/week or less."
    return ""


def full_time_review_flag(text: str, rank: int | None = None) -> str:
    """Non-blocking flag for full-time hours before graduation."""
    body = str(text or "")
    if rank is None:
        rank = season_rank(body)
    if rank == SEASON_FALLBACK:
        return ""  # Summer 2027 starts at/after graduation.
    if _PART_TIME_RE.search(body):
        return ""
    if _FULL_TIME_RE.search(body):
        return (
            "Full-time hours before May 2027: allowed with full-time CPT, but "
            "CPT approval is not confirmed - verify with ASU before the start date."
        )
    return ""


# ── Rule 3: degree level ────────────────────────────────────────────────────
_PHD_RE = re.compile(r"\bph\.?\s?d\b\.?|\bdoctor(?:al|ate)\b", re.I)
_BACHELOR_RE = re.compile(
    r"\bbachelor'?s?\b|\bb\.?s\.?\b|\bb\.?a\.?\b|\bundergrad", re.I
)
def degree_issue(text: str) -> str:
    body = _PHD_RE.sub('PhD', str(text or '').replace('\u2019', "'"))
    body = re.sub(r'\bm\.\s?s\.?', 'Master', body, flags=re.I)
    body = re.sub(r'\bb\.\s?[sa]\.?', 'Bachelor', body, flags=re.I)
    has_master = re.search(r"\bmaster'?s?\b|\bgraduate students?\b", body, re.I)
    if _BACHELOR_RE.search(body) and not has_master:
        return "Bachelor's-listed posting does not explicitly allow master's students."
    required_section = False
    for clause in re.split(r'\n+|;|(?<=[.!?])\s+', body):
        if re.search(r'preferred qualifications|nice.to.have', clause, re.I):
            required_section = False
        elif re.search(r'^(?:\W*)(?:minimum|required|basic) qualifications\b|^\W*requirements\s*:', clause, re.I):
            required_section = True
        elif clause.strip().endswith(':'):
            required_section = False
        if not _PHD_RE.search(clause):
            continue
        lower_degree = _BACHELOR_RE.search(clause) or re.search(r"\bmaster'?s?\b", clause, re.I)
        if lower_degree and re.search(r'\bor\b|/', clause, re.I):
            continue
        optional = re.search(r'\bPhD\b[^,;]{0,60}(?:\bpreferred\b|\boptional\b|\ba plus\b|nice.to.have)|(?:preferred|optional)[^,;]{0,60}\bPhD\b', clause, re.I)
        mandatory = re.search(r'\b(?:required|must|only|mandatory|pursuing|enrolled)\b', clause, re.I)
        if optional and not re.search(r'\bPhD\b[^,;]{0,60}\b(?:required|mandatory|only)\b', clause, re.I):
            continue
        if mandatory or (required_section and re.match(r'\W*(?:a\s+|an\s+)?PhD\b', clause, re.I)):
            return "PhD-required role; the applicant has a bachelor's and is pursuing a master's."
    return ""


# ── Rule 5: authorization exclusions ────────────────────────────────────────
_CITIZEN_ONLY_RE = re.compile(
    r"\b(?:u\.?s\.?\s*citizen(?:ship)?|green[- ]card|permanent resident"
    r"|lawful permanent resident|u\.?s\.?\s*person)\b",
    re.I,
)
_CITIZEN_REQUIRED_RE = re.compile(
    r"\b(?:must be|required|only|requirement|restricted to)\b", re.I
)
_CLEARANCE_RE = re.compile(
    r"\b(?:security clearance|active clearance|ts/?sci|top[- ]secret"
    r"|secret clearance|dod clearance|polygraph)\b",
    re.I,
)
_CPT_OPT_BLOCK_RE = re.compile(
    r"\b(?:cannot|can ?not|not|no|unable to)\s+(?:be\s+)?"
    r"(?:accepted|accommodate|consider|support|eligible|sponsor)?\s*(?:cpt|opt)\b"
    r"|\b(?:cpt|opt)\b[^.\n]{0,40}\bnot (?:available|accepted|supported|eligible)\b",
    re.I,
)
_NO_SPONSORSHIP_RE = re.compile(
    r"\b(?:no|not|unable to|cannot|will not)\s+(?:provide\s+)?(?:visa\s+)?sponsorship\b"
    r"|\bwithout (?:visa )?sponsorship\b|\bnot (?:able|eligible) to sponsor\b",
    re.I,
)
_UNPAID_RE = re.compile(
    r"\bunpaid\b|\bno compensation\b|\bvolunteer (?:role|position)\b", re.I
)
_RETURN_TO_SCHOOL_RE = re.compile(r"\breturn(?:ing)? to (?:school|studies)\b", re.I)


def authorization_issue(text: str) -> str:
    body = str(text or "")
    if _CPT_OPT_BLOCK_RE.search(body):
        return "Posting excludes CPT/OPT authorization; the applicant's F-1 work authorization excludes it."
    if _CLEARANCE_RE.search(body):
        return "Requires a security clearance the applicant cannot obtain."
    if _CITIZEN_ONLY_RE.search(body) and _CITIZEN_REQUIRED_RE.search(body):
        return "Requires U.S. citizenship or permanent residency; the applicant is an F-1 student."
    return ""


# ── Rule 6: graduation window ───────────────────────────────────────────────
def graduation_issue(text: str, profile: dict | None = None) -> str:
    try:
        from job_eligibility import graduation_window_issue
    except Exception:  # noqa: BLE001 - optional in isolation
        return ""
    saved = profile or {
        "graduation_month": 5,
        "graduation_year": 2027,
    }
    issue = graduation_window_issue(text or "", saved)
    if issue:
        return issue
    body = str(text or "")
    if _RETURN_TO_SCHOOL_RE.search(body) and re.search(r"\bfall\s+2027\b", body, re.I):
        return "Requires returning to school in Fall 2027; the applicant graduates in May 2027."
    return ""


# ── Rule 11: employer application caps ──────────────────────────────────────
# (limit, window in days, hard block until ISO date or "")
EMPLOYER_CAPS = {
    "skydio": (5, 60, ""),
    "waymo": (5, 60, "2026-12-20"),
    "zipline": (3, 30, ""),
    "coinbase": (3, 182, ""),
    "aurora": (3, 30, ""),
    "together ai": (6, 90, ""),
    "applied intuition": (0, 0, "2027-05-01"),
}
MAXED_EMPLOYERS = {"skydio", "coinbase", "together ai"}

PHOENIX = timezone(timedelta(hours=-7), "America/Phoenix")  # Arizona, no DST


def _norm_company(name: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(name or "").lower()).strip()


def _load_history(history=None):
    if history is not None:
        return list(history)
    try:
        return json.loads(APPLIED_HISTORY.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - missing/corrupt history is not fatal
        return []


def _entry_time(entry: dict):
    raw = entry.get("timestamp") or entry.get("applied_at") or ""
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001 - unparseable timestamps do not count
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(PHOENIX)


def daily_submission_count(history=None, now=None) -> int:
    """Bot submissions today (America/Phoenix). Manual entries never count."""
    today = (now or datetime.now(PHOENIX)).astimezone(PHOENIX).date()
    count = 0
    for entry in _load_history(history):
        if str(entry.get("status", "")).lower() != "applied":
            continue
        if entry.get("source") in ("manual", "user_manual"):
            continue
        moment = _entry_time(entry)
        if moment is not None and moment.date() == today:
            count += 1
    return count


def daily_cap_for(day) -> int:
    """Hard kit-submission cap for a Phoenix calendar date."""
    from datetime import date as _date
    if isinstance(day, datetime):
        day = day.astimezone(PHOENIX).date()
    if _date(2026, 12, 3) <= day <= _date(2026, 12, 31):
        return 15
    return 10


def kit_daily_submission_count(history_data, day) -> int:
    """Count kit submissions on `day` from kit dict-history or bot list-history.

    Kit history duplicates each submission in `applications` and `submitted`;
    count each posting once (job_id, else URL, else company+title). Entries
    explicitly marked manual/self-submit are dedupe-only and never count.
    """
    from datetime import date as _date
    if isinstance(day, datetime):
        day = day.astimezone(PHOENIX).date()
    rows = []
    if isinstance(history_data, dict):
        rows = list(history_data.get("submitted") or []) or [
            e for e in (history_data.get("applications") or [])
            if str(e.get("status") or "").lower() == "submitted"]
    elif isinstance(history_data, list):
        rows = [e for e in history_data
                if str(e.get("status") or "").lower() in ("applied", "submitted")]
    seen = set()
    for e in rows:
        if not isinstance(e, dict):
            continue
        if str(e.get("source") or "").lower() in ("manual", "user_manual", "self", "self_submit"):
            continue
        raw = str(e.get("date") or e.get("applied_date") or e.get("submitted_at")
                  or e.get("timestamp") or e.get("applied_at") or "")[:10]
        try:
            if _date.fromisoformat(raw) != day:
                continue
        except ValueError:
            continue
        key = (str(e.get("job_id") or e.get("req_id") or e.get("req") or "")
               or str(e.get("url") or "")
               or f"{e.get('company')}|{e.get('title') or e.get('role')}")
        seen.add(key)
    return len(seen)


def daily_cap_issue(history_data, now=None) -> str:
    """'' when a submission today is within cap, else the park reason."""
    moment = (now or datetime.now(PHOENIX)).astimezone(PHOENIX)
    used = kit_daily_submission_count(history_data, moment.date())
    cap = daily_cap_for(moment.date())
    if used >= cap:
        return (f"Daily cap reached: {used}/{cap} kit submissions on "
                f"{moment.date().isoformat()} (America/Phoenix). Park; do not submit.")
    return ""


# Employers discovery must never return right now (caps maxed / off-limits).
DISCOVERY_EXCLUDED_EMPLOYERS = (
    "skydio", "waymo", "coinbase", "applied intuition", "together ai",
)

_SENIOR_TITLE_RE = re.compile(
    r"\b(?:senior|staff|principal|lead|manager|director|architect)\b", re.I)


def discovery_row_issue(row: dict) -> str:
    """Reject Gemini discovery rows that cannot prove criteria fit.

    Discovery is a candidate generator, but a row with no season/start,
    degree-eligibility or work-authorization evidence is exactly how weak,
    ineligible jobs enter the queue. Require the evidence fields the prompt
    asks for; the live-JD gate still re-verifies everything before applying.
    """
    if not isinstance(row, dict):
        return "discovery row is not an object"
    title = str(row.get("title") or "")
    company = str(row.get("company") or "")
    if _SENIOR_TITLE_RE.search(title):
        return "senior/staff/lead/manager title"
    if re.search(r"\bph\.?d\b", title, re.I):
        return "PhD title"
    cap = employer_cap(company)
    if cap:
        return cap
    if any(name in _norm_company(company) for name in DISCOVERY_EXCLUDED_EMPLOYERS):
        return f"employer excluded from discovery (cap/off-limits): {company}"
    for field in ("season_or_start", "degree_eligibility", "work_authorization",
                  "why_qualified"):
        value = str(row.get(field) or "").strip()
        if len(value) < 8 or value.lower() in ("unknown", "n/a", "not stated"):
            return f"discovery row lacks {field} evidence"
    evidence = " ".join(str(row.get(f) or "") for f in
                        ("season_or_start", "degree_eligibility",
                         "work_authorization", "why_qualified", "title"))
    # Judge each evidence field on its own text: a why_qualified claiming
    # "master's eligible" must not mask a bachelor's-only degree field.
    issue = (authorization_issue(str(row.get("work_authorization") or ""))
             or degree_issue(str(row.get("degree_eligibility") or "")))
    if issue:
        return issue
    if _UNPAID_RE.search(evidence):
        return "unpaid role requires explicit approval"
    return ""


def employer_cap(company: str, history=None, now=None) -> str:
    """Return a block reason when an employer cap is reached, else ''."""
    key = _norm_company(company)
    if not key:
        return ""
    for known, (limit, window_days, blocked_until) in EMPLOYER_CAPS.items():
        if known not in key and key not in known:
            continue
        if blocked_until:
            today = (now or datetime.now(PHOENIX)).astimezone(PHOENIX).date()
            if today < datetime.fromisoformat(blocked_until).date():
                return (
                    f"Employer cap: {company} is off-limits until {blocked_until} "
                    f"(hard limit {limit or 'none'})."
                )
        if known in MAXED_EMPLOYERS:
            return f"Employer cap: {company} is MAXED ({limit} per {window_days} days)."
        cutoff = (now or datetime.now(PHOENIX)) - timedelta(days=window_days)
        used = 0
        for entry in _load_history(history):
            if str(entry.get("status", "")).lower() != "applied":
                continue
            if known not in _norm_company(entry.get("company")):
                continue
            moment = _entry_time(entry)
            if moment is not None and moment >= cutoff.astimezone(PHOENIX):
                used += 1
        if used >= limit:
            return (
                f"Employer cap: {company} already has {used}/{limit} applications "
                f"in {window_days} days."
            )
    return ""


# ── Rule 12: dedupe keys ────────────────────────────────────────────────────
def dedupe_keys(url: str = "", job_id: str = "", req: str = "") -> set[str]:
    """Posting identifiers only; ATS host words are never job identities."""
    identity = posting_identity(url, job_id, req)
    keys = {f"id:{value}" for value in identity["ids"] | identity["reqs"]}
    if identity["url"]:
        keys.add("url:" + identity["url"])
    return keys


def dedupe_hit(url: str, job_id: str = "", req: str = "", history=None,
               *, company: str = "", title: str = "", req_id: str = "") -> str:
    """Return the blocking history status when this posting was seen before."""
    candidate = {"url": url, "job_id": job_id, "req": req, "req_id": req_id,
                 "company": company, "title": title}
    if not any(candidate.values()):
        return ""
    for entry in _load_history(history):
        status = str(entry.get("status", "")).lower()
        # Rule 10: a rejected role may be reapplied, and a failed/parked
        # attempt stays retryable (that is what the pending queue is for).
        # Everything else — submitted, handoff, screened out — blocks.
        if status in ("rejected", "error", "incomplete", ""):
            continue
        reason = posting_match_reason(candidate, entry)
        if reason:
            label = " @ ".join(str(entry.get(k) or "unknown").replace("\n", " ") for k in ("title", "company"))
            return f"Duplicate: {label} is in history with status {status!r} ({reason})."
    return ""


# ── Rule 14: standing answers ───────────────────────────────────────────────
# Keys are already normalised the way external_deterministic.norm() does it.
STANDING_ANSWERS = {
    "are you authorized to work in the us": "Yes",
    "are you legally authorized to work in the united states": "Yes",
    "will you now or in the future require sponsorship for employment visa status": "Yes",
    "will you now or in the future require sponsorship": "Yes",
    "is your eligibility based on a work visa": "No",
    "can you work full time 40 hours per week during the entire duration of your internship": "Yes",
    "have you ever previously been engaged to perform services for": "No",
    "prior us government employment": "No",
    "export license": "No",
    "are you a us person": (
        "Not a U.S. person, and not a citizen/PR of Cuba, Iran, North Korea, or Syria."
    ),
    "alphabet affiliation": "Never worked at Alphabet",
    "willing to travel": "Yes",
    "are you willing to relocate": "Yes",
    "temporary housing required": "Yes",
    "transportation required during the internship": "No",
    "term preference": "Both",
    "favorite c++ feature": "Smart pointers",
    "favorite snack": "Pizza",
    "how did you hear about this job": "Company Website",
    "text message consent": "No",
    "i authorize the company to contact me about other opportunities for 36 months": "No",
    "have you previously been employed": "No",
    "are you currently a student": "Yes",
    "backlogs": "None",
    "english proficiency": "Fluent / Professional",
    "hindi proficiency": "Native / Bilingual",
}

_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


def _norm_question(text: str) -> str:
    return _NORMALIZE_RE.sub(" ", str(text or "").lower()).strip()


def standing_answers() -> dict[str, str]:
    return {_norm_question(key): value for key, value in STANDING_ANSWERS.items()}


def apply_standing_answers(facts: dict) -> dict:
    """Fill gaps in a facts dict without overriding saved applicant values."""
    for key, value in standing_answers().items():
        facts.setdefault(key, value)
    return facts


# ── Rules 1-9: one gate ─────────────────────────────────────────────────────
def employer_country_issue(text):
    match = re.search(r'^EMPLOYER_POSTING_COUNTRIES:\s*(\[[^\n]*\])\s*$', str(text), re.M)
    if not match:
        return ''
    try:
        countries = json.loads(match.group(1))
    except (ValueError, TypeError):
        return ''
    if not isinstance(countries, list) or not countries or not all(isinstance(country, str) and country.strip() for country in countries):
        return ''
    if any(country.strip().casefold() in {'us', 'usa', 'united states', 'united states of america'} for country in countries):
        return ''
    return 'Employer posting lists only non-US locations: ' + ', '.join(countries) + '.'


def evaluate(
    text: str,
    *,
    title: str = "",
    company: str = "",
    url: str = "",
    job_id: str = "",
    req: str = "",
    history=None,
    profile: dict | None = None,
    now=None,
) -> dict:
    """Decide whether this posting may be applied to.

    Returns ``{"allowed": bool, "reasons": [...], "flags": [...], "season": int}``.
    Reasons block; flags ask the user to review but never auto-reject.
    """
    body = f"{title}\n{text}"
    rank = season_rank(body)
    reasons: list[str] = []
    flags: list[str] = []

    for issue in (
        employer_country_issue(body),
        degree_issue(body),
        authorization_issue(body),
        graduation_issue(body, profile),
        hours_cap_issue(body, rank),
    ):
        if issue:
            reasons.append(issue)

    _full_time_flag = full_time_review_flag(body, rank)
    if _full_time_flag:
        flags.append(_full_time_flag)

    if _UNPAID_RE.search(body):
        reasons.append("Unpaid role requires explicit approval before applying.")
    if _NO_SPONSORSHIP_RE.search(body):
        flags.append(
            "Posting states no visa sponsorship: flag for review, do not auto-reject."
        )

    cap = employer_cap(company, history=history, now=now)
    if cap:
        reasons.append(cap)

    dup = dedupe_hit(url, job_id, req, history=history, company=company, title=title)
    if dup:
        reasons.append(dup)

    return {
        "allowed": not reasons,
        "reasons": reasons,
        "flags": flags,
        "season": rank,
    }


CRITERIA_TEXT = """JOB-FINDING CRITERIA — a role must pass EVERY rule; skip when uncertain:
1. Season: Winter 2026-27 and Spring 2027 internships FIRST. Summer 2027 only when no Winter/Spring role is available.
2. Availability: Jan–May 2027 internships/co-ops first. Pre-graduation work must be degree-related and tied to the authorized CPT employer (RAS 584). Full-time hours are acceptable, pending an offer and SCAI/ISSC approval; never claim approval. Permanent jobs cannot use CPT. After May 10 require more than 20 hours/week, prioritize full-time jobs over internships/co-ops, and use June 2027 or later for a permanent full-time start.
3. Degree: never PhD-required. Exclude Bachelor's-listed roles unless master's students are explicitly eligible. A phrase such as “bachelor's or higher” alone is insufficient. Check the enrollment requirement separately.
4. Company size does not matter.
5. Exclude roles requiring U.S. citizenship or permanent residency, a security clearance, or authorization that excludes CPT/OPT. "No visa sponsorship" is a review flag, not an automatic reject. Unpaid roles need explicit approval.
6. Check the posting's graduation window against May 2027 from the FULL requirements text; skip a different window and any "returning to school in Fall 2027" role.
7. Answer every question with the strongest TRUTHFUL option from the verified profile. Never invent a skill, degree, experience or eligibility fact.
8. Apply only when all criteria are met; a thin day is fine. Never scrape low-quality roles to fill a quota.
9. Scope: robotics/autonomous systems (AI) first, then LLM-focused employers, under the same criteria.
10. A previously REJECTED role may be reapplied; submitted/parked/screened-out roles still block.
11. Employer caps: Skydio 5/60d (maxed), Waymo 5/60d (until ~late Dec 2026), Zipline 3/30d, Coinbase 3/6mo (maxed), Aurora 3/30d, Together AI 6/90d (maxed), Applied Intuition off-limits until ~May 2027.
12. Dedupe by the specific posting URL or job/requisition ID (including Ashby/Lever UUIDs), never shared ATS host words. The same company and title with different comparable job IDs are distinct openings. When reliable IDs cannot be compared, use matching company AND position as the fallback. Log which saved role/ID caused a skip.
13. HARD daily cap (America/Phoenix calendar day, kit submissions only; self-submits are dedupe-only): 15/day for runs dated 2026-12-03 through 2026-12-31, then 10/day from 2027-01-01. Overnight submissions after midnight count toward the new day and must be recorded before the 09:17 daily run. Quality over quantity: never fill the cap with weak roles, and never submit when the best Resume Worded trial targeted OR general score is under 90. Unattended/overnight: anything needing the user's tap or decision (unknown answer, captcha that will not clear, eligibility doubt, Gmail approval) is parked/shelved with a note and the run moves on — never wake or disturb him."""

STANDING_ANSWERS_TEXT = """STANDING APPLICATION ANSWERS (use verbatim; do not ask again):
- Authorized to work in the US -> Yes
- Require sponsorship now or in the future -> Yes
- Eligibility based on a work visa -> No (F-1 student; CPT/OPT work authorization)
- Sponsorship type -> H-1B sponsorship (following post-graduation OPT)
- Can you work full-time (40 hrs/week) during the internship -> Yes (availability only; never claim CPT is approved)
- Prior U.S. Government employment -> No
- Export license -> No
- Alphabet affiliation -> Never worked at Alphabet
- Export-control attestation -> exactly "Not a U.S. person, and not a citizen/PR of Cuba, Iran, North Korea, or Syria." Never pick any other citizenship attestation; stop and ask.
- Salary -> band covering the posted pay without exceeding its top, preferring the lower adjacent band; hourly forms use the posted hourly rate; if no pay is stated ask the user
- Willing to travel -> Yes, at the posted percentage
- Relocation -> willing anywhere in the US; on-site Yes; no location preference
- Temporary housing required -> Yes
- Transportation required -> No
- Term preference -> Both (Spring + Summer)
- Start dates -> December 2026 earliest pre-graduation; June 2027 for post-graduation full-time
- Voluntary/demographic questions -> leave blank when optional; decline only if submission is blocked
- Languages -> English fluent/professional; Hindi native/bilingual
- Backlogs -> none
- Favorite C++ feature -> Smart pointers
- Favorite snack -> Pizza
- How did you hear about this job -> the actual source when known, else "Company Website", else "Other"
- Text message consent -> No; 36-month other-opportunities authorization -> No
- Previously employed -> No; current student -> Yes; graduation May 2027
- Portal accounts, verification, and new applications -> your-email@example.com. Use ASU only for an existing portal account locked to ASU when the identity cannot be switched. Keep voluntary demographic answers blank when optional.
- Sign-in -> always use "Sign in with Google" when offered
- LinkedIn -> linkedin.com/in/your-linkedin; portfolio -> https://your-github-username.github.io/shivam-portfolio-v2/"""


def prompt_block() -> str:
    """Compact criteria + standing answers for any LLM prompt."""
    return f"{CRITERIA_TEXT}\n\n{STANDING_ANSWERS_TEXT}"


# ── Rule 14: deterministic matcher for the standing answers ─────────────────
# Most specific first. Every pattern is applied to a normalised label, so it
# never depends on punctuation or a trailing "?" — and never on the form's
# exact phrasing. Anything not listed here returns None and is left to the LLM.
_STANDING_RULES: list[tuple[re.Pattern, str]] = [
    # "authorized ... without sponsorship" must be answered No, so it runs
    # before the generic authorization rule.
    (
        re.compile(r"(authoriz|eligible|permitted|allowed).*(without|no|not).*sponsor"),
        "No",
    ),
    (
        re.compile(r"(eligibility|authorization|status).*(based|depend).*(work )?visa"),
        "No",
    ),
    (
        re.compile(
            r"(require|need|request).*(visa )?sponsor|sponsorship.*(required|needed)"
        ),
        "Yes",
    ),
    (
        re.compile(r"(authoriz|legally eligible|permitted|allowed|right)\w* .*work"),
        "Yes",
    ),
    (
        re.compile(r"us person|u s person"),
        (
            "Not a U.S. person, and not a citizen/PR of Cuba, Iran, North Korea, or Syria."
        ),
    ),
    (re.compile(r"alphabet"), "Never worked at Alphabet"),
    # Availability only — never "have you worked full-time before".
    (
        re.compile(
            r"(can|could|able|available|willing).*(work|commit).*(full time|fulltime|40 hour)"
        ),
        "Yes",
    ),
    (
        re.compile(
            r"(full time|fulltime|40 hour).*(per week|a week|weekly|hours|schedule|availability)"
        ),
        "Yes",
    ),
    (
        re.compile(
            r"(prior|previous|ever).*(us |u s |federal|government) (employment|employer)"
        ),
        "No",
    ),
    (re.compile(r"export (license|control|authorization)"), "No"),
    (re.compile(r"willing.*travel|open.*travel"), "Yes"),
    (re.compile(r"(willing|open|able|ready).*(relocat|move)"), "Yes"),
    (re.compile(r"temporary housing|housing (required|needed)"), "Yes"),
    (re.compile(r"transportation (required|needed|provided)"), "No"),
    (re.compile(r"term preference|preferred term|which term"), "Both"),
    (re.compile(r"favo(u)?rite c (feature|language|thing)"), "Smart pointers"),
    (re.compile(r"favo(u)?rite snack"), "Pizza"),
    (re.compile(r"how did you (hear|find|learn)"), "Company Website"),
    (re.compile(r"text message|sms"), "No"),
    (re.compile(r"36 month|other opportunit"), "No"),
    (re.compile(r"currently (a )?student|currently enrolled"), "Yes"),
    (re.compile(r"backlog"), "None"),
    (re.compile(r"\benglish\b"), "Fluent / Professional"),
    (re.compile(r"\bhindi\b"), "Native / Bilingual"),
]


def standing_answer_for(label: str) -> str | None:
    """Return the saved standing answer for a free-text form label, else None.

    Only high-precision phrasings are matched: a wrong guess on a work-
    authorization question would be worse than leaving the field to the LLM.
    """
    text = _norm_question(label)
    if not text:
        return None
    for pattern, answer in _STANDING_RULES:
        if pattern.search(text):
            return answer
    return None

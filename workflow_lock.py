"""Workflow lock and 2026-12-28 rules for the General Auto-Apply Bot.

The bot was run from the laptop outside the logged job-application workflow.
Five of the last nine rejected applications (CareSource, ID.me, Vertiv,
Atlas Copco, Genesis AI; four of them Summer 2027 internships) were never
logged in the tracker or the Resume Worded score log.  The bot kept its own
history, allowed Summer 2027 internships as a fallback, allowed reapply after
rejection, used a 90 score floor, and did not use the logged workflow gates.

This module stops that path:

* ``enforce_live_run()`` is called at import time by ``application_identity.py``
  (imported at the top of ``general_auto_apply.py``).  Every live discovery or
  apply run exits before a posting is opened or submitted.  Test scripts and
  ``--dry-run`` runs are not blocked.
* The helper functions below carry the current rules into the criteria gate
  so the old rules cannot come back by accident.

Allowed submission path (logged workflow only):
queue -> Resume Worded targeted >= 92 AND general >= 92 -> tracker row ->
rw_scores.json entry -> job folder -> Gmail only
(sharmashivam15112003@gmail.com).  The bot is not part of that path.
"""
from __future__ import annotations

import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

PHOENIX = timezone(timedelta(hours=-7), "America/Phoenix")
RULES_VERSION = "2026-12-28"
MIN_SCORE = 92
MAX_POSTING_AGE_DAYS = 14
REJECTION_COOLDOWN_DAYS = 60
COMPANY_WINDOW_DAYS = 30
EMAIL_REQUIRED = "sharmashivam15112003@gmail.com"

# Companies rejected 2026-12-15 through 2026-12-28 (UTC date of the latest
# rejection).  2026-12-28 policy: 60-day company cooldown after any rejection.
REJECTED_COMPANIES = (
    (r"\bcoco\b", "2026-12-15"),
    (r"\bg2\b", "2026-12-15"),
    (r"hp iq", "2026-12-15"),
    (r"persona ai", "2026-12-15"),
    (r"samsung", "2026-12-16"),
    (r"\bnissan\b", "2026-12-16"),
    (r"opensesame", "2026-12-19"),
    (r"\btesla\b", "2026-12-16"),
    (r"\bfigure\b", "2026-12-17"),
    (r"brattle", "2026-12-17"),
    (r"fanatics", "2026-12-17"),
    (r"general motors", "2026-12-17"),
    (r"analog devices", "2026-12-17"),
    (r"\bpodium\b", "2026-12-17"),
    (r"ellipsis labs", "2026-12-18"),
    (r"path robotics", "2026-12-18"),
    (r"\bagco\b", "2026-12-19"),
    (r"welo|welocalize", "2026-12-20"),
    (r"relativity", "2026-12-21"),
    (r"shark\s*ninja", "2026-12-21"),
    (r"eyebot", "2026-12-21"),
    (r"roboforce", "2026-12-21"),
    (r"clera|plurall", "2026-12-21"),
    (r"formlabs", "2026-12-22"),
    (r"maxinsights", "2026-12-23"),
    (r"pinterest", "2026-12-23"),
    (r"genentech|roche", "2026-12-23"),
    (r"bot auto", "2026-12-23"),
    (r"\bevio\b", "2026-12-23"),
    (r"\bbny\b", "2026-12-24"),
    (r"lila sciences", "2026-12-24"),
    (r"wayve", "2026-12-24"),
    (r"cloudflare", "2026-12-25"),
    (r"mastercard", "2026-12-25"),
    (r"freeform", "2026-12-25"),
    (r"veeva", "2026-12-26"),
    (r"stubhub", "2026-12-26"),
    (r"caresource", "2026-12-28"),
    (r"id\.?me\b", "2026-12-28"),
    (r"genesis ai", "2026-12-28"),
    (r"atlas copco", "2026-12-28"),
    (r"vertiv", "2026-12-28"),
    (r"commure", "2026-12-28"),
    (r"trimble", "2026-12-28"),
)

_SUMMER_RE = re.compile(
    r"\bsummer\s*(?:20)?2[67]\b|\bsummer\s+(?:intern|interns?hip|co-?op)\b", re.I
)
_SPRING_RE = re.compile(r"\b(?:spring|winter)\s*(?:20)?2[67]\b", re.I)
_INTERN_RE = re.compile(r"\b(?:intern|interns?hip|co-?op)\b", re.I)
_EVERGREEN_RE = re.compile(
    r"\(\s*open\s*\)|\bopen\s+(?:application|role|position|req)\b"
    r"|\bgeneral application\b|\btalent pool\b|\bevergreen\b|\bgeneral interest\b",
    re.I,
)
_DATE_ISO_RE = re.compile(
    r"(?:date\s+posted|posted|published|updated|created)(?:\s+on)?\s*[:\-]?\s*"
    r"(\d{4}-\d{2}-\d{2})",
    re.I,
)
_DATE_TEXT_RE = re.compile(
    r"(?:date\s+posted|posted|published|updated|created)(?:\s+on)?\s*[:\-]?\s*"
    r"([A-Z][a-z]{2,8}\.?\s+\d{1,2},?\s+20\d\d)",
    re.I,
)

LIVE_SCRIPTS = {
    "general_auto_apply.py",
    "run_bot_supervisor.py",
    "overnight_runner.py",
    "external_application_replay.py",
}
TEST_OR_DRY_SCRIPTS = {
    "build_zip.py",
    "dry_run_expanded.py",
    "dry_run_forms.py",
    "dry_run.py",
}


def _today(now=None) -> date:
    moment = now or datetime.now(timezone.utc)
    if isinstance(moment, date) and not isinstance(moment, datetime):
        return moment
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(PHOENIX).date()


def _entry_date(entry: dict):
    raw = str(
        entry.get("timestamp") or entry.get("applied_at")
        or entry.get("date") or entry.get("submitted_at")
        or entry.get("applied_date") or ""
    )[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def rejected_issue(company: str, now=None) -> str:
    """Block companies rejected in the last 60 days (2026-12-28 policy)."""
    text = str(company or "").strip().lower()
    if not text:
        return ""
    today = _today(now)
    for pattern, raw in REJECTED_COMPANIES:
        if not re.search(pattern, text):
            continue
        rejected = date.fromisoformat(raw)
        until = rejected + timedelta(days=REJECTION_COOLDOWN_DAYS)
        if today < until:
            return (
                f"2026-12-28 policy: {company} rejected on {raw}; "
                f"60-day company cooldown runs to {until.isoformat()}."
            )
    return ""


def company_window_issue(company: str, history=None, now=None) -> str:
    """One application per company per 30 days across all role families."""
    key = re.sub(r"[^a-z0-9 ]+", " ", str(company or "").lower()).strip()
    if not key:
        return ""
    today = _today(now)
    cutoff = today - timedelta(days=COMPANY_WINDOW_DAYS)
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "applied").lower() not in (
            "applied", "submitted", "confirmed", "successful",
        ):
            continue
        if key not in re.sub(r"[^a-z0-9 ]+", " ", str(entry.get("company") or "").lower()):
            continue
        applied = _entry_date(entry)
        if applied and cutoff <= applied <= today:
            return (
                f"2026-12-28 policy: {company} already has an application on "
                f"{applied.isoformat()}; one application per company per "
                f"{COMPANY_WINDOW_DAYS} days."
            )
    return ""


def company_issue(company: str, history=None, now=None) -> str:
    return rejected_issue(company, now=now) or company_window_issue(
        company, history=history, now=now
    )


def internship_issue(text: str, title: str = "") -> str:
    """Zero Summer 2027 internships; internships/co-ops must be Spring 2027 CPT."""
    title = str(title or "")
    body = f"{title}\n{text or ''}"
    if _SUMMER_RE.search(title):
        return (
            "2026-12-28 policy: Summer 2027 roles are blocked. Only Spring 2027 "
            "CPT internships/co-ops (max 3/day) and full-time roles starting on "
            "or after June 1, 2027 are eligible."
        )
    if _INTERN_RE.search(title):
        if _SUMMER_RE.search(body):
            return (
                "2026-12-28 policy: zero Summer 2027 internships in every "
                "channel. Only Spring 2027 CPT internships/co-ops are eligible."
            )
        if not _SPRING_RE.search(body):
            return (
                "2026-12-28 policy: internship/co-op term is not verified as "
                "Spring 2027 CPT; skip unless the posting is Spring 2027 "
                "(January to May 2027)."
            )
    elif _SUMMER_RE.search(body) and _INTERN_RE.search(body):
        return (
            "2026-12-28 policy: zero Summer 2027 internships in every channel."
        )
    return ""


def evergreen_issue(title: str) -> str:
    if title and _EVERGREEN_RE.search(str(title)):
        return (
            "2026-12-28 policy: evergreen/open/general/talent-pool posting "
            "with no team or scope; skip."
        )
    return ""


def posting_dates(text: str) -> list[date]:
    body = str(text or "")
    found: list[date] = []
    for match in _DATE_ISO_RE.finditer(body):
        try:
            found.append(date.fromisoformat(match.group(1)))
        except ValueError:
            pass
    for match in _DATE_TEXT_RE.finditer(body):
        raw = re.sub(r"\s+", " ", match.group(1).replace(".", "")).strip()
        for fmt in ("%b %d %Y", "%b %d, %Y", "%B %d %Y", "%B %d, %Y"):
            try:
                found.append(datetime.strptime(raw, fmt).date())
                break
            except ValueError:
                continue
    return found


def posting_age_issue(text: str, now=None) -> str:
    """Hard freshness gate: posting/update age must be 14 days or less."""
    today = _today(now)
    for posted in posting_dates(text):
        age = (today - posted).days
        if age > MAX_POSTING_AGE_DAYS:
            return (
                f"2026-12-28 policy: posting dated {posted.isoformat()} is "
                f"{age} days old (> {MAX_POSTING_AGE_DAYS}-day freshness gate)."
            )
        if age < -1:
            return (
                f"2026-12-28 policy: posting date {posted.isoformat()} is in "
                "the future; verify the date."
            )
    return ""


def posting_date_found(text: str) -> bool:
    return bool(posting_dates(text))


# ── Hard stop for live bot runs ─────────────────────────────────────────────
def is_live_run(argv=None) -> bool:
    argv = [str(arg) for arg in (sys.argv if argv is None else argv)]
    joined = " ".join(argv).replace("\\", "/").lower()
    base = os.path.basename(argv[0] if argv else "").lower()
    if "--dry-run" in argv or "--help" in argv or "-h" in argv:
        return False
    if (
        base.startswith("test_")
        or base in TEST_OR_DRY_SCRIPTS
        or "pytest" in joined
        or "unittest" in joined
    ):
        return False
    if base in LIVE_SCRIPTS:
        return True
    if base in ("-c", "-m", "python", "python3", "python.exe", "python3.exe"):
        stems = {name[:-3] if name.endswith(".py") else name for name in LIVE_SCRIPTS}
        return any(name in joined for name in stems)
    if "general_auto_apply" in joined:
        return True
    return False


def live_run_block() -> str:
    if not is_live_run():
        return ""
    return (
        f"Workflow lock ({RULES_VERSION}): General Auto-Apply Bot live "
        "submissions are disabled. Only the logged workflow may submit "
        "applications. See WORKFLOW_LOCK.md."
    )


def enforce_live_run() -> None:
    if not is_live_run():
        return
    banner = "=" * 72
    print(banner, file=sys.stderr)
    print(
        f"WORKFLOW LOCK ({RULES_VERSION}): General Auto-Apply Bot live "
        "submissions are DISABLED.",
        file=sys.stderr,
    )
    print(
        "Reason: the bot submitted applications outside the logged workflow "
        "(unlogged applications; Summer 2027 internships).",
        file=sys.stderr,
    )
    print(
        "This run is stopped before discovery or submission. Only the logged "
        "workflow may apply. See WORKFLOW_LOCK.md.",
        file=sys.stderr,
    )
    print(banner, file=sys.stderr)
    raise SystemExit(2)


# ── Runtime policy installed into job_criteria (no edits to its big file) ──
_NO_SPONSOR_RE = re.compile(
    r"\b(?:unable|not able|not willing|do not|does not|cannot|can't|will not|won't)\s+"
    r"(?:to\s+)?(?:provide\s+)?(?:visa\s+)?sponsor(?:ship)?\b"
    r"|\bno\s+(?:visa\s+)?sponsor(?:ship)?\b"
    r"|\bwithout\s+(?:visa\s+)?sponsor(?:ship)?\b"
    r"|\bnot (?:able|eligible) to sponsor\b",
    re.I,
)
_POLICY_INSTALLED = False
CRITERIA_UPDATE = """

2026-12-28 WORKFLOW UPDATE — THIS OVERRIDES ANY CONFLICTING RULE ABOVE:
- Zero Summer 2027 internships in every channel. Only Spring 2027 CPT internships/co-ops (max 3/day) and full-time roles starting on or after June 1, 2027.
- 60-day company cooldown after any rejection for all role families; one application per company per 30 days.
- Hard 14-day posting freshness gate; skip evergreen "(Open)", "General application", and "Talent pool" reqs.
- Skip postings that say they cannot sponsor. Under 200 employees need an explicit sponsorship statement; larger companies need a public H-1B record.
- Role groups 1-4 only (hardware automation, robotics software, automation of software, AI). Fit gate: 4 of 5 required qualifications proven and no required item unmet.
- Resume Worded targeted >= 92 AND general >= 92 required before any submit. 15/day is a maximum, not a target.
- Every submission must come from the logged workflow only: queue -> RW 92/92 -> tracker row -> rw_scores.json entry -> job folder -> Gmail only (sharmashivam15112003@gmail.com). The General Auto-Apply Bot is locked and must not submit.
"""


def install_policy() -> None:
    """Apply the 2026-12-28 rules to job_criteria at runtime.

    The bot imports application_identity.py at the top of
    general_auto_apply.py, so this runs before discovery or any apply step.
    job_criteria.py stays untouched on disk; its gate functions and
    CRITERIA_TEXT are wrapped here.
    """
    global _POLICY_INSTALLED
    if _POLICY_INSTALLED:
        return
    try:
        import job_criteria as jc
    except Exception:
        return
    _POLICY_INSTALLED = True
    original_evaluate = jc.evaluate
    original_discovery = jc.discovery_row_issue
    original_employer_cap = jc.employer_cap

    def evaluate(text, *, title="", company="", url="", job_id="", req="",
                 history=None, profile=None, now=None):
        verdict = original_evaluate(
            text, title=title, company=company, url=url, job_id=job_id,
            req=req, history=history, profile=profile, now=now,
        )
        body = f"{title}\n{text or ''}"
        reasons = list(verdict.get("reasons") or [])
        flags = list(verdict.get("flags") or [])
        for issue in (
            live_run_block(),
            internship_issue(text, title),
            evergreen_issue(title),
            posting_age_issue(body, now=now),
            company_issue(company, history=history, now=now),
        ):
            if issue and issue not in reasons:
                reasons.append(issue)
        if _NO_SPONSOR_RE.search(body):
            note = "2026-12-25 policy: posting states no visa sponsorship; skip."
            if note not in reasons:
                reasons.append(note)
        if not posting_date_found(body):
            flags.append(
                "Posting date not found in the text; verify the posting is "
                "14 days old or less before applying."
            )
        verdict["reasons"] = reasons
        verdict["flags"] = flags
        verdict["allowed"] = not reasons
        return verdict

    def discovery_row_issue(row):
        if isinstance(row, dict):
            title = str(row.get("title") or "")
            company = str(row.get("company") or "")
            issue = (
                live_run_block()
                or internship_issue(
                    " ".join(str(row.get(f) or "") for f in
                             ("season_or_start", "why_qualified")),
                    title,
                )
                or company_issue(company)
            )
            if issue:
                return issue
        return original_discovery(row)

    def employer_cap(company, history=None, now=None):
        blocked = company_issue(company, history=history, now=now)
        if blocked:
            return blocked
        return original_employer_cap(company, history=history, now=now)

    jc.evaluate = evaluate
    jc.discovery_row_issue = discovery_row_issue
    jc.employer_cap = employer_cap
    if "2026-12-28 WORKFLOW UPDATE" not in jc.CRITERIA_TEXT:
        jc.CRITERIA_TEXT = jc.CRITERIA_TEXT + CRITERIA_UPDATE

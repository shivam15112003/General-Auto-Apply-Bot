"""Authoritative employer rejections and reviewable retry restrictions."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import re

RESTRICTIONS_PATH = Path(__file__).parent / "others" / "application_restrictions.json"

# A spam-flagged submission is an anti-bot verdict, not a recruiter rejection:
# the employer never received a valid application, so the role may be retried
# later from a clean session. A timed cooldown keeps the bot from hammering the
# same employer while still letting the role come back.
SPAM_COOLDOWN_DAYS = 14


def visible_submission_validation_error(driver):
    """Check for live form errors before accepting an employer receipt."""
    try:
        return driver.execute_script(r"""
const visible = el => {
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && style.visibility === 'visible' &&
        style.opacity !== '0';
};
const invalid = 'input[aria-invalid="true"],select[aria-invalid="true"],' +
    'textarea[aria-invalid="true"],[role="combobox"][aria-invalid="true"]';
if ([...document.querySelectorAll(invalid)].some(el => visible(el) &&
    !el.disabled && el.getAttribute('aria-disabled') !== 'true')) return true;
const message = /required field|this field is required|please enter a valid|could not submit|correct (?:the|these|all) (?:following )?errors/i;
return [...document.querySelectorAll('[role="alert"],.field-error,[data-validation-error]')]
    .some(el => visible(el) && message.test(el.innerText || ''));
""") is True
    except Exception:
        return False


def submission_rejection(text):
    text = str(text or "")
    if re.search(r"your form needs corrections", text, re.I) and re.search(
        r"missing entry for required field", text, re.I
    ):
        return {
            "confirmed": False,
            "outcome": "validation_failed",
            "reason": "Employer rejected this submission because required answers are missing; correct the form before retrying.",
            "retry_allowed": True,
        }
    # Check the anti-spam verdict BEFORE the generic "couldn't submit" match:
    # Ashby's page contains both, and the spam one is the actionable reason.
    if re.search(
        r"flagged as (?:possible )?spam|submission was flagged|possible spam",
        text,
        re.I,
    ):
        return {
            "confirmed": False,
            "outcome": "employer_spam_flag",
            "reason": (
                "Employer anti-spam filter blocked this submission; the "
                "application was not received. Do not resubmit automatically."
            ),
            "retry_allowed": False,
            "cooldown_days": SPAM_COOLDOWN_DAYS,
        }
    negative = re.search(
        r"(?im)^\s*(?:we (?:couldn.t|could not) submit your application|your application (?:has |was )?not (?:been )?submitted)\b",
        text,
    )
    if not negative:
        return None
    cooldown = re.search(r"wait\s+(\d+)\s+months?\s+before\s+reapply", text, re.I)
    return {
        "confirmed": False,
        "outcome": "employer_cooldown" if cooldown else "submission_rejected",
        "reason": text.strip()[:2000],
        "retry_allowed": False,
        "cooldown_months": int(cooldown.group(1)) if cooldown else None,
    }


def _key(company):
    return re.sub(
        r"[^a-z0-9]",
        "",
        re.sub(r"\b(?:inc|llc|ltd|corporation)\b", "", str(company).casefold()),
    )


def restrictions(path=RESTRICTIONS_PATH):
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Application restriction registry must be a list")
    return data


def restricted_companies(path=RESTRICTIONS_PATH):
    active = []
    for row in restrictions(path):
        if not row.get("active", True):
            continue
        until = row.get("until")
        if until and datetime.fromisoformat(
            until.replace("Z", "+00:00")
        ) <= datetime.now(timezone.utc):
            continue
        active.append(row["company"])
    return active


def is_restricted(company, path=RESTRICTIONS_PATH):
    return bool(
        company
        and any(_key(company) == _key(saved) for saved in restricted_companies(path))
    )


def record_restriction(company, url, result, evidence="", path=RESTRICTIONS_PATH):
    # Persist every authoritative "do not retry" verdict, not only month-based
    # cooldowns. Amplify 2026-11-08 answered a re-application with "Candidates
    # may not apply for the same job if they have been rejected within the past
    # 60 days"; without this the pending queue would keep resubmitting it.
    if not company or result.get("outcome") not in (
        "employer_cooldown",
        "submission_rejected",
        "employer_spam_flag",
    ):
        return
    rows = [
        r for r in restrictions(path) if _key(r.get("company", "")) != _key(company)
    ]
    observed = datetime.now(timezone.utc)
    until = None
    cooldown_days = result.get("cooldown_days")
    if cooldown_days:
        # A spam flag is a temporary anti-bot verdict, never a permanent ban.
        until = (observed + timedelta(days=int(cooldown_days))).isoformat()
    elif result.get("cooldown_months"):
        until = (
            observed + timedelta(days=30 * int(result["cooldown_months"]))
        ).isoformat()
    rows.append(
        {
            "company": company,
            "url": url,
            "active": True,
            "until": until,
            "observed_at": observed.isoformat(),
            "cooldown_months": result.get("cooldown_months"),
            "reason": result.get("reason", ""),
            "evidence": evidence,
            "note": (
                "Anti-spam flag: retry this employer only after the cooldown."
                if result.get("outcome") == "employer_spam_flag"
                else "Exact reset date is unknown; review the employer restriction before retrying."
            ),
        }
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, indent=2), encoding="utf-8")

"""Pure-vision external apply driver — eye + brain + hand.

The external route binds one Chrome viewport screenshot and CDP accessibility
snapshot to a local observation broker. Gemini plans actions; the broker rejects
stale/repeated plans, targets browser tabs directly, and uses verified CDP/JS
before OS fallback. Easy Apply retains its existing capture and input policy.

    EYE   — raw browser screenshot with no overlay or DOM annotation
    BRAIN — Gemini reads the screenshot and decides what to do next
    HAND  — local code executes the chosen action via OS-level input
            (Win32 SendInput mouse + keyboard / clipboard paste),
            verified pre-action AND post-action

Workflow per turn:

  1. Foreground browser, capture viewport screenshot
  2. Send screenshot + applicant facts + tailored docs + job context +
     turn history to the browser-driven Gemini session — ask for ordered
     current-screenshot actions as JSON
  3. Parse the JSON actions ({verb, x, y, text?, key?, target_desc,
     reasoning}) and execute them in order
  4. Resolve accessibility refs immediately before each action. Execute through
     CDP/JavaScript first, then OS fallback. Dropdowns always use exact-text
     CDP/JavaScript selection.
  5. After execute: wait for page settle (frame-diff + mutation idle),
     loop back to step 1.
  6. Stop on Gemini DONE (and `looks_like_done` confirms confirmation
     page), Gemini STUCK, or hard-timeout (default 25 turns).

Per-action verification helpers come from `external_apply_som.py`:
  - `_cursor_on_intended_element`  → pre-click cursor-on-target check
  - `_focus_on_intended_element`   → pre-keystroke focus-on-target check
  - `_sendinput_click`, `_sendinput_paste`, `_sendinput_type`
  - `_foreground_browser_global`

The driver assumes the browser is at the production split-screen
left-half. OS-level input goes to the foreground window; the Gemini
browser on the right half stays visible because we never `.maximize()`.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import string
import sys
import tempfile
import time
import traceback
from pathlib import Path
from urllib.parse import urlparse

import external_apply_som as eas  # OS-level helpers + verification
from browser_input_policy import browser_scoped_only, requires_desktop
from external_agent_controller import (
    ExternalAgentController,
    action_boundary,
    execute_browser_key,
    rebind_captured_refs,
    execute_browser_navigation,
    manual_review_reason,
    observe,
)
from external_form_controls import (
    FIELD_QUESTION_JS,
    acknowledge_upload_confirmation,
    is_application_agreement,
    is_final_apply_control,
    attachment_present,
    FormProgressMonitor,
    attach_missing_documents,
    click_element as _click_dom_element,
    execute_background_action,
    fill_element as _fill_dom_element,
    matches_focused_field,
    next_required_field,
    position_focused_field,
    progress_state,
    recover_missing_field,
    required_application_agreements,
    select_option,
)

try:
    import apply_diagnostics as _ad  # screenshot+state dump on STUCK
except Exception:
    _ad = None


# Where to save per-turn screenshots when AUTO_APPLY_VISUAL_TRACE=1.
_TRACE_DIR = Path(__file__).parent / "others" / "visual_trace"


def _credential_values_for_applicant(
    applicant, current_url: str = ""
) -> dict[str, str]:
    """Build local-only credential token values for OS action execution."""
    raw = applicant if isinstance(applicant, dict) else {}
    if not raw:
        try:
            raw = json.loads(
                (Path(__file__).parent / "applicant.json").read_text(encoding="utf-8")
            )
        except Exception:
            raw = {}
    profile = raw.get("profile", {}) or {}
    credentials = raw.get("credentials", {}) or {}
    email = str(profile.get("email") or "").strip()
    new_password = str(credentials.get("new_account_password") or "")
    linkedin_password = str(credentials.get("linkedin_password") or "")
    google_password = str(credentials.get("gmail_password") or "")
    if str((raw.get('google_login') or {}).get('email') or '').casefold() != email.casefold():
        google_password = ''
    stored_email = stored_password = ""
    try:
        from urllib.parse import urlparse
        import account_manager

        host = (urlparse(str(current_url or "")).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        stored = account_manager.get_credential_store().get(host, log=lambda _: None) or {}
        stored_email = str(stored.get("email") or "").strip()
        stored_password = str(stored.get("password") or "")
        if stored_email.casefold() != email.casefold():
            stored_email = stored_password = ''
    except Exception:
        pass
    url_lower = str(current_url or "").lower()
    site_password = stored_password
    if not site_password:
        if "linkedin" in url_lower:
            site_password = linkedin_password
        elif "google" in url_lower or "gmail" in url_lower:
            site_password = google_password
        else:
            site_password = new_password
    return {
        "{{LOGIN_EMAIL}}": stored_email or email,
        "{{SITE_PASSWORD}}": site_password,
        "{{NEW_ACCOUNT_PASSWORD}}": new_password,
        "{{LINKEDIN_PASSWORD}}": linkedin_password,
        "{{GOOGLE_PASSWORD}}": google_password,
    }


def _credential_token_prompt() -> str:
    return (
        "Credentials remain local. Type {{LOGIN_EMAIL}} for email, "
        "{{SITE_PASSWORD}} for an existing site login, and "
        "{{NEW_ACCOUNT_PASSWORD}} in both password fields when creating an "
        "account. Use {{LINKEDIN_PASSWORD}} only on linkedin.com and "
        "{{GOOGLE_PASSWORD}} only on a Google password page. Return the token "
        "literally; the local executor substitutes it."
    )


def _resolve_action_credential_tokens(action: dict, values: dict | None) -> dict:
    resolved = dict(action)
    if str(resolved.get("action") or "").lower() not in ("type", "paste"):
        return resolved
    text_value = str(resolved.get("text") or resolved.get("value") or "")
    for token, secret in (values or {}).items():
        if token in text_value and secret:
            text_value = text_value.replace(token, str(secret))
    if "text" in resolved or "value" not in resolved:
        resolved["text"] = text_value
    else:
        resolved["value"] = text_value
    return resolved


def _store_created_site_credential(
    current_url: str,
    values: dict | None,
    log=print,
    notes: str = "Created and verified by visual external-apply fallback",
) -> bool:
    """Persist a newly created or reset ATS credential without printing it."""
    try:
        from urllib.parse import urlparse
        import account_manager

        host = (urlparse(str(current_url or "")).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        email = str((values or {}).get("{{LOGIN_EMAIL}}") or "")
        password = str((values or {}).get("{{NEW_ACCOUNT_PASSWORD}}") or "")
        if not host or "@" not in email or not password:
            return False
        store_fn = getattr(eas, "_cred_store", None)
        if callable(store_fn):
            return bool(store_fn(host, email, password, log=log))
        account_manager.get_credential_store().save(
            host,
            email,
            password,
            notes=notes,
        )
        log(f"[visual-auth] credentials stored for {host} (values hidden)")
        return True
    except Exception as exc:
        log(f"[visual-auth] credential store unavailable: {type(exc).__name__}")
        return False


_CREATE_ACCOUNT_LABELS = (
    "create account",
    "create an account",
    "create an ibmid",
    "create ibmid",
    "sign up",
    "sign up now",
    "register",
    "register now",
)
_CREATE_ACCOUNT_TARGETS = frozenset(_CREATE_ACCOUNT_LABELS)

_RESET_REFUSED_PHRASES = (
    "couldn't find your account",
    "could not find your account",
    "no account found",
    "not associated with an account",
    "unable to reset your password",
    "email address was not found",
    "is not associated with a candidate account",
)

# Workday answers a rate-limited or temporarily broken reset request with
# "Failed to initiate password reset, please contact administrator". That is
# NOT evidence about the account: Crowe signed in minutes before showing it.
_PASSWORD_RESET_TRANSIENT_PHRASES = (
    "failed to initiate password reset",
    "please contact administrator",
    "please try again later",
    "an error occurred while processing your request",
)


def _password_reset_transient(auth_text: str) -> bool:
    """True when the employer failed the reset request transiently."""
    text = str(auth_text or "").lower()
    return any(phrase in text for phrase in _PASSWORD_RESET_TRANSIENT_PHRASES)


# Password-reset requests already sent per employer host. The recovery loop
# re-enters run_visual_apply for the same job, which restarts the
# function-local counters; without this every outer retry sent the full cap of
# new reset emails again (Tencent 2026-11-08: repeated requests, no mail).
# The totals are also persisted so a supervisor restart cannot re-send them.
_AUTH_RESET_TOTALS_PATH = Path(__file__).parent / "others" / "reset_email_requests.json"
_AUTH_RESET_TOTAL_TTL_SECONDS = 12 * 3600


def _load_reset_request_totals() -> dict[str, int]:
    """Load per-host reset-email totals that survive a bot restart."""
    try:
        data = json.loads(_AUTH_RESET_TOTALS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a missing/corrupt ledger is empty
        return {}
    now = time.time()
    totals: dict[str, int] = {}
    for host, row in data.items() if isinstance(data, dict) else ():
        if not isinstance(row, dict):
            continue
        try:
            total = int(row.get("total") or 0)
            updated = float(row.get("updated_at") or 0)
        except (TypeError, ValueError):
            continue
        if total > 0 and now - updated <= _AUTH_RESET_TOTAL_TTL_SECONDS:
            totals[str(host)] = total
    return totals


def _save_reset_request_totals(totals: dict[str, int]) -> None:
    """Persist the ledger; a failed write must never break the application."""
    try:
        _AUTH_RESET_TOTALS_PATH.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        payload = {
            str(host): {"total": int(total), "updated_at": now}
            for host, total in totals.items()
            if int(total) > 0
        }
        _AUTH_RESET_TOTALS_PATH.write_text(
            json.dumps(payload, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001 - best effort ledger
        pass


_AUTH_RESET_REQUEST_TOTALS: dict[str, int] = _load_reset_request_totals()

# A host whose reset mail never arrives needs the human, not another request
# cycle. Without this marker the 12 h total TTL restarts the whole cap and the
# bot re-sends three reset emails per posting every 12 h forever (Tencent
# 2026-11-12: mail never arrives). A successful sign-in clears the marker.
_AUTH_HUMAN_RECOVERY_PATH = (
    Path(__file__).parent / "others" / "human_recovery_hosts.json"
)
_AUTH_HUMAN_RECOVERY_TTL_SECONDS = 72 * 3600


def _load_human_recovery_hosts() -> dict[str, dict]:
    try:
        data = json.loads(_AUTH_HUMAN_RECOVERY_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a missing/corrupt registry is empty
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    out: dict[str, dict] = {}
    for host, row in data.items():
        if not isinstance(row, dict):
            continue
        try:
            marked_at = float(row.get("marked_at") or 0)
        except (TypeError, ValueError):
            continue
        if marked_at and now - marked_at <= _AUTH_HUMAN_RECOVERY_TTL_SECONDS:
            out[str(host)] = row
    return out


def _save_human_recovery_hosts(hosts: dict[str, dict]) -> None:
    try:
        _AUTH_HUMAN_RECOVERY_PATH.parent.mkdir(parents=True, exist_ok=True)
        _AUTH_HUMAN_RECOVERY_PATH.write_text(
            json.dumps(hosts, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001 - best effort registry
        pass


def mark_human_recovery_host(host: str, reason: str) -> None:
    """Remember that this employer needs the human before another attempt."""
    key = str(host or "").strip().lower()
    if not key:
        return
    hosts = _load_human_recovery_hosts()
    hosts[key] = {"marked_at": time.time(), "reason": str(reason or "")[:300]}
    _save_human_recovery_hosts(hosts)


def clear_human_recovery_host(host: str) -> None:
    key = str(host or "").strip().lower()
    if not key:
        return
    hosts = _load_human_recovery_hosts()
    if hosts.pop(key, None) is not None:
        _save_human_recovery_hosts(hosts)


def human_recovery_reason(host: str) -> str:
    key = str(host or "").strip().lower()
    if not key:
        return ""
    row = _load_human_recovery_hosts().get(key) or {}
    return str(row.get("reason") or "").strip()


def _password_reset_refused(auth_text: str) -> bool:
    """True when the employer refused the reset request itself.

    That answer is about the ACCOUNT (usually: no account for this email),
    not about email delivery, so the recovery must switch to account
    creation instead of retrying Forgot Password or searching Gmail.
    """
    text = str(auth_text or "").lower()
    return any(phrase in text for phrase in _RESET_REFUSED_PHRASES)


def _has_saved_site_credential(current_url: str) -> bool:
    """Return whether the current ATS host has a usable saved login."""
    try:
        from urllib.parse import urlparse
        import account_manager

        host = (urlparse(str(current_url or "")).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        stored = account_manager.get_credential_store().get(host) or {}
        return bool(str(stored.get("email") or "").strip() and stored.get("password"))
    except Exception:
        return False


def _generate_fresh_reset_password(values: dict | None) -> str:
    """Generate a strong reset password distinct from known local passwords."""
    known = {
        str((values or {}).get("{{SITE_PASSWORD}}") or ""),
        str((values or {}).get("{{NEW_ACCOUNT_PASSWORD}}") or ""),
    }
    alphabet = string.ascii_letters + string.digits + "@#$%!-_"
    for _attempt in range(20):
        candidate = (
            secrets.choice(string.ascii_uppercase)
            + secrets.choice(string.ascii_lowercase)
            + secrets.choice(string.digits)
            + secrets.choice("@#$%!")
            + "".join(secrets.choice(alphabet) for _ in range(14))
        )
        if candidate not in known:
            return candidate
    raise RuntimeError("could not generate a distinct reset password")


def _auth_page_snapshot(driver) -> tuple[str, str]:
    try:
        url = str(driver.current_url or "")
    except Exception:
        url = ""
    try:
        text = str(
            driver.execute_script(
                "return (document.body && document.body.innerText) || '';"
            )
            or ""
        )
    except Exception:
        text = ""
    return url, text.lower()


def _is_password_recovery_view(form_state, url, text):
    """A password confirmation label is also normal on signup pages."""
    path = urlparse(url).path.lower()
    return bool(form_state.get("present")) or any(
        phrase in text for phrase in ("reset your password", "set a new password",
                                      "update password", "change password")
    ) or bool(re.search(r"(?:^|/)(?:forgot(?:-?password)?|reset-?password|password-?reset)(?:/|$)", path))


def _new_password_target(driver, token):
    """Classify the verified live input without reading its password."""
    return driver.execute_script(FIELD_QUESTION_JS + r"""
const e=window.__jobTailorGroundedTargets?.[arguments[0]];
if(!e?.isConnected || e.type!=='password')return null;
const name=fieldQuestion(e)||'';
if(e.autocomplete==='current-password'||/\b(?:current|existing|old)\b/i.test(name))return false;
if(e.autocomplete==='new-password'||/\bnew password\b/i.test(name))return true;
const form=e.form||e.closest('form,[role=form],[role=dialog]');
const signup=/create account|sign up|register|reset password/i.test(document.title);
const paired=[...(form||document).querySelectorAll('input[type=password]')]
    .filter(f=>f.getClientRects().length).length>=2;
return paired && (signup || (!!form && /\b(?:confirm|verify)\b/i.test(name)));
""", token)


def _click_visible_auth_control_os(
    driver, labels: tuple[str, ...], log=print, *, browser_only: bool = False
) -> bool:
    """Click a visible auth link/button by text.

    With a real desktop browser window this uses OS mouse input. Headless runs
    (AUTO_APPLY_BROWSER_ONLY=1) have no window to click, so the same visible
    control is clicked through CDP mouse events at its viewport center, with a
    DOM click as the last resort.
    """
    browser_only = browser_only or browser_scoped_only(driver)
    try:
        hit = driver.execute_script(
            r"""
            const wanted = arguments[0].map(x => String(x).trim().toLowerCase());
            const visible = el => {
              const r = el.getBoundingClientRect(), s = getComputedStyle(el);
              return r.width >= 8 && r.height >= 8 && r.bottom > 0 && r.right > 0 &&
                     r.top < innerHeight && r.left < innerWidth &&
                     s.display !== 'none' && s.visibility !== 'hidden';
            };
            const nodes = Array.from(document.querySelectorAll(
              'button,a,[role="button"],input[type="button"],input[type="submit"]'));
            let best = null;
            for (const el of nodes) {
              if (!visible(el)) continue;
              const text = String(el.innerText || el.textContent || el.value ||
                                  el.getAttribute('aria-label') || '').trim();
              const low = text.toLowerCase();
              const rank = wanted.findIndex(x => low === x || low.includes(x));
              if (rank < 0) continue;
              const r = el.getBoundingClientRect();
              const score = rank * 100000 + r.width * r.height;
              if (!best || score < best.score) {
                best = {el, x:r.left+r.width/2, y:r.top+r.height/2,
                        text:text.slice(0,80), score};
              }
            }
            if (!best) return null;
            return arguments[1] ? best.el
                                : {x:best.x, y:best.y, text:best.text};
            """,
            list(labels),
            bool(browser_only),
        )
        if not hit:
            return False
        if browser_only:
            label = ""
            try:
                label = str(
                    driver.execute_script(
                        "const e=arguments[0]; return String(e.innerText||"
                        "e.textContent||e.value||e.getAttribute('aria-label')||'')"
                        ".trim().slice(0,80);",
                        hit,
                    )
                    or ""
                )
            except Exception:
                label = ""
            clicked = False
            try:
                clicked = bool(_click_dom_element(driver, hit))
            except Exception:
                clicked = False
            if not clicked:
                try:
                    driver.execute_script("arguments[0].click();", hit)
                    clicked = True
                except Exception:
                    clicked = False
            if not clicked:
                return False
            log(f"[visual-auth] CDP-clicked {label!r}")
            _wait_for_page_load(
                driver, timeout_s=10.0, log=log, label="auth transition"
            )
            _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
            return True
        vx, vy = int(hit["x"]), int(hit["y"])
        eas._foreground_browser_global(driver)
        sx, sy = _calibrate_viewport_to_screen(driver, vx, vy)
        eas._sendinput_click(sx, sy)
        log(f"[visual-auth] OS-clicked {hit.get('text')!r}")
        _wait_for_page_load(driver, timeout_s=10.0, log=log, label="auth transition")
        _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
        return True
    except Exception as exc:
        log(f"[visual-auth] auth control click failed: {type(exc).__name__}")
        return False


def _gmail_password_reset_link(current_url: str, company: str, log=print) -> str:
    """Return the newest employer password-reset link from the signed-in Gmail.

    Workday emails a reset link instead of showing a same-page form, so the
    visual driver has to read the mailbox itself; the Gemini browser is a
    different Chrome profile and has no Gmail session.
    """
    try:
        from urllib.parse import urlparse

        import gmail_web_reader
    except Exception:
        return ""
    name = str(company or "").replace('"', "").strip()
    if name:
        queries = [
            f'"{name}" (reset OR password) newer_than:1d',
            f'"{name}" newer_than:1d',
        ]
    else:
        queries = ["password reset newer_than:1d"]
    site_host = (urlparse(str(current_url or "")).hostname or "").lower()
    for query in queries:
        try:
            result = gmail_web_reader.read_latest_verification(
                query, timeout=45.0, log=log, company=name
            )
        except Exception as exc:
            log(f"[visual-auth] Gmail reset-link lookup failed: {type(exc).__name__}")
            return ""
        if not result:
            continue
        hay = f"{result.get('subject') or ''}\n{result.get('body') or ''}".lower()
        link = str(result.get("link") or "").strip()
        if not link or "reset" not in hay:
            continue
        link_host = (urlparse(link).hostname or "").lower()
        if (
            site_host
            and link_host
            and not (
                link_host == site_host
                or link_host.endswith("." + site_host)
                or site_host.endswith("." + link_host)
            )
        ):
            log("[visual-auth] Gmail reset link belongs to a different employer")
            continue
        return link
    return ""


def _fill_recovery_point_cdp(driver, point: dict, value: str) -> bool:
    """Fill a recovery field without OS input (headless-safe)."""
    try:
        element = driver.execute_script(
            r"""
            const x=arguments[0], y=arguments[1];
            let el=document.elementFromPoint(x,y);
            if (!el || !/^(INPUT|TEXTAREA)$/.test(el.tagName)) {
              const cands=Array.from(document.querySelectorAll('input,textarea'))
                .filter(e=>{const r=e.getBoundingClientRect();
                  return x>=r.left && x<=r.right && y>=r.top && y<=r.bottom;});
              el=cands[0] || null;
            }
            return el;
            """,
            int(point.get("x", -1)),
            int(point.get("y", -1)),
        )
        if element is None:
            return False
        return bool(_fill_dom_element(driver, element, str(value)))
    except Exception:
        return False


def _registration_identity_missing(driver) -> list[str]:
    """Empty user-name/password/email fields on a visible registration form.

    Taleo's New User Registration page re-renders empty and answers "You must
    enter a user name" whenever Register is clicked before every identity
    field is filled, so the planner's per-turn fills never accumulate
    (Cognizant 2026-11-10). Only pages with two visible password fields count
    as registration forms, so ordinary sign-in pages are unaffected.
    """
    try:
        missing = driver.execute_script(
            r"""
            try {
                var visible = function (el) {
                    if (!el) return false;
                    var r = el.getBoundingClientRect(), s = getComputedStyle(el);
                    if (r.width < 4 || r.height < 4) return false;
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    for (var p = el; p; p = p.parentElement) {
                        var ps = getComputedStyle(p);
                        if (ps.display === 'none' || ps.visibility === 'hidden') return false;
                    }
                    return true;
                };
                var passwords = Array.from(
                    document.querySelectorAll('input[type=password]'))
                    .filter(visible)
                    .filter(function (e) { return !e.disabled; });
                if (passwords.length < 2) return [];
                var fields = Array.from(document.querySelectorAll(
                    'input[type=text],input[type=email],input[type=password],' +
                    'input:not([type])'))
                    .filter(visible)
                    .filter(function (e) { return !e.disabled; });
                var out = [];
                for (var i = 0; i < fields.length; i++) {
                    var e = fields[i];
                    if (String(e.value || '').trim()) continue;
                    var label = '';
                    try {
                        if (e.id) {
                            var l = document.querySelector(
                                'label[for="' + e.id.replace(/"/g, '\\"') + '"]');
                            if (l) label = String(l.innerText || l.textContent || '');
                        }
                    } catch (err) {}
                    if (!label) {
                        label = e.getAttribute('aria-label') || e.placeholder || '';
                    }
                    var ident = [e.id, e.name, label,
                                 e.getAttribute('aria-label') || ''].join(' ');
                    if (!/user ?name|password|e-?mail|login/i.test(ident)) continue;
                    out.push(String(label || e.id || e.name || 'identity field')
                        .replace(/\s+/g, ' ').trim());
                }
                return out;
            } catch (e) { return []; }
            """
        )
    except Exception:
        return []
    return list(missing or []) if isinstance(missing, list) else []


def _derive_registration_username(email: str) -> str:
    """A deterministic user name for employer registration forms.

    Only the email and the new password are stored, so Taleo's "User Name"
    is derived from the email local part.
    """
    local = str(email or "").split("@")[0]
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "", local)
    return cleaned[:30]


_REGISTRATION_FIELD_SCAN_JS = r"""
try {
    var visible = function (el) {
        if (!el) return false;
        var r = el.getBoundingClientRect(), s = getComputedStyle(el);
        if (r.width < 4 || r.height < 4) return false;
        if (s.display === 'none' || s.visibility === 'hidden') return false;
        for (var p = el; p; p = p.parentElement) {
            var ps = getComputedStyle(p);
            if (ps.display === 'none' || ps.visibility === 'hidden') return false;
        }
        return true;
    };
    var passwords = Array.from(
        document.querySelectorAll('input[type=password]'))
        .filter(visible)
        .filter(function (e) { return !e.disabled; });
    if (passwords.length < 2) return [];
    var fields = Array.from(document.querySelectorAll(
        'input[type=text],input[type=email],input[type=password],' +
        'input:not([type])'))
        .filter(visible)
        .filter(function (e) { return !e.disabled; });
    var out = [];
    for (var i = 0; i < fields.length; i++) {
        var e = fields[i];
        var label = '';
        try {
            if (e.id) {
                var l = document.querySelector(
                    'label[for="' + e.id.replace(/"/g, '\\"') + '"]');
                if (l) label = String(l.innerText || l.textContent || '');
            }
        } catch (err) {}
        if (!label) label = e.getAttribute('aria-label') || e.placeholder || '';
        var ident = [e.id, e.name, label,
                     e.getAttribute('aria-label') || ''].join(' ');
        var cls = '';
        if (/re-?enter.*e-?mail|confirm.*e-?mail|e-?mail.*(confirm|again)/i.test(ident)) {
            cls = 'verify_email';
        } else if (/e-?mail/i.test(ident)) {
            cls = 'email';
        } else if (/re-?enter.*password|confirm.*password|password.*(confirm|again)/i.test(ident)) {
            cls = 'verify_password';
        } else if (/password/i.test(ident)) {
            cls = 'password';
        } else if (/user ?name|user ?id|login/i.test(ident)) {
            cls = 'username';
        } else {
            continue;
        }
        out.push({id: e.id || '', name: e.name || '', cls: cls,
                  label: String(label || e.id || e.name || '').replace(/\s+/g, ' ').trim(),
                  filled: !!String(e.value || '').trim()});
    }
    return out;
} catch (e) { return []; }
"""


def _complete_registration_identity_fields(
    driver, credential_values, log=print
) -> list[str]:
    """Fill every empty identity field on a registration form in one pass.

    The planner sees one screenshot at a time, so on a long Taleo registration
    form its per-turn fills never accumulate and Register stays refused
    (Cognizant 2026-11-12). Filling by field role is deterministic.
    """
    values = credential_values or {}
    email = str(values.get("{{LOGIN_EMAIL}}") or "").strip()
    password = str(values.get("{{NEW_ACCOUNT_PASSWORD}}") or "")
    if not email or not password:
        return []
    try:
        fields = driver.execute_script(_REGISTRATION_FIELD_SCAN_JS) or []
    except Exception:
        return []
    if not isinstance(fields, list) or not fields:
        return []
    wanted = {
        "username": _derive_registration_username(email),
        "password": password,
        "verify_password": password,
        "email": email,
        "verify_email": email,
    }
    filled: list[str] = []
    for field in fields:
        if not isinstance(field, dict) or field.get("filled"):
            continue
        cls = str(field.get("cls") or "")
        value = wanted.get(cls)
        if not value:
            continue
        selector = ""
        if field.get("id"):
            selector = "#" + str(field["id"]).replace('"', '\\"')
        elif field.get("name"):
            selector = '[name="' + str(field["name"]).replace('"', '\\"') + '"]'
        if not selector:
            continue
        try:
            ok = driver.execute_script(
                r"""
                var el = document.querySelector(arguments[0]);
                if (!el) return false;
                var value = arguments[1];
                var proto = el.tagName === 'TEXTAREA'
                  ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                var setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                setter.call(el, value);
                el.dispatchEvent(new InputEvent('input', {bubbles: true,
                  inputType: 'insertFromPaste', data: value}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                el.dispatchEvent(new Event('blur', {bubbles: true}));
                return String(el.value || '') === String(value);
                """,
                selector,
                value,
            )
        except Exception:
            ok = False
        if ok:
            filled.append(str(field.get("label") or cls))
    if filled:
        log(
            "[external-auth] filled registration fields deterministically: "
            + ", ".join(filled)
        )
    return filled


def _registration_form_present(driver) -> bool:
    """True when a real registration form is visible (two password fields)."""
    try:
        return bool(
            driver.execute_script(
                "return Array.from(document.querySelectorAll("
                "'input[type=password]')).filter(function(e){"
                "var r=e.getBoundingClientRect();"
                "return r.width>3&&r.height>3&&!e.disabled;}).length>=2;"
            )
        )
    except Exception:
        return False


def _create_account_form_state(driver) -> dict:
    """Describe a visible Create Account form (email + 2 passwords + agree)."""
    try:
        result = driver.execute_script(
            r"""
            const visible = el => {
              if (!el) return false;
              const r = el.getBoundingClientRect(), s = getComputedStyle(el);
              if (r.width < 4 || r.height < 4) return false;
              if (s.display === 'none' || s.visibility === 'hidden') return false;
              for (let p = el; p; p = p.parentElement) {
                const ps = getComputedStyle(p);
                if (ps.display === 'none' || ps.visibility === 'hidden') return false;
              }
              return true;
            };
            const byAid = aid => Array.from(document.querySelectorAll(
              '[data-automation-id="' + aid + '"]')).filter(visible);
            const emails = byAid('email').filter(e => e.type !== 'hidden');
            const passwords = byAid('password').filter(
              e => String(e.type || '').toLowerCase() === 'password');
            const verifies = byAid('verifyPassword');
            const boxes = byAid('createAccountCheckbox');
            const submits = Array.from(document.querySelectorAll(
              'button[data-automation-id="createAccountSubmitButton"]')).filter(visible);
            if (!emails.length || passwords.length < 1 || !verifies.length) {
              return {present: false};
            }
            const email = emails[emails.length - 1];
            const password = passwords[0];
            const verify = verifies[verifies.length - 1];
            const box = boxes.length ? boxes[boxes.length - 1] : null;
            const submit = submits.length
              ? submits[submits.length - 1]
              : Array.from(document.querySelectorAll('button,[role="button"]'))
                  .filter(visible)
                  .filter(e => /^create account$/i.test(
                    String(e.innerText || e.textContent || '').trim()))
                  .pop();
            return {present: true,
                    email: String(email.value || ''),
                    passwordFilled: !!password.value,
                    verifyFilled: !!verify.value,
                    checked: box ? !!box.checked : true,
                    hasBox: !!box,
                    hasSubmit: !!submit,
                    emailId: email.id, passwordId: password.id,
                    verifyId: verify.id, boxId: box ? box.id : '',
                    submitAid: submit ? (submit.getAttribute('data-automation-id') || '') : ''};
            """
        )
        return result if isinstance(result, dict) else {"present": False}
    except Exception:
        return {"present": False}


def _complete_create_account_form(driver, credential_values, log=print) -> bool:
    """Fill and submit a visible Create Account form once (headless-safe).

    Workday renders the native checkbox at opacity:0 and covers the submit
    button with a click_filter overlay, so OS/CDP coordinate clicks are
    refused. Filling through the native value setter and clicking the label
    and submit button through the DOM is the reliable path.
    """
    values = credential_values or {}
    email = str(values.get("{{LOGIN_EMAIL}}") or "")
    password = str(values.get("{{NEW_ACCOUNT_PASSWORD}}") or "")
    if not email or not password:
        return False
    state = _create_account_form_state(driver)
    if not state.get("present") or not state.get("hasSubmit"):
        return False
    try:
        filled = driver.execute_script(
            r"""
            const args = arguments[0];
            const set = (el, value) => {
              if (!el) return false;
              const proto = el.tagName === 'TEXTAREA'
                ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
              const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
              setter.call(el, value);
              el.dispatchEvent(new InputEvent('input', {bubbles: true,
                inputType: 'insertFromPaste', data: value}));
              el.dispatchEvent(new Event('change', {bubbles: true}));
              return String(el.value || '') === String(value);
            };
            const email = document.getElementById(args.emailId);
            const password = document.getElementById(args.passwordId);
            const verify = document.getElementById(args.verifyId);
            const okEmail = set(email, args.email);
            const okPassword = set(password, args.password);
            const okVerify = set(verify, args.password);
            let checked = args.checked;
            if (args.boxId) {
              const box = document.getElementById(args.boxId);
              if (box && !box.checked) {
                const label = document.querySelector('label[for="' + args.boxId + '"]');
                (label || box).click();
                checked = !!box.checked;
              }
            }
            return {okEmail: okEmail, okPassword: okPassword,
                    okVerify: okVerify, checked: checked};
            """,
            {
                "emailId": state.get("emailId"),
                "passwordId": state.get("passwordId"),
                "verifyId": state.get("verifyId"),
                "boxId": state.get("boxId"),
                "email": email,
                "password": password,
                "checked": bool(state.get("checked")),
            },
        )
    except Exception as exc:
        log(f"[visual-auth] create-account fill failed: {type(exc).__name__}")
        return False
    if not all((filled or {}).get(key) for key in ("okEmail", "okPassword", "okVerify")):
        return False
    time.sleep(0.4)
    try:
        clicked = driver.execute_script(
            r"""
            const aid = arguments[0];
            const visible = el => {
              if (!el) return false;
              const r = el.getBoundingClientRect(), s = getComputedStyle(el);
              if (r.width < 4 || r.height < 4) return false;
              if (s.display === 'none' || s.visibility === 'hidden') return false;
              for (let p = el; p; p = p.parentElement) {
                const ps = getComputedStyle(p);
                if (ps.display === 'none' || ps.visibility === 'hidden') return false;
              }
              return true;
            };
            let submit = null;
            if (aid) {
              const cands = Array.from(document.querySelectorAll(
                'button[data-automation-id="' + aid + '"]')).filter(visible);
              submit = cands.length ? cands[cands.length - 1] : null;
            }
            if (!submit) {
              submit = Array.from(document.querySelectorAll('button,[role="button"]'))
                .filter(visible)
                .filter(e => /^create account$/i.test(
                  String(e.innerText || e.textContent || '').trim())).pop();
            }
            if (!submit) return false;
            submit.scrollIntoView({block: 'center'});
            submit.click();
            return true;
            """,
            state.get("submitAid") or "",
        )
    except Exception as exc:
        log(f"[visual-auth] create-account submit failed: {type(exc).__name__}")
        return False
    if not clicked:
        return False
    log(
        "[visual-auth] submitted the create-account form deterministically "
        f"(checked={bool((filled or {}).get('checked'))})"
    )
    return True


def _normalize_separate_country_phone(driver, log=print) -> bool:
    """Strip a repeated country code from a Workday phone field.

    Workday keeps the country phone code in its own multiselect widget. When
    the phone input repeats it ("+1 (480) ...") the field is marked invalid
    and Save and Continue never passes (live 2026-11-06, Crowe). Rewrite the
    national digits only when the field is invalid or starts with the code.
    """
    try:
        result = driver.execute_script(
            r"""
            const visible = el => {
              if (!el) return false;
              const r = el.getBoundingClientRect(), s = getComputedStyle(el);
              if (r.width < 4 || r.height < 4) return false;
              if (s.display === 'none' || s.visibility === 'hidden') return false;
              for (let p = el; p; p = p.parentElement) {
                const ps = getComputedStyle(p);
                if (ps.display === 'none' || ps.visibility === 'hidden') return false;
              }
              return true;
            };
            const containers = Array.from(document.querySelectorAll(
              '[data-automation-id="multiSelectContainer"]')).filter(visible);
            let code = '';
            for (const c of containers) {
              const m = String(c.innerText || '').match(/\(\+(\d+)\)/);
              if (m) { code = m[1]; break; }
            }
            if (!code) return {changed: false, reason: 'no country code widget'};
            const phones = Array.from(document.querySelectorAll(
              'input[type="tel"],input[id*="phoneNumber"],input[name*="phoneNumber"]'))
              .filter(visible);
            for (const el of phones) {
              const value = String(el.value || '').trim();
              if (!value) continue;
              const invalid = el.getAttribute('aria-invalid') === 'true';
              const startsWithCode = new RegExp('^\\+?' + code + '(?![0-9])')
                .test(value);
              if (!invalid && !startsWithCode) continue;
              let digits = value.replace(/[^\d]/g, '');
              if (digits.startsWith(code) && digits.length > code.length + 6) {
                digits = digits.slice(code.length);
              }
              if (!digits) continue;
              const proto = HTMLInputElement.prototype;
              const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
              setter.call(el, digits);
              el.dispatchEvent(new InputEvent('input', {bubbles: true,
                inputType: 'insertFromPaste', data: digits}));
              el.dispatchEvent(new Event('change', {bubbles: true}));
              return {changed: true, code: code, to: digits};
            }
            return {changed: false, reason: 'no phone value'};
            """
        )
    except Exception:
        return False
    if isinstance(result, dict) and result.get("changed"):
        log(
            "[visual-form] phone number normalized for the separate country "
            f"code +{result.get('code')} (digits only)"
        )
        return True
    return False


def _wait_for_password_reset_page(driver, timeout_s: float = 12.0) -> bool:
    """Wait for a Forgot Password click to reach a reset/recovery state.

    ``document.readyState`` is already complete on SPA login pages, so the
    generic load waiter returns before their client-side route changes. Polling
    the actual URL/text prevents the controller from clicking the same Forgot
    Password link once per visual turn while the transition is still pending.
    """
    deadline = time.time() + max(0.0, float(timeout_s))
    while time.time() < deadline:
        url, text = _auth_page_snapshot(driver)
        low_url = url.lower()
        if (
            _password_recovery_form_state(driver).get("present")
            or any(
                token in low_url
                for token in ("forgot", "reset-password", "password-reset", "recover")
            )
            or any(
                phrase in text
                for phrase in (
                    "reset your password",
                    "set a new password",
                    "new password",
                    "confirm password",
                    "check your email",
                    "verification code",
                )
            )
        ):
            return True
        time.sleep(0.2)
    return False


def _password_recovery_form_state(driver) -> dict:
    """Describe a visible same-page Forgot/Reset Password form, if any.

    Many SPA career sites keep the login URL and replace only the form body.
    Text/URL-only detection therefore misses the recovery destination.  The
    normal sign-in form (one email + one password) is deliberately excluded.
    """
    try:
        result = driver.execute_script(
            r"""
                const visible = el => {
                  if (!el) return false;
                  const r=el.getBoundingClientRect(), s=getComputedStyle(el);
                  return r.width>=8 && r.height>=8 && r.bottom>0 && r.right>0 &&
                         r.top<innerHeight && r.left<innerWidth &&
                         s.display!=='none' && s.visibility!=='hidden';
                };
                const center = el => {
                  const r=el.getBoundingClientRect();
                  return {x:Math.round(r.left+r.width/2),
                          y:Math.round(r.top+r.height/2),
                          value:String(el.value||'')};
                };
                const inputs=Array.from(document.querySelectorAll('input')).filter(visible);
                const isEmail=el => {
                  const h=[el.type,el.name,el.id,el.placeholder,
                           el.getAttribute('autocomplete'),el.getAttribute('aria-label')]
                          .join(' ').toLowerCase();
                  return /email|e-mail|username/.test(h) && el.type!=='password';
                };
                const isPassword=el =>
                  String(el.type||'').toLowerCase()==='password';
                // Workday keeps every auth panel mounted at once (Sign In,
                // Create Account, Forgot Password). Inspect each panel on its
                // own; scanning the first email input in the document picked
                // the covered Create Account form and looped Sign In forever
                // (Tencent 2026-11-09).
                const roots=[];
                for (const el of inputs) {
                  if (!isEmail(el) && !isPassword(el)) continue;
                  const root=el.closest('form,[role="dialog"],[aria-modal="true"]')
                             || el.parentElement;
                  if (root && roots.indexOf(root)===-1) roots.push(root);
                }
                for (const root of roots) {
                  // Workday's Create Account page also has two password fields
                  // and "Verify New Password", but it is not a recovery form.
                  // Its dedicated controls are the reliable discriminator.
                  if (root.querySelector(
                        '[data-automation-id="createAccountCheckbox"],' +
                        '[data-automation-id="createAccountSubmitButton"]')) {
                    continue;
                  }
                  const local=inputs.filter(el => root.contains(el));
                  const emails=local.filter(isEmail);
                  const passwords=local.filter(isPassword);
                  if(emails.length && passwords.length >= 2 && [...root.querySelectorAll(
                      'button,[role="button"],input[type=submit]')].some(e=>visible(e)&&
                      /^(?:create (?:an )?account|sign up|register)$/i.test(
                        (e.innerText||e.value||e.getAttribute('aria-label')||'').trim())))continue;
                  const text=String(root.innerText||'')
                             .toLowerCase().replace(/\s+/g,' ');
                  const recovery=/forgot password|reset password|recover password|new password|confirm password/.test(text);
                  // Exclude the ordinary login form even when its footer
                  // contains a "Forgot password?" link.
                  const present=recovery &&
                    ((emails.length && !passwords.length) || passwords.length>=2);
                  if (!present) continue;
                  // A covered panel is not the active view: its first field
                  // must be the topmost element at its own center.
                  const seed=emails[0]||passwords[0];
                  const seedCenter=center(seed);
                  const hit=document.elementFromPoint(seedCenter.x, seedCenter.y);
                  if (!hit || !root.contains(hit)) continue;
                  const buttons=Array.from(root.querySelectorAll(
                    'button,[role="button"],input[type="submit"],input[type="button"]')).filter(visible);
                  let submit=null;
                  for (const el of buttons) {
                    const label=String(el.innerText||el.textContent||el.value||
                                       el.getAttribute('aria-label')||'').trim();
                    const low=label.toLowerCase();
                    if (/back|cancel|sign in|create account|sign up/.test(low)) continue;
                    if (/send|continue|next|reset|submit|verify/.test(low) || el.type==='submit') {
                      submit={...center(el), text:label.slice(0,80)};
                      break;
                    }
                  }
                  return {
                    present:true,
                    phase:passwords.length>=2?'new_password':'email',
                    email:emails[0]?center(emails[0]):null,
                    passwords:passwords.slice(0,2).map(center),
                    submit:submit,
                    text:text.slice(0,240)
                  };
                }
                return {present:false};
                """
        )
        return result if isinstance(result, dict) else {"present": False}
    except Exception:
        return {"present": False}


def _click_auth_viewport_point_os(
    driver, point: dict, log=print, *, browser_only: bool = False
) -> bool:
    browser_only = browser_only or browser_scoped_only(driver)
    try:
        vx, vy = int(point.get("x", -1)), int(point.get("y", -1))
        if vx < 0 or vy < 0:
            return False
        if browser_only:
            params = {"x": vx, "y": vy, "button": "left", "clickCount": 1}
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent", {"type": "mousePressed", **params}
            )
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent", {"type": "mouseReleased", **params}
            )
            log(f"[visual-auth] CDP-clicked recovery submit {point.get('text', '')!r}")
            _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
            return True
        eas._foreground_browser_global(driver)
        sx, sy = _calibrate_viewport_to_screen(driver, vx, vy)
        eas._sendinput_click(sx, sy)
        log(f"[visual-auth] OS-clicked recovery submit {point.get('text', '')!r}")
        _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
        return True
    except Exception as exc:
        log(f"[visual-auth] recovery submit click failed: {type(exc).__name__}")
        return False


def _advance_password_recovery_form_dom(
    driver, credential_values: dict, log=print
) -> bool:
    """Fill and submit a recovery step by element, not viewport coordinates.

    Workday's reset form often extends below the fold, so the viewport-based
    submit scan returns None and the form never advances. Filling through the
    native setter and clicking the button element after scrollIntoView works
    headless and off-screen.
    """
    values = credential_values or {}
    email = str(values.get("{{LOGIN_EMAIL}}") or "")
    password = str(values.get("{{NEW_ACCOUNT_PASSWORD}}") or "")
    try:
        result = driver.execute_script(
            r"""
            const visible = el => {
              if (!el) return false;
              const r = el.getBoundingClientRect(), s = getComputedStyle(el);
              if (r.width < 8 || r.height < 8) return false;
              if (s.display === 'none' || s.visibility === 'hidden') return false;
              for (let p = el; p; p = p.parentElement) {
                const ps = getComputedStyle(p);
                if (ps.display === 'none' || ps.visibility === 'hidden') return false;
              }
              return true;
            };
            const label = el => String(el.innerText || el.textContent ||
              el.value || el.getAttribute('aria-label') || '')
              .replace(/\s+/g, ' ').trim();
            const set = (el, value) => {
              if (!el) return false;
              const proto = el.tagName === 'TEXTAREA'
                ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
              const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
              setter.call(el, value);
              el.dispatchEvent(new InputEvent('input', {bubbles: true,
                inputType: 'insertFromPaste', data: value}));
              el.dispatchEvent(new Event('change', {bubbles: true}));
              return String(el.value || '') === String(value);
            };
            const inputs = Array.from(document.querySelectorAll('input')).filter(visible);
            const passwords = inputs.filter(
              e => String(e.type || '').toLowerCase() === 'password');
            const emails = inputs.filter(el => {
              const h = [el.type, el.name, el.id, el.placeholder,
                         el.getAttribute('autocomplete'),
                         el.getAttribute('aria-label')].join(' ').toLowerCase();
              return /email|e-mail|username/.test(h) && el.type !== 'password';
            });
            const phase = passwords.length >= 2 ? 'new_password' : 'email';
            let filled = true;
            if (phase === 'new_password') {
              filled = set(passwords[0], arguments[0]) &&
                       set(passwords[1], arguments[0]);
            } else if (emails.length) {
              filled = set(emails[0], arguments[1]);
            }
            const seed = passwords[0] || emails[0];
            if (!seed) return {ok: false, reason: 'no recovery field'};
            const root = seed.closest('form,[role="dialog"],[aria-modal="true"]')
                         || document.body;
            const buttons = Array.from(root.querySelectorAll(
              'button,[role="button"],input[type="submit"],input[type="button"]'))
              .filter(visible);
            let submit = null;
            for (const el of buttons) {
              const low = label(el).toLowerCase();
              if (/back|cancel|sign in|create account|sign up/.test(low)) continue;
              if (/send|continue|next|reset|submit|verify/.test(low) ||
                  el.type === 'submit') { submit = el; break; }
            }
            if (!submit) return {ok: false, reason: 'no recovery submit'};
            submit.scrollIntoView({block: 'center'});
            submit.click();
            return {ok: filled, phase: phase, submit: label(submit).slice(0, 60)};
            """,
            password,
            email,
        )
    except Exception as exc:
        log(f"[visual-auth] recovery DOM step failed: {type(exc).__name__}")
        return False
    if not (result or {}).get("ok"):
        log(
            "[visual-auth] recovery DOM step did not complete: "
            f"{(result or {}).get('reason') or 'fill mismatch'}"
        )
        return False
    log(
        "[visual-auth] DOM-filled and submitted recovery step "
        f"{(result or {}).get('phase')!r} via {(result or {}).get('submit')!r}"
    )
    _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
    return True


def _advance_password_recovery_form_os(
    driver,
    state: dict,
    credential_values: dict,
    log=print,
    *,
    browser_only: bool = False,
) -> bool:
    """Fill and submit one deterministic same-page password-recovery step."""
    if not state.get("present"):
        return False
    if browser_only or not state.get("submit"):
        # Headless runs have no OS input, and the submit button may sit below
        # the fold where the viewport scan cannot see it. Use the DOM path.
        return _advance_password_recovery_form_dom(driver, credential_values, log=log)
    phase = str(state.get("phase") or "")
    if phase == "email":
        field = state.get("email") or {}
        email = str((credential_values or {}).get("{{LOGIN_EMAIL}}") or "")
        if not email:
            return False
        if not _value_already_matches(str(field.get("value") or ""), email):
            if browser_only:
                ok, message = (
                    (
                        True,
                        "browser field value verified",
                    )
                    if _fill_recovery_point_cdp(driver, field, email)
                    else (
                        False,
                        "CDP email fill failed",
                    )
                )
            else:
                ok, message = _execute_paste(
                    driver,
                    {
                        "action": "paste",
                        "x": field.get("x"),
                        "y": field.get("y"),
                        "text": email,
                    },
                    log,
                )
            if not ok:
                log(f"[visual-auth] recovery email fill failed: {message}")
                return False
    elif phase == "new_password":
        password = str((credential_values or {}).get("{{NEW_ACCOUNT_PASSWORD}}") or "")
        fields = list(state.get("passwords") or [])[:2]
        if not password or len(fields) < 2:
            return False
        for field in fields:
            if _value_already_matches(str(field.get("value") or ""), password):
                continue
            ok, message = (
                (True, "browser field value verified")
                if browser_only and _fill_recovery_point_cdp(driver, field, password)
                else (
                    (False, "CDP password fill failed")
                    if browser_only
                    else _execute_type(
                        driver,
                        {
                            "action": "type",
                            "x": field.get("x"),
                            "y": field.get("y"),
                            "text": password,
                        },
                        log,
                    )
                )
            )
            if not ok:
                log(f"[visual-auth] recovery password fill failed: {message}")
                return False
    else:
        return False
    return _click_auth_viewport_point_os(
        driver, state["submit"], log=log, browser_only=browser_only
    )


def _visual_page_fingerprint(driver) -> str:
    """Geometry/state fingerprint used to decide when a fresh image is needed."""
    try:
        raw = driver.execute_script(
            r"""
            const vis = el => {
              const r=el.getBoundingClientRect(), s=getComputedStyle(el);
              return r.width>3 && r.height>3 && s.display!=='none' &&
                     s.visibility!=='hidden' && r.bottom>0 && r.top<innerHeight;
            };
            const controls = Array.from(document.querySelectorAll(
              'input,select,textarea,button,a,[role="button"],[role="dialog"],[role="listbox"],[role="option"]'))
              .filter(vis).slice(0,160).map(el => {
                const r=el.getBoundingClientRect();
                const field = /^(INPUT|SELECT|TEXTAREA)$/.test(el.tagName);
                return [el.tagName, el.type||'', el.getAttribute('role')||'',
                        el.id||'', el.getAttribute('name')||'',
                        !!el.disabled, el.getAttribute('aria-expanded')||'',
                        Math.round(r.left/4),Math.round(r.top/4),
                        Math.round(r.width/4),Math.round(r.height/4),
                        String((field ? el.getAttribute('aria-label') : el.innerText)||'').trim().slice(0,40)];
              });
            // Field values and text-only validation changes do not invalidate coordinates.
            return JSON.stringify({u:location.href,t:document.title,
              y:Math.round(scrollY/4),w:innerWidth,h:innerHeight,c:controls});
            """
        )
        return hashlib.sha1(str(raw or "").encode("utf-8", errors="ignore")).hexdigest()
    except Exception:
        return ""


# ──────────────────────────────────────────────────────────────────────────
# Action schema returned by Gemini
# ──────────────────────────────────────────────────────────────────────────
#
#   {
#     "action": "click" | "type" | "paste" | "scroll" | "key" |
#               "done"  | "stuck",
#     "x": <viewport pixel int>,        # for click/type/paste only
#     "y": <viewport pixel int>,        # for click/type/paste only
#     "text": "<value to type/paste>",  # for type/paste only
#     "key":  "tab|enter|esc|...",      # for key only
#     "scroll_direction": "up|down",    # for scroll only
#     "scroll_amount":   <pixels>,      # for scroll only (default 400)
#     "scroll_target":   "modal|page",  # for scroll only
#     "target_desc": "<what you intended, e.g. 'Email input'>",
#     "reasoning":   "<one sentence>"
#   }
#
# Coordinates are viewport pixels in the screenshot you sent.
# ──────────────────────────────────────────────────────────────────────────


# Raised 6 → 12 with adaptive zoom-out (user 2026-06-12): a zoomed-out page
# shows 2x+ more fields per screenshot, so Gemini batches more actions/turn.
_MAX_SCREENSHOT_ACTIONS = int(os.environ.get("AUTO_APPLY_VISUAL_MAX_ACTIONS", "12"))

# Adaptive zoom-out (user 2026-06-12): shrink the page so MORE form fields —
# ideally the WHOLE page — fit in ONE screenshot, cutting turn count.
# READABILITY FLOOR (user 2026-06-12: "too much zoom-out also makes it hard for
# GEMINI to SEE the screen"). Zooming below this makes the labels/values in the
# 960px-wide screenshot too small for the vision model to read reliably —
# Gemini then mis-reads fields and mis-targets pixels. So 0.6 is the smallest
# zoom we apply on clean (CDP/JS) hosts: still ~1.7x more content per shot, but
# text stays legible.
_ZOOM_ENABLED = os.environ.get("AUTO_APPLY_VISUAL_ZOOM", "1") != "0"
# SINGLE CONSTANT zoom-out for BOTH OS-level and clean CDP/JS hosts (user
# 2026-06-13: "find a constant zoom out such that Gemini sees the screen AND
# OS-level can happen; once zoomed out, remain at that percent until the
# application is submitted — don't zoom in again or zoom out more").
#
# WHY 0.67 (research-backed 2026-06-13):
#   * Microsoft/Azure OCR needs text >= ~12px tall on a 1024x768 image (~8pt at
#     150 DPI) to extract reliably; vision LLMs (GPT-4o / Gemini) "cannot be
#     relied upon for pixel-level precision" and degrade on fine detail.
#   * On the ~960px split-screen viewport, typical 14-16px form text rendered at
#     0.67 stays ~9-11px — at/above the legibility floor, so Gemini still READS
#     labels/values. Below ~0.6 small labels fall under the floor → Gemini
#     mis-reads fields (the "zoom out → Gemini can't see" failure the user hit).
#   * A 40px button at 0.67 renders ~27px (~2.8% of the viewport width = ~28
#     normalized units) — a comfortable OS-level SendInput target.
# So 0.67 is the smallest zoom that keeps BOTH vision legibility AND OS-click
# accuracy. We use the SAME value everywhere so the page never changes zoom
# between turns/hosts.
_ZOOM_CONSTANT = float(os.environ.get("AUTO_APPLY_VISUAL_ZOOM_CONST", "0.67"))
# Back-compat aliases — both now resolve to the single constant so no caller
# applies a different level.
_ZOOM_MIN = float(os.environ.get("AUTO_APPLY_VISUAL_ZOOM_MIN", str(_ZOOM_CONSTANT)))
_ZOOM_MIN_OS = float(
    os.environ.get("AUTO_APPLY_VISUAL_ZOOM_MIN_OS", str(_ZOOM_CONSTANT))
)

# One current-form viewport is the default for external applications only.
# Explicit FULLPAGE=1 overrides retain focused multi-section capture.
_FULLPAGE_ENABLED = os.environ.get("AUTO_APPLY_VISUAL_FULLPAGE", "0") != "0"
# Optional multi-section mode sends at most three sections per ask by default.
_FULLPAGE_MAX_SEGMENTS_PER_ASK = max(
    2,
    int(
        os.environ.get(
            "AUTO_APPLY_VISUAL_FULLPAGE_SEGMENTS",
            "3",
        )
    ),
)
# Preserve Easy Apply's existing modal capture and segment budget.
_EA_FULLPAGE_ENABLED = os.environ.get("AUTO_APPLY_EA_VISUAL_FULLPAGE", "1") != "0"
_EA_FULLPAGE_MAX_SEGMENTS_PER_ASK = max(
    2,
    int(
        os.environ.get(
            "AUTO_APPLY_VISUAL_FULLPAGE_SEGMENTS",
            os.environ.get("AUTO_APPLY_VISUAL_FULLPAGE_HARD_MAX_SEGMENTS", "40"),
        )
    ),
)
# Deterministic non-text setup before an external screenshot (CTA detection and
# document upload only). Profile text/radio/select actions stay in the raw-
# screenshot OS loop so no SOM annotation is ever created.
# Input-cascade order: CDP/JavaScript first for speed and stable targeting,
# with verified OS SendInput as fallback. The environment override remains for
# sites that explicitly require OS-first behavior.
_CDP_INPUT_PRIMARY = False
# Dynamic by default: keep scrolling screenshot-by-screenshot until the whole
# page is covered. This is only a runaway safety guard for broken infinite
# scroll pages, not a planned screenshot count.
_FULLPAGE_HARD_MAX_SEGMENTS = int(
    os.environ.get("AUTO_APPLY_VISUAL_FULLPAGE_HARD_MAX_SEGMENTS", "40")
)
# Gemini Web currently accepts at most 10 attachments in one message. Keep the
# limit explicit and non-overridable above 10; tall pages are packed into
# labeled collage attachments rather than truncated.
_GEMINI_MAX_IMAGE_ATTACHMENTS = min(
    10, max(1, int(os.environ.get("AUTO_APPLY_GEMINI_MAX_IMAGES", "10")))
)
# Settle caps for the adaptive post-action wait. These are MAXIMUMS, not
# fixed sleeps: _settle_after_action returns the moment the DOM goes quiet
# (no mutations for _SETTLE_QUIET_MS), so the next screenshot fires
# immediately after the page stops changing. User 2026-06-11: "take ss
# immediately as soon as page gets settled from previous web action".
_FAST_ACTION_SETTLE_SECONDS = float(
    os.environ.get("AUTO_APPLY_VISUAL_SETTLE_FAST_S", "0.8")
)
# Cap for post-navigation settles (after a click that changes the page/opens a
# tab). Lowered 2.0 -> 1.2 (user 2026-06-13: "make the loop fast"): this is a
# MAXIMUM, not a fixed wait — the adaptive settle still returns the instant the
# DOM goes quiet (~150ms) on a calm page. 1.2s leaves enough ceiling for a real
# navigation to commit while no longer holding the screenshot for a full 2s on
# pages that keep mutating. Tunable via AUTO_APPLY_VISUAL_SETTLE_PAGE_S.
_PAGE_CHANGE_SETTLE_SECONDS = float(
    os.environ.get("AUTO_APPLY_VISUAL_SETTLE_PAGE_S", "1.2")
)
_SETTLE_QUIET_MS = int(os.environ.get("AUTO_APPLY_VISUAL_SETTLE_QUIET_MS", "150"))


def _easy_apply_step_signature(driver) -> str:
    """Best-effort Easy Apply modal step signature for OS→deterministic handoff."""
    try:
        import easy_apply_driver as _ead

        try:
            _ead._switch_to_easy_apply_form_context(driver)
            try:
                driver.execute_script(_ead._DEEP_EASY_APPLY_SURFACE_JS)
            except Exception:
                pass
            return _ead._easy_apply_step_signature(driver) or ""
        finally:
            try:
                driver.switch_to.default_content()
            except Exception:
                pass
    except Exception:
        return ""


_HEADLESS_PROMPT_HEADER = """You are filling a job application in HEADLESS Chrome.
Use only the attached browser-page screenshots, current accessibility/DOM targets,
and the verified applicant/resume facts. There is no visible desktop window.
Available actions use browser-scoped CDP, JavaScript, WebDriver or MCP only.
Never request OS input, native dialogs, desktop screenshots, clipboard access,
window activation, physical mouse clicks or desktop keyboard shortcuts.
Always use method="cdp", even when a previous browser action failed. Re-observe
the page and retry a corrected target; do not repeat stale coordinates.
{action_sequence_rule}
Dropdowns must use exact visible option text and uploads must use provided files.
Return exactly one JSON object {"actions":[...]} without markdown or prose.
Each action has action, target_desc, optional ref, method="cdp", x/y (normalized
0..1000), screen (1-based attached panel), text, key, scroll_direction,
scroll_amount, scroll_target, or file as appropriate. Supported actions: click,
type, paste, select, scroll, key, upload, browser_autofill, verify, switch_tab,
open_tab, close_tab, done, stuck. Never invent facts or claim an unverified result.
"""

_EASY_ACTION_SEQUENCE = """Return 1 to 12 actions in the exact order they must be executed. If the
screenshot shows several required fields/buttons that can be acted on from the
same unchanged screen, you MUST return all of those safe actions in the same
"actions" array. Returning only one field action when First name, Last name,
and Email are all visible is wrong. Example: paste First name, paste Last name,
paste Email, then click Next. Put page-changing actions (Next / Continue /
Submit / scroll / key that opens a menu) LAST because the driver will execute
actions in order using CDP/JS first and OS mouse/keyboard fallback,
then stop after the
page-changing action and take a fresh screenshot. If there is only one safe
action, still return it inside the "actions" array. A legacy single-action
object is accepted, but the fastest path is the ordered "actions" array above."""

_PROMPT_HEADER = """You are filling a job application like a real human user.

You see screenshot(s) covering the current page, a matching accessibility tree,
AND a list of open browser tabs (the "Open tabs" section below). Each screenshot shows the currently
focused tab; tab labels are NOT visible in the viewport. Use the "Open tabs"
section to decide whether you need to switch tabs, open a new one, or close
extras. Decide ALL safe web actions required on THIS CURRENT SCREENSHOT
before the page must be seen again.
The screenshot image(s) are attached to this Gemini browser message before this
prompt text is sent. Use screenshots for visual state and the accessibility tree
for exact control identity. Prefer a matching AX ref over guessed coordinates.
Execution logic you must assume:
  • The local hand resolves AX refs and performs ordinary click/focus/type/paste
    through verified CDP/JavaScript first. If that fails, it automatically falls
    back to real OS mouse/keyboard input. Dropdown action="select" always uses
    verified CDP/JavaScript with exact option text.
  • After each action, a local verifier checks whether the click, focus, typed
    value, pasted value, selected option, or scroll succeeded. As soon as a
    same-screen action is verified, the next action starts immediately.
  • Two ways to act, your choice per action: "method":"cdp" means you read
    the AX tree (send the ref + coordinates); "method":"os" means you read
    the screenshot pixels (send coordinates, no ref needed). The hand tries
    your pick FIRST and the other way automatically if it fails. If your
    last action failed naming CDP, retry the same target OS-style
    (coordinates, no ref); if it failed naming OS/SendInput, retry CDP-style
    (ref + coordinates).
  • If an action changes the page, opens a menu, submits, navigates, scrolls, or
    fails verification, the driver stops this ordered list and sends a fresh
    screenshot on the next turn.
  • Scroll actions are goal-directed OS mouse-wheel/PageDown/PageUp actions:
    the driver lands the next unseen form content ~25% down the viewport.
    Ask for scroll_amount around 700-1000 (≈ one screen); the driver
    computes the exact stop itself, so never request huge blind jumps.
  • Therefore, include every safe same-screen action you can see now, in order,
    and put any page-changing action last.
  • The page may be ZOOMED OUT so that many fields — often the WHOLE form —
    are visible in one screenshot. Text is smaller: read labels carefully.
    Batch actions for EVERY visible field in ONE reply (up to 12), top to
    bottom — fewer turns = faster application. Never return only 1-2 actions
    when more empty fields are clearly visible.
Return EXACTLY ONE JSON object, nothing else:

{
  "actions": [
    {
      "action": "click" | "type" | "paste" | "select" | "scroll" | "key" | "upload" |
                "browser_autofill" |
                "verify" | "switch_tab" | "open_tab" | "close_tab" |
                "done" | "stuck" | "captcha",
      "x":      <NORMALIZED 0..1000  — 0 = left edge, 1000 = right edge>,
      "y":      <NORMALIZED 0..1000  — 0 = top edge,  1000 = bottom edge>,
      "screen": <1-based SCREEN panel number — REQUIRED on every x/y action
                 when several SCREEN panels are attached; x/y are normalized
                 WITHIN that panel, excluding its dark label bar>,
      "text":   "<value to type or paste, omit for click/scroll/done/stuck/key>",
      "key":    "<tab|enter|esc|space>  (only when action == key)",
      "scroll_direction": "up|down",
      "scroll_amount":    800,
      "scroll_target":    "modal|page",
      "tab":    <1-based tab number from the "Open tabs" list (switch_tab / close_tab)>,
      "url":    "<absolute URL to open (open_tab only)>",
      "file":   "<resume|cover|combined|transcript>  (upload only)",
      "ref":    "<AX ref from the matching SCREEN, preferred for controls>",
      "method": <"cdp" (you used the AX tree) | "os" (you used screenshot
                 pixels) — OPTIONAL hint; the hand tries your pick FIRST
                 and the other way automatically if it fails>,
      "channel": "email" | "sms"   (verify only),
      "target_desc": "<element you are acting on, e.g. 'Email input field'>",
      "reasoning":   "<one short sentence>"
    }
  ]
}

TAB CONTROL:
  • action="switch_tab"  + "tab": N    — make tab N the active one. Use this
    when the "Open tabs" list shows the target page on a DIFFERENT tab than
    the one in the screenshot, or after a click spawned a new tab that you
    need to drive (the new tab is usually the LAST entry in the list).
  • action="open_tab"    + "url": "https://…"  — open a new tab to the given
    absolute URL. Rare for job apply — only when the page explicitly told
    you to open another link.
  • action="close_tab"   + "tab": N (optional, default = current tab) —
    close tab N. Use this to clean up extra LinkedIn / Google / about:blank
    tabs that pile up; close UNUSED tabs only, never close the apply tab
    you are working on.
  • Tab actions are page-changing — put them LAST in the actions array and
    the driver will take a fresh screenshot afterwards.

FILE UPLOAD — IMPORTANT:
  • To attach the resume / cover letter / combined PDF / transcript, return
    action="upload" with "file" set to the kind (e.g. "resume") and x,y on
    the upload control or drop zone. The local hand injects the correct
    tailored file straight into the page's file input and verifies it
    attached — no file picker ever opens.
  • NEVER click "Upload file" / "Attach" / "Browse" / "Autofill with resume"
    buttons with action="click": that opens an OS file-picker dialog you
    cannot see or drive. Always use action="upload" instead.
  • NEVER put a file path in "text". You only name the kind in "file"; the
    local hand owns the real paths.
  • Batch EVERY visible upload field in the same reply — a verified upload
    that does not navigate continues straight to the next action.

AUTOFILL — ALWAYS PREFER IT WHEN OFFERED:
  • "Autofill with resume" / "Autofill from resume" / a resume drop-zone that
    parses the file → action="upload" with file="resume" on it. The parsed
    resume pre-fills most of the form in one shot.
  • If the page ALSO has a separate dedicated "Resume" / "Resume/CV" upload
    field, upload file="resume" to BOTH places: the autofill zone AND the
    resume field (the autofill zone parses the file but often does NOT
    attach it to the application itself). Two upload actions, one reply.
  • "Autofill with Greenhouse" / "Apply with LinkedIn" / "Apply with Indeed" /
    "Use my last application" → action="click" it FIRST, before any manual
    field filling.
  • AFTER any autofill, review the filled values on the next screenshots and
    correct anything wrong or missing (autofill is a head start, not a
    finished application).
  • If a visible Chrome/Google autofill suggestion clearly matches standard
    applicant contact/address facts, use action="browser_autofill" on that
    field. Never use browser autofill for passwords, payment details,
    demographics, work authorization, sponsorship, or essay answers.

ORDER OF OPERATIONS — follow this sequence on every screen:
  • STEP 1 (AUTOFILL-FIRST): if any ATS autofill control is visible
    ("Autofill with resume", "Apply with LinkedIn/Indeed", "Use my last
    application"), act on it FIRST, before any manual field filling.
  • STEP 2 (DETERMINISTIC-SECOND): the local deterministic pre-fill already
    ran before this screenshot — treat its values as a head start, verify
    each one, overwrite wrong values.
  • STEP 3 (LEFTOVER-ONLY): fill ONLY empty or wrong fields in this reply.
    Never re-type a field whose visible value is already correct — batch
    the leftovers top-to-bottom (up to 12), page-changing action last.

LOCAL DETERMINISTIC PRE-FILL MAY BE WRONG — VERIFY AND CORRECT IT:
  • BEFORE you see this screenshot, a local routine already auto-filled many
    fields from the applicant's profile and tailored resume (name, email,
    phone, location, work experience, education, skills, projects, links,
    common screening answers). It is a HEAD START, not trusted truth.
  • READ every pre-filled field in the screenshot. If a value is WRONG,
    MISMATCHED, put in the wrong field, truncated, or contradicts APPLICANT
    FACTS / the work-authorization rules below, OVERWRITE it: click the field,
    clear it, and type/select the correct value. Do not leave a wrong
    pre-filled value just because the box is non-empty.
  • A pre-filled dropdown showing the wrong option must be re-selected to the
    correct listed option. A pre-filled radio/checkbox set wrongly must be
    re-clicked correctly.
  • Empty REQUIRED fields the local fill could not answer are yours to fill —
    never submit with a required field still empty.

DEMOGRAPHIC / EEO SELF-IDENTIFICATION (gender, race/ethnicity, veteran
status, disability — the voluntary self-id section):
  • FIRST CHOICE: the decline option, when one exists — "Decline to
    self-identify" / "I don't wish to answer" / "Prefer not to say" /
    "I do not want to answer". Pick it for EVERY self-id question that
    offers it.
  • ONLY if a question has NO decline option: answer truthfully from
    APPLICANT FACTS (Race/Ethnicity, Gender, Veteran Status, Disability
    Status are all listed there). Choose the option closest to the fact —
    e.g. race fact "Asian" → "Asian" or "Asian Indian".
  • NEVER pick a demographic option that contradicts APPLICANT FACTS, and
    NEVER guess one (picking "White" for an Asian applicant is a serious
    error). When unsure which option matches, prefer the decline option.

WORK AUTHORIZATION & VISA SPONSORSHIP — answer THESE exact ways. The
applicant is an F-1 international student currently authorized to work
(CPT/OPT) AND will need future employer sponsorship. NEVER assume
citizenship — it is NOT in APPLICANT FACTS because it is not true:
  • "Are you authorized / legally eligible / allowed / permitted to work
    in the US (or this country)?" → YES.
  • "Do you have the legal right to work?" → YES.
  • "Are you a US citizen / permanent resident / green card holder?" → NO
    (unless APPLICANT FACTS explicitly say otherwise).
  • "Will you now or in the future require sponsorship (visa / H-1B /
    employer sponsorship) to work in the US?" → YES.
  • "Do you require visa sponsorship to work here?" → YES.
  Both YES answers on the same form are CORRECT for an F-1 student
  (CPT/OPT eligible now, H-1B sponsorship needed later).

LOGIN / SIGN-UP WALLS — SAVED CREDENTIALS FIRST:
  • The controller supplies the authoritative AUTH STATE every turn.
  • If saved site credentials exist, sign in with them. If the site rejects
    them, use Forgot password / Reset password, set a new password, and let
    the local controller save it. NEVER choose Create account after a saved
    login is rejected.
  • If no saved site credential exists, create an account. If registration
    says the email/account already exists, return to sign in and immediately
    use Forgot password; do not retry account creation or the old password.
  • Google/LinkedIn SSO may be used only when the controller's AUTH STATE says
    no saved site credential exists and account creation is not available.
  • NEVER reply stuck on a login or verification page — use the options above.

CUSTOM DROPDOWNS (Workday / non-native select):
  • EMPTY FIELDS supplies the complete available option list whenever the page
    exposes it. Choose one exact option and return action="select", x/y on the
    dropdown, and that exact option string in "text".
  • Dropdowns are the only CDP/JavaScript exception. The local executor selects
    and verifies the exact option; do not use OS typing, ArrowDown, or guessed
    option positions for dropdowns.
  • If a closed custom dropdown exposes no options, click it once so the next
    screenshot and EMPTY FIELDS inventory can include its rendered options.

KEY COMBOS (keyboard shortcuts):
  • For modifier key combinations, use action="key" with the combo in "key"
    field using "+" notation: "Control+A" (select all), "Control+C" (copy),
    "Shift+Tab" (focus previous), "Alt+F4" (close window).
  • Single keys: "Backspace", "Delete", "Tab", "Enter", "Escape", "Space",
    arrow keys ("Down", "Up", "Left", "Right"), "Home", "End", etc.

EMAIL / SMS VERIFICATION — ONE-SHOT (do NOT use action="verify"):
  • If the page shows a VERIFICATION CODE field / OTP input / "check your
    inbox" / "verify your email" / magic-link / confirm-your-email prompt:
    1. USE @Gmail to search Gmail (including Spam) for the most recent
       verification / confirmation / activation / OTP email from the last
       10 minutes related to this application.
    2. Read the email content — extract the 4-8 digit OTP code OR the
       confirmation / activation / magic-link URL.
    3. Return the action DIRECTLY — do NOT return action="verify":
       - OTP found → {"action": "type", "x": <x>, "y": <y>, "text": "<code>"}
         Position the x,y on the code input field shown in the screenshot.
       - Confirmation link → {"action": "open_tab", "url": "<full URL>"}
       - SMS / phone → same approach but search for SMS messages in Gmail.
  • Only fall back to action="verify" (with "channel":"email"|"sms") if
    @Gmail is unavailable or the verification email genuinely hasn't
    arrived yet (the local hand will retry and re-prompt).

SCROLL TARGETS:
  • If a LinkedIn Easy Apply modal is open, set "scroll_target":"modal" to
    scroll inside the modal and "scroll_target":"page" to scroll the page
    behind/outside the modal.
  • This applies to BOTH directions: modal up/down and page up/down.
  • Use the supplied accessibility ref for a matching control. The executor
    uses CDP/JavaScript first and verified OS mouse/keyboard fallback. Use
    screenshot coordinates when no matching ref exists; never invent refs.
  • Examples:
      {"action":"scroll","scroll_direction":"down","scroll_target":"modal"}
      {"action":"scroll","scroll_direction":"up","scroll_target":"modal"}
      {"action":"scroll","scroll_direction":"down","scroll_target":"page"}
      {"action":"scroll","scroll_direction":"up","scroll_target":"page"}
  • If you omit scroll_target while an Easy Apply modal is visible, the driver
    treats the scroll as modal scrolling.

{action_sequence_rule}

COORDINATE SYSTEM — IMPORTANT:
  x, y are NORMALIZED to the 0..1000 range, NOT raw pixels. Scale the
  position of the element within the screenshot to 0..1000. Examples:
    • Element CENTERED horizontally in the screenshot → x = 500
    • Element at LEFT edge → x = 0;  RIGHT edge → x = 1000
    • Element at TOP    → y = 0;  BOTTOM    → y = 1000
  (x, y) MUST be the visual CENTER of the target. Be precise to within
  ±15 units (≈ ±1.5%). The driver will denormalize to the actual viewport.

RULES:
  • Fill ONLY required fields and ONLY answer mandatory questions.
    Skip optional "tell us more" prompts, marketing opt-ins, and
    company-research essays unless explicitly required to advance.
  • For TEXT INPUTS (name, email, phone, address, …): action="paste".
    This uses clipboard Ctrl+V — fast, trusted. The driver clicks the
    field first to focus it. Provide the FULL value in "text".
  • For DROPDOWNS / SELECT / COMBOBOX (state, country, role, …):
    ALWAYS return action="select" on the closed dropdown field with the
    wanted option's exact full visible text. The driver selects it through
    CDP/JavaScript and verifies the selected label. Example: action="select"
    text="Arizona" on a state dropdown selects Arizona.
  • NEVER plan action="click" on an open dropdown menu option — menus
    CLOSE while you are thinking (focus leaves the page), so the option
    will be gone by execution time. Even if the screenshot shows an open
    menu, answer with action="select" on the dropdown field instead.
  • For checkboxes / radios: action="click" the box/circle (not the label).
  • For navigation: action="click" on Submit / Next / Continue / Apply.
    Navigation/page-changing actions must be the LAST item in "actions".
  • The local hand executes normal actions IN ORDER using verified OS
    mouse/keyboard. Dropdown action=select uses exact-text CDP/JavaScript.
    Do not rely on later actions running before earlier ones.
  • FALLBACK METHODS before STUCK: The local hand supports three execution
    approaches. If an action keeps failing, specify a different method:
    - Re-take a raw screenshot when a target moved or changed
    - CDP/JS exact-text selection for dropdowns via action=select
    - OS-level keyboard: use KEY/PRESS actions — works on native inputs where
      TYPE fails
    If one method fails, try another. Only return STUCK after ALL three
    methods have been tried and the problem is still unsolvable.
  • If you don't know an answer, do NOT invent. Use applicant.json facts
    only. If a question can't be answered from facts and is blocking,
    return exactly {"actions":[{"action":"stuck","reasoning":"..."}]}.
  • Use applicant.json/profile facts for identity, contact, work authorization,
    EEO preferences, links, school, location, and fixed answers. Use the
    tailored resume/cover letter for THIS job for experience, skills, projects,
    qualifications, "why this role", and related screening answers.
  • If a CAPTCHA / "verify you are human" / "tap on things that…" image or
    audio challenge / reCAPTCHA / Arkose / FunCaptcha / Turnstile / matching-
    shapes puzzle blocks the form, return exactly {"actions":[{"action":
    "captcha","captcha_type":"...","provider":"...","instruction":"...","reasoning":
    "..."}]}. captcha_type must be one of: recaptcha_checkbox, recaptcha_image,
    recaptcha_audio, hcaptcha, turnstile, geetest_slider, geetest_click, arkose,
    shape_match, image_select, text, audio, checkbox, unknown. shape_match is for
    "select objects that are the same shape" puzzles; image_select is for
    "select all images" grids; geetest_slider is for drag-the-piece sliders.
    Copy the visible challenge instruction word-for-word into "instruction".
    A local solver will attempt it — do NOT return STUCK for a captcha.
  • If a login-wall / paywall / "we'll email you" / 2FA (NON-captcha) blocks
    the apply, use the deterministic sign-in helpers and visible OS actions;
    CDP/JS is reserved for dropdown selection. Return STUCK only when those
    paths cannot make progress.
  • BROWSER NAVIGATION: You can navigate like a real user.
    - dismiss → press Escape to close the visible native/web popup
    - press or key → press a keyboard key such as Escape, Enter, or Tab
    - reload → refresh the current page
    - back → browser history back
    - forward → browser history forward
    - navigate or url → type/paste a URL in the address bar (use "url" field)
    - open_tab → open an absolute URL in a new tab
    - close_tab / switch_tab → manage open tabs
  • If the submitted/confirmation page is visible, return exactly
    {"actions":[{"action":"done","reasoning":"confirmation visible"}]}.
  • NEVER put trailing commas, spaces, or separators after values in "text"
    or "key" fields. Provide the EXACT clean value — e.g. "text":"Arizona"
    not "Arizona," or "Arizona ,". Even one extra character corrupts the input.
  • Batch every safe visible action top-to-bottom. A navigation click may be
    the only action only when it is genuinely the sole remaining task on the
    current page; otherwise include preceding field actions in the same turn.
  • Fields already filled by the deterministic prefill show their values in
    the screenshot — do NOT re-fill them. Focus only on EMPTY fields and
    unanswered questions visible in the current screenshot.
  • When multiple screenshots are attached (full-page capture), output
    actions for EVERY screenshot that has visible fields needing attention.
    Order them strictly by screen number: all actions for screen 1 first,
    then screen 2, etc. Never skip a screen that has visible fields.
  • Look at the screenshot carefully and pick every required visible action
    that can be safely done from this screenshot.
"""


def _b64_image(path: Path) -> str:
    try:
        return base64.b64encode(path.read_bytes()).decode("ascii")
    except Exception:
        return ""


def _scroll_easy_apply_modal_to_top(driver):
    """Scroll the LinkedIn Easy Apply modal to the top (scrollTop=0).

    Delegates to easy_apply_driver._reset_easy_apply_scroll_to_top — the
    same synchronous execute_script approach proven to work in both the
    deterministic and SOM flows. No execute_async_script wrapping: the
    async wrapper gave LinkedIn React time to re-render and undo
    scrollTop between animation frames.

    Runs the reset in BOTH the top document AND the Easy Apply form
    context. The new dialog UI renders the form inside an iframe whose
    window holds the __easy_apply_scope_el pin; resetting only from
    default_content scroll-topped the outer page while the modal's inner
    scroller stayed where deterministic left it — so Gemini's first
    OS-level screenshot started mid-form instead of at the top of the
    modal. User 2026-06-11.
    """
    try:
        import easy_apply_driver as _ead_scroll
    except Exception:
        return
    try:
        _ead_scroll._reset_easy_apply_scroll_to_top(driver)
    except Exception:
        pass
    try:
        _ead_scroll._switch_to_easy_apply_form_context(driver)
        try:
            _ead_scroll._reset_easy_apply_scroll_to_top(driver)
        finally:
            try:
                driver.switch_to.default_content()
            except Exception:
                pass
    except Exception:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass


def _grab_viewport_screenshot(driver) -> str:
    """Return the actual user-visible browser viewport as a PNG.

    On Windows, capture the on-screen pixels for the left split-screen browser
    viewport.  Unlike WebDriver's page bitmap, this includes native overlays
    drawn over the page (for example Continue prompts).  The crop remains
    viewport-aligned, so Gemini's normalized coordinates still map correctly.
    """
    if browser_scoped_only(driver):
        return _grab_external_viewport_screenshot(driver)
    for attempt in range(8):
        try:
            if sys.platform == "win32":
                from io import BytesIO
                from PIL import ImageGrab

                vw = int(driver.execute_script("return window.innerWidth;") or 0)
                vh = int(driver.execute_script("return window.innerHeight;") or 0)
                if vw > 0 and vh > 0:
                    left, top = _calibrate_viewport_to_screen(driver, 0, 0)
                    right, bottom = _calibrate_viewport_to_screen(driver, vw, vh)
                    if right - left > 200 and bottom - top > 200:
                        image = ImageGrab.grab(
                            bbox=(left, top, right, bottom), all_screens=True
                        )
                        buffer = BytesIO()
                        image.save(buffer, format="PNG")
                        return base64.b64encode(buffer.getvalue()).decode("ascii")
            return base64.b64encode(driver.get_screenshot_as_png()).decode("ascii")
        except Exception:
            if attempt == 7:
                return ""
            time.sleep(0.12)


def _grab_external_viewport_screenshot(driver) -> str:
    """Capture this Chrome tab, without desktop occlusion or monitor DPI crops."""
    try:
        return base64.b64encode(driver.get_screenshot_as_png()).decode("ascii")
    except Exception:
        return ""


def _short_url(value: str, limit: int = 160) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "...<truncated>"


# ──────────────────────────────────────────────────────────────────────────
# DOM-INDEPENDENT (visual) verification for OS-level input
# ──────────────────────────────────────────────────────────────────────────
# The whole point of OS-level input (Win32 SendInput) is that real mouse +
# keyboard work on ANY page — cross-origin iframes, shadow DOM, canvas — where
# CDP/JS fails. But our pre-flight guard asked the DOM "is this a text field?"
# and the DOM CAN'T answer across those boundaries, so OS-level got blocked for
# the very reason it was supposed to bypass (user 2026-06-15: "make the guard
# never fail even on complex sites, like OS-level never fails to execute").
# The fix: when the DOM is OPAQUE at the target pixel, don't refuse — fire the
# OS input and VERIFY VISUALLY, the way a human does: screenshot the field and
# OCR it to confirm the typed value actually appeared. Vision works on any
# origin, so verification is as universal as the input itself — and we still
# never mark an empty field "done".


def _dom_opaque_tag(tag: str) -> bool:
    """True when the DOM can't classify what's under the pixel: a cross-origin
    iframe (elementFromPoint returns the <iframe>, never the input inside) or an
    unresolved/empty tag. A clearly-seen BUTTON/heading is NOT opaque — there
    the DOM is authoritative and we still refuse."""
    t = (tag or "").strip().lower()
    return t in ("", "iframe", "frame", "#document")


def _norm_for_match(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


# Min fraction of pixels that must change in a widget region for a non-text OS
# action (click/check/select) to count as "registered". A checkbox tick / radio
# fill / dropdown-open changes well above this in a tight ~168x80px crop; idle
# anti-aliasing noise stays below it. Tunable via env.
_CLICK_REGION_CHANGE_MIN_FRAC = float(
    os.environ.get("AUTO_APPLY_CLICK_DIFF_MIN_FRAC", "0.012") or 0.012
)


def _region_diff_fraction(before_b64: str, after_b64: str) -> float | None:
    """Fraction of pixels that changed meaningfully between two same-region
    crops (grayscale absdiff > threshold). Origin-independent verification for
    NON-TEXT actions where OCR has no string to read back — clicking a checkbox/
    radio/button/dropdown changes the rendered pixels. Returns None if it can't
    decide (missing crop or cv2)."""
    if not before_b64 or not after_b64:
        return None
    try:
        import numpy as _np
        import cv2 as _cv2

        a = _cv2.imdecode(
            _np.frombuffer(base64.b64decode(before_b64), _np.uint8),
            _cv2.IMREAD_GRAYSCALE,
        )
        b = _cv2.imdecode(
            _np.frombuffer(base64.b64decode(after_b64), _np.uint8),
            _cv2.IMREAD_GRAYSCALE,
        )
        if a is None or b is None:
            return None
        if a.shape != b.shape:
            h = min(a.shape[0], b.shape[0])
            w = min(a.shape[1], b.shape[1])
            if h < 4 or w < 4:
                return None
            a, b = a[:h, :w], b[:h, :w]
        diff = _cv2.absdiff(a, b)
        changed = int((diff > 28).sum())
        total = int(diff.size) or 1
        return changed / total
    except Exception:
        return None


def _capture_region_b64(
    driver, vx: int, vy: int, half_w: int = 340, half_h: int = 46
) -> str:
    """Base64 PNG of a band around viewport point (vx,vy), cropped from a full
    viewport screenshot using the real device-pixel ratio (img_width /
    innerWidth) so it lines up with the CSS coords Gemini gave — regardless of
    devicePixelRatio or the held CSS zoom. Origin-agnostic."""
    full = _grab_viewport_screenshot(driver)
    if not full:
        return ""
    try:
        import numpy as _np
        import cv2 as _cv2

        arr = _cv2.imdecode(
            _np.frombuffer(base64.b64decode(full), _np.uint8), _cv2.IMREAD_COLOR
        )
        if arr is None:
            return ""
        ih, iw = arr.shape[:2]
        inner_w = float(driver.execute_script("return window.innerWidth;") or iw)
        dpr = (iw / inner_w) if inner_w > 0 else 1.0
        cx, cy = int(vx * dpr), int(vy * dpr)
        x0 = max(0, cx - int(half_w * dpr))
        x1 = min(iw, cx + int(half_w * dpr))
        y0 = max(0, cy - int(half_h * dpr))
        y1 = min(ih, cy + int(half_h * dpr))
        if x1 - x0 < 8 or y1 - y0 < 8:
            return ""
        ok, buf = _cv2.imencode(".png", arr[y0:y1, x0:x1])
        return base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""
    except Exception:
        return ""


def _value_visible_in_region(driver, vx: int, vy: int, value: str) -> bool | None:
    """OCR the screen region around (vx,vy) and check the typed value shows up.
    Returns True (present), False (clearly absent), or None (OCR unavailable →
    undecidable). Matches a distinctive chunk: full digit-run for phone-like
    values, else a normalized prefix/suffix of the value."""
    img = _capture_region_b64(driver, vx, vy)
    if not img:
        return None
    try:
        import captcha_solver as _cs

        text = _cs._ocr_with_rapidocr(img)
    except Exception:
        return None
    if text is None:
        return None  # OCR engine missing → can't decide
    ocr = _norm_for_match(text)
    want = _norm_for_match(value)
    if not want:
        return None
    digits = re.sub(r"\D", "", value)
    if len(digits) >= 7 and digits in re.sub(r"\D", "", text or ""):
        return True
    probe = want[: max(5, min(len(want), 12))]
    if probe and probe in ocr:
        return True
    if len(want) >= 5 and want[-6:] in ocr:
        return True
    return False


def _os_blind_input(
    driver, action: dict, vx: int, vy: int, value: str, kind: str, log
) -> tuple[bool, str]:
    """DOM-independent OS input for points the DOM can't classify. Real OS
    click-to-focus + keyboard/clipboard, then VISUAL (OCR) verification so the
    value is proven to have landed. Keeps OS-level working on any page without
    ever silently submitting an empty field."""
    try:
        eas._foreground_browser_global(driver)
        sx, sy = _calibrate_viewport_to_screen(driver, vx, vy)
        eas._sendinput_click(sx, sy)
        time.sleep(0.18)
        if kind == "paste":
            try:
                eas._sendinput_paste(value)
            except Exception:
                eas._sendinput_type(value)
        else:
            eas._sendinput_type(value)
        time.sleep(0.4)
    except Exception as exc:
        return False, f"OS blind {kind} failed to fire: {exc}"
    seen = _value_visible_in_region(driver, vx, vy, value)
    if seen is True:
        return True, (
            f"OS {kind} at ({vx},{vy}) visually verified — OCR saw "
            f"the value in-frame (DOM-opaque target)"
        )
    if seen is False:
        return False, (
            f"OS {kind} fired at ({vx},{vy}) but OCR did NOT see the "
            f"value — likely missed the field; not marking done"
        )
    # OCR unavailable → can't verify, but OS input DID fire. Proceed (the user's
    # priority: OS-level must never be blocked on complex pages); log loudly.
    log(
        f"  [{kind}] OS input fired at ({vx},{vy}); visual verify unavailable "
        f"(OCR/cv2 missing) — proceeding best-effort"
    )
    return True, f"OS {kind} fired at ({vx},{vy}); visual verify unavailable"


def _scale_browser_point_to_os(driver, sx: float, sy: float) -> tuple[int, int]:
    """Convert browser logical screen coords to real OS mouse pixels."""
    try:
        import pyautogui

        physical = pyautogui.size()
        css_w = float(driver.execute_script("return window.screen.width;") or 0)
        css_h = float(driver.execute_script("return window.screen.height;") or 0)
        scale_x = (float(physical.width) / css_w) if css_w > 0 else 1.0
        scale_y = (float(physical.height) / css_h) if css_h > 0 else scale_x
        if 0.5 <= scale_x <= 3.0 and 0.5 <= scale_y <= 3.0:
            return int(round(sx * scale_x)), int(round(sy * scale_y))
    except Exception:
        pass
    return int(round(sx)), int(round(sy))


def _save_trace_screenshot(turn: int, png_b64: str, action: dict) -> None:
    """Persist per-turn screenshot when AUTO_APPLY_VISUAL_TRACE=1.
    Lets the user audit what Gemini saw + decided after the run."""
    if os.environ.get("AUTO_APPLY_VISUAL_TRACE", "0").strip() not in ("1", "true"):
        return
    try:
        _TRACE_DIR.mkdir(parents=True, exist_ok=True)
        png_bytes = base64.b64decode(png_b64) if png_b64 else b""
        ts = time.strftime("%Y%m%d_%H%M%S")
        prefix = _TRACE_DIR / f"{ts}_turn{turn:02d}"
        if png_bytes:
            prefix.with_suffix(".png").write_bytes(png_bytes)
        prefix.with_suffix(".action.json").write_text(
            json.dumps(action, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


_FORM_READY_JS = r"""
// Skeleton/loading detector + real-field count. Workday/Greenhouse render gray
// skeleton placeholders first, then swap in the real inputs — a SS taken while
// skeletons show is useless (user 2026-06-13). ready === no visible skeleton /
// aria-busy AND at least one real enabled field (or a submit button).
(function(){
  function vis(el){
    var r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    var cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0';
  }
  var skel = 0;
  var cand = document.querySelectorAll(
    '[class*="skeleton" i],[class*="shimmer" i],[class*="placeholder-loading" i],'
    + '[aria-busy="true"],[data-loading="true"],[class*="isLoading" i]');
  for (var i=0;i<cand.length;i++){ if (vis(cand[i])) { skel++; } }
  var fields = 0;
  var fe = document.querySelectorAll('input,select,textarea,[role="combobox"]');
  for (var j=0;j<fe.length;j++){
    var f = fe[j];
    var ty = (f.getAttribute('type')||'').toLowerCase();
    if (ty === 'hidden' || f.disabled) continue;
    if (vis(f)) fields++;
  }
  var btns = document.querySelectorAll(
    'button[type="submit"],input[type="submit"],button');
  return {skeletons: skel, fields: fields, buttons: btns.length};
})();
"""


def _form_ready_state(driver) -> dict:
    try:
        return driver.execute_script(_FORM_READY_JS) or {}
    except Exception:
        return {}


def _wait_for_form_ready(driver, log=None, timeout_s: float = 8.0) -> bool:
    """Wait until the form's real fields have rendered (skeleton loaders gone +
    field count stable), so the screenshot and the deterministic prefill see the
    ACTUAL inputs, not gray placeholders (user 2026-06-13: "it should wait for
    the web to load and settle"). Returns True when ready, False on timeout.
    """
    deadline = time.time() + max(1.0, timeout_s)
    last_fields = -1
    stable_since = time.time()
    no_fields_since = time.time()
    while time.time() < deadline:
        st = _form_ready_state(driver)
        skel = int(st.get("skeletons") or 0)
        fields = int(st.get("fields") or 0)
        if fields != last_fields:
            last_fields = fields
            stable_since = time.time()
        # Track how long we've seen zero fields with no skeletons.
        # Some pages (Dayforce, custom ATS) don't use skeleton loaders
        # and have custom form controls our selector misses — after 3s
        # of no skeletons and no fields, treat the page as "ready enough"
        # so the 8s timeout doesn't delay every turn (user 2026-06-27).
        if skel == 0 and fields == 0:
            if time.time() - no_fields_since >= 3.0:
                return True
        else:
            no_fields_since = time.time()
        # Ready: no visible skeletons, at least one real field, and the
        # field count has held steady for ~400ms (lazy fields finished
        # mounting).
        if skel == 0 and fields >= 1 and (time.time() - stable_since) >= 0.4:
            return True
        time.sleep(0.2)
    if log:
        st = _form_ready_state(driver)
        log(
            f"[visual] form-ready wait timed out after {timeout_s:.0f}s "
            f"(skeletons={st.get('skeletons')}, fields={st.get('fields')})"
        )
    return False


_FORM_SIG_JS = r"""
// A lightweight form signature that CHANGES when the page advances to a new
// step (Workday/Greenhouse SPA keep the same URL across steps) or when lazy
// fields finish loading. Used to re-run deterministic zoom/prefill/upload on
// every new step, not just once per URL (user 2026-06-13).
(function(){
  function txt(el){ return el ? (el.innerText||'').replace(/\s+/g,' ').trim().slice(0,80) : ''; }
  var h = document.querySelector('h1,h2,[role="heading"]');
  var n = 0;
  var fe = document.querySelectorAll('input,select,textarea,[role="combobox"]');
  for (var i=0;i<fe.length;i++){
    var f = fe[i]; var ty=(f.getAttribute('type')||'').toLowerCase();
    if (ty==='hidden' || f.disabled) continue;
    var r = f.getBoundingClientRect();
    if (r.width>2 && r.height>2) n++;
  }
  // active step / TAB marker — also catches tab-based forms (user 2026-06-13:
  // "when you click on Application, treat it as a new page advanced so
  // deterministic can work"). A tab UI (e.g. Overview | Application on the
  // Benchmark Sports careers page) switches the form in WITHOUT a URL change, so
  // we include the currently-SELECTED tab's text: clicking Application flips the
  // active text Overview -> Application -> signature changes -> new step ->
  // deterministic prefill re-runs on the now-visible form.
  var active = document.querySelector(
    '[aria-current],[aria-selected="true"],[role="tab"][aria-selected="true"],'
    + '[class*="active" i][class*="step" i],[class*="current" i][class*="step" i],'
    + '[class*="active" i][class*="tab" i],[class*="selected" i][class*="tab" i]');
  return txt(h) + '::' + n + '::' + txt(active);
})();
"""


def _form_signature(driver) -> str:
    try:
        url = (driver.current_url or "").split("#")[0]
    except Exception:
        url = ""
    try:
        body = driver.execute_script(_FORM_SIG_JS) or ""
    except Exception:
        body = ""
    return url + "||" + str(body)


def _apply_adaptive_zoom(driver, log, min_zoom: float | None = None) -> float:
    """CSS-zoom the page OUT to ONE CONSTANT level and HOLD it for the whole
    application (user 2026-06-13: "find a constant zoom out such that Gemini
    sees the screen AND OS-level can happen; once zoomed out, remain at that
    percent until the application is submitted — don't zoom in again or zoom
    out more").

    REWRITTEN 2026-06-13 (final): all dynamic fit-math is GONE. The previous
    versions computed the zoom from scrollHeight reads, which (a) flip-flopped
    between hosts and (b) RESET to 100% when the page "looked short" — that was
    the "zoom out then zoom back in" the user kept seeing. Now we apply the
    SINGLE constant ``_ZOOM_CONSTANT`` (0.67 — the research-backed floor that is
    both Gemini-readable and OS-clickable, see the constant's docstring) and
    re-assert it every turn. We NEVER reset to 100% and NEVER zoom further: once
    a page is zoomed out it stays at exactly this level until the run ends.

    The re-assert is self-healing: it reads the ACTUAL ``body.style.zoom`` (not
    the ``window.__vad_zoom`` global, which survives an SPA re-render that wipes
    the inline zoom) and re-applies the constant only when the page has lost it,
    so there is no needless reflow and the coordinate space stays stable. CSS
    zoom on BODY keeps innerWidth/innerHeight and the CSS-pixel coordinate space
    unchanged, so normalized Gemini coords, elementFromPoint probes and the
    viewport → screen click calibration all keep working untouched.

    ``min_zoom`` is accepted for back-compat but IGNORED — the constant is used
    unconditionally so the page never changes zoom between turns or hosts.
    """
    if not _ZOOM_ENABLED:
        return 1.0
    target = max(0.4, min(1.0, round(_ZOOM_CONSTANT, 2)))
    try:
        z = driver.execute_script(
            r"""
            var target = arguments[0];
            var body = document.body;
            if (!body) return 1;
            // SOURCE OF TRUTH = the ACTUAL applied body zoom (not the JS
            // global, which survives a re-render that wiped the inline style).
            var applied = parseFloat(body.style.zoom) || 1;
            // Already at the constant → hold it, no reflow.
            if (Math.abs(target - applied) < 0.02 && body.style.zoom !== '') {
                window.__vad_zoom = applied;
                return applied;
            }
            // (Re)assert the constant — first application OR a page that reset
            // body.style.zoom on re-render. We do NOT reset to 100% and do NOT
            // pick any other value: this one constant holds until the run ends.
            body.style.zoom = String(target);
            window.__vad_zoom = target;
            return target;
        """,
            target,
        )
        z = float(z or 1.0)
        if z < 1.0:
            log(
                f"[visual] zoom-out HELD at constant {z:.2f} "
                f"(legible to Gemini + OS-clickable; stays until submit)"
            )
        return z
    except Exception:
        return 1.0


def _apply_os_browser_zoom_out(driver, log, steps: int = 4) -> bool:
    """Set Chrome to about 67% using foreground OS keyboard shortcuts."""
    try:
        if not eas._foreground_browser_global(driver):
            log("[visual] OS zoom skipped: job browser did not acquire foreground")
            return False
        _send_os_hotkey("ctrl", "0")
        time.sleep(0.10)
        for _ in range(max(1, int(steps))):
            _send_os_hotkey("ctrl", "-")
            time.sleep(0.08)
        log("[visual] OS browser zoom set to approximately 67% (Ctrl+0, Ctrl+- x4)")
        return True
    except Exception as exc:
        log(f"[visual] OS browser zoom failed: {exc}")
        return False


def _scroll_capture_state(driver) -> tuple[float, int, int, int]:
    """Current scroll/capture state: scrollY, viewport height, doc height, text len."""
    try:
        data = (
            driver.execute_script(r"""
            // body.scrollHeight stays in the body's own units under CSS
            // body zoom — scale it so doc_h matches the real scroll range.
            var z = parseFloat(window.__vad_zoom || '1') || 1;
            return {
                y: window.scrollY || window.pageYOffset || 0,
                vh: window.innerHeight || 0,
                doc_h: Math.max(document.documentElement.scrollHeight || 0,
                                z * ((document.body && document.body.scrollHeight) || 0)),
                text_len: ((document.body && document.body.innerText) || '').length
            };
        """)
            or {}
        )
        return (
            float(data.get("y") or 0),
            int(data.get("vh") or 0),
            int(data.get("doc_h") or 0),
            int(data.get("text_len") or 0),
        )
    except Exception:
        return 0.0, 0, 0, 0


def _wait_for_scroll_capture_ready(
    driver, target_y: float, before_y: float, log=None, label: str = ""
) -> tuple[float, int, int]:
    """Wait until a segment scroll has actually landed and the page is quiet.

    This is not a fixed delay: it polls scrollY/doc height/body text length and
    returns as soon as the scroll has moved or reached the requested target and
    that state stays stable for _SETTLE_QUIET_MS. It prevents screenshots from
    being taken while the browser is still painting lazy-loaded content after a
    scroll.
    """
    quiet_ms = max(50, _SETTLE_QUIET_MS)
    deadline = time.time() + 2.0
    last_sig = None
    stable_since = time.time()
    last_state = _scroll_capture_state(driver)
    while True:
        y, vh, doc_h, text_len = _scroll_capture_state(driver)
        last_state = (y, vh, doc_h, text_len)
        sig = (round(y), vh, doc_h, text_len)
        now = time.time()
        if sig != last_sig:
            last_sig = sig
            stable_since = now
        scroll_done = (
            abs(y - float(target_y)) <= 8
            or abs(y - float(before_y)) > 8
            or (vh and doc_h and y + vh >= doc_h - 4)
        )
        quiet = (now - stable_since) * 1000 >= quiet_ms
        if scroll_done and quiet:
            return y, vh, doc_h
        if now >= deadline:
            if log:
                log(
                    f"[visual] scroll-settle timeout{(' for ' + label) if label else ''}: "
                    f"target={target_y:.1f}, y={y:.1f}, vh={vh}, doc_h={doc_h}"
                )
            return y, vh, doc_h
        time.sleep(0.04)


def _capture_page_segments(driver, log) -> list[dict]:
    """Screenshot the WHOLE page as a stack of viewport segments.

    Scrolls from the CURRENT scroll position in exact viewport-height
    steps, so the first content not visible in the previous screenshot
    starts at the top of the next screenshot. Capped at
    _FULLPAGE_MAX_SEGMENTS_PER_ASK per ask (user 2026-06-12: max 4, only
    when the page actually needs them); content below the cap is captured
    on a later turn after Gemini's trailing scroll. Returns
    (segments, covered_bottom) — segments == [] when one viewport already
    covers the page (caller falls back to the single-shot path).
    """
    try:
        vh = int(driver.execute_script("return window.innerHeight;") or 0)
        doc_h = int(
            driver.execute_script(
                "var z = parseFloat(window.__vad_zoom || '1') || 1;"
                "return Math.max(document.documentElement.scrollHeight || 0,"
                " z * ((document.body && document.body.scrollHeight) || 0));"
            )
            or 0
        )
    except Exception:
        return [], True
    if not vh or doc_h <= vh + 40:
        return [], True
    segments: list[dict] = []
    seen_hashes: set[str] = set()
    # Always begin the full-page sweep at the TOP of the page, NOT the current
    # scroll position (user 2026-06-18: "when it scrolls it then starts from
    # there and misses if some fields were not filled above"). Starting mid-page
    # left every field above the current scrollY out of the capture, so Gemini
    # never saw — and never corrected/filled — them. Because the segment cap is
    # effectively the whole page (dynamic, 40 ceiling) and the sweep stops at
    # covered_bottom, starting from the top guarantees the ENTIRE page is
    # captured top-to-bottom every turn; duplicate segments are hash-skipped.
    target_y = 0.0
    covered_bottom = False
    max_segments = max(
        2, min(_FULLPAGE_MAX_SEGMENTS_PER_ASK, _FULLPAGE_HARD_MAX_SEGMENTS)
    )
    for _ in range(max_segments):
        before_y, _before_vh, _before_doc_h, _before_text_len = _scroll_capture_state(
            driver
        )
        try:
            driver.execute_script(
                "window.scrollTo({top: arguments[0], left: 0, behavior: 'instant'});",
                target_y,
            )
        except Exception:
            break
        y, vh, doc_h = _wait_for_scroll_capture_ready(
            driver,
            target_y,
            before_y,
            log=log,
            label=f"full-page segment {len(segments) + 1}",
        )
        # Scroll clamped at the previous segment's offset → real page bottom
        # already captured; bail BEFORE grabbing a duplicate screenshot.
        if segments and abs(y - float(segments[-1]["y"])) < 4:
            covered_bottom = True
            break
        b64 = _grab_viewport_screenshot(driver)
        if not b64:
            break
        shot_hash = hashlib.sha1(b64.encode("ascii", errors="ignore")).hexdigest()
        if shot_hash in seen_hashes:
            log(f"[visual] skipped duplicate full-page screenshot at scrollY={int(y)}")
        else:
            seen_hashes.add(shot_hash)
            screen_no = len(segments) + 1
            ax_text, ax_refs = _cdp_accessibility_snapshot(
                driver,
                max_elements=max(
                    40, int(os.environ.get("AUTO_APPLY_AX_MAX_PER_SCREEN", "180"))
                ),
                ref_prefix=f"s{screen_no}ax",
                log=log,
            )
            segments.append(
                {
                    "y": y,
                    "b64": b64,
                    "ax_text": ax_text,
                    "ax_refs": ax_refs,
                }
            )
        try:
            vh = int(driver.execute_script("return window.innerHeight;") or vh)
            doc_h = int(
                driver.execute_script(
                    "var z = parseFloat(window.__vad_zoom || '1') || 1;"
                    "return Math.max(document.documentElement.scrollHeight || 0,"
                    " z * ((document.body && document.body.scrollHeight) || 0));"
                )
                or doc_h
            )
        except Exception:
            pass
        if y + vh >= doc_h - 4:
            covered_bottom = True
            break
        max_scroll_y = max(0, doc_h - vh)
        next_y = min(y + vh, max_scroll_y)
        if next_y <= y + 4:
            covered_bottom = True
            break
        target_y = next_y
    try:
        # Fire-and-forget restore: nothing reads the page between here and
        # the Gemini ask (every action re-scrolls to its own segment via
        # _seg_scroll_for before probing/executing), so don't burn a settle
        # wait — send the captured screenshots to Gemini immediately
        # (user 2026-06-12: "as soon as the ss process finishes and you
        # scroll up, send all the ss").
        driver.execute_script(
            "window.scrollTo({top: arguments[0], left: 0, behavior: 'instant'});",
            segments[0]["y"] if segments else 0,
        )
    except Exception:
        pass
    if len(segments) >= 2:
        more = "" if covered_bottom else " (page continues below the cap)"
        log(
            f"[visual] full-page capture: {len(segments)} dynamic screenshot "
            f"segment(s) with first-unseen-content steps "
            f"(doc_h={doc_h}, viewport={vh}){more}"
        )
        return segments, covered_bottom
    return [], True


def _pack_segments_for_gemini(
    segments: list[dict], log=print, max_attachments: int | None = None
) -> tuple[list[str], bool]:
    """Return <=10 labeled PNG attachments preserving every viewport segment.

    Every panel receives a visible SCREEN number. Previously, batches below
    Gemini's attachment limit were sent as unlabeled images even though the
    prompt required a ``screen`` field. Gemini consequently returned every
    action as screen 1 and the OS clicked the job description instead of the
    application fields. Larger batches are additionally stacked into collages.
    The boolean return value means that label bars are present, so coordinates
    must be normalized within the panel below its label.
    """
    limit = min(
        _GEMINI_MAX_IMAGE_ATTACHMENTS,
        max(1, int(max_attachments or _GEMINI_MAX_IMAGE_ATTACHMENTS)),
    )
    images = [str(segment.get("b64") or "") for segment in segments]
    images = [value for value in images if value]
    try:
        from PIL import Image, ImageDraw
    except Exception as exc:
        log(
            f"[visual] Pillow unavailable for attachment packing ({exc}); "
            "refusing to discard unseen page screenshots"
        )
        return [], False

    group_size = max(1, (len(images) + limit - 1) // limit)
    packed: list[str] = []
    header_h = 34
    for start in range(0, len(images), group_size):
        group = images[start : start + group_size]
        decoded = [
            Image.open(io.BytesIO(base64.b64decode(value))).convert("RGB")
            for value in group
        ]
        width = max(image.width for image in decoded)
        height = sum(image.height + header_h for image in decoded)
        canvas = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(canvas)
        top = 0
        for offset, image in enumerate(decoded):
            screen_no = start + offset + 1
            draw.rectangle((0, top, width, top + header_h), fill=(18, 18, 18))
            draw.text(
                (12, top + 9),
                f"SCREEN {screen_no} - coordinates are relative to this panel",
                fill=(255, 255, 255),
            )
            top += header_h
            canvas.paste(image, (0, top))
            top += image.height
        output = io.BytesIO()
        canvas.save(output, format="PNG", optimize=True)
        packed.append(base64.b64encode(output.getvalue()).decode("ascii"))

    log(
        f"[visual] labeled {len(images)} raw viewport screenshots as SCREEN "
        f"panels in {len(packed)} attachment(s) (Gemini limit={limit})"
    )
    return packed[:limit], True


_MODAL_SCROLLER_JS = r"""
    var roots = Array.from(document.querySelectorAll(
        '[role=dialog], dialog, artdeco-modal, .artdeco-modal'));
    var best = null;
    roots.forEach(function(root){
        var nodes = [root].concat(Array.from(root.querySelectorAll('*')));
        nodes.forEach(function(n){
            if (!(n instanceof Element)) return;
            if (n.scrollHeight <= n.clientHeight + 40) return;
            var s = getComputedStyle(n);
            if (!/(auto|scroll)/.test(s.overflowY || '')) return;
            var r = n.getBoundingClientRect();
            if (r.width < 200 || r.height < 120) return;
            if (s.display === 'none' || s.visibility === 'hidden') return;
            if (!best || n.scrollHeight > best.scrollHeight) best = n;
        });
    });
    return best;
"""


def _modal_scroll_state(driver) -> dict:
    """Scroll state of the Easy Apply modal's inner scroller (or {})."""
    try:
        return (
            driver.execute_script(
                "var best = (function(){" + _MODAL_SCROLLER_JS + "})();"
                "if (!best) return {};"
                "return {found: true, top: best.scrollTop || 0,"
                " ch: best.clientHeight || 0, sh: best.scrollHeight || 0};"
            )
            or {}
        )
    except Exception:
        return {}


def _modal_scroll_to(driver, top: float) -> float:
    """Set the modal scroller's scrollTop; return the ACTUAL resulting top
    once it has stabilized (React can re-render and adjust it)."""
    try:
        driver.execute_script(
            "var best = (function(){" + _MODAL_SCROLLER_JS + "})();"
            "if (best) best.scrollTop = arguments[0];",
            float(top),
        )
    except Exception:
        return -1.0
    last = -1.0
    deadline = time.time() + 1.5
    while time.time() < deadline:
        st = _modal_scroll_state(driver)
        cur = float(st.get("top", -1.0) if st else -1.0)
        if cur == last:
            return cur
        last = cur
        time.sleep(0.06)
    return last


def _capture_modal_segments(driver, log) -> list[dict]:
    """Screenshot the WHOLE Easy Apply modal as scrollTop segments.

    Same contract as _capture_page_segments, but scrolls the modal's inner
    container instead of the window (no zoom). Each viewport screenshot is
    taken with the modal at a recorded scrollTop; restoring that scrollTop
    makes the segment's coordinates live again. Returns
    (segments, covered_bottom); segments == [] when the modal fits one
    viewport or no modal scroller exists (caller falls back to the
    single-shot path).
    """
    st = _modal_scroll_state(driver)
    if not st.get("found"):
        return [], True
    ch, sh = int(st.get("ch") or 0), int(st.get("sh") or 0)
    if not ch or sh <= ch + 40:
        return [], True
    segments: list[dict] = []
    seen_hashes: set[str] = set()
    # Start from the CURRENT scrollTop (the run loop scroll-tops the modal
    # before capture unless the last action was Gemini's own scroll — same
    # continuation contract as _capture_page_segments).
    target = float(st.get("top") or 0)
    covered_bottom = False
    for _ in range(
        max(2, min(_EA_FULLPAGE_MAX_SEGMENTS_PER_ASK, _FULLPAGE_HARD_MAX_SEGMENTS))
    ):
        y = _modal_scroll_to(driver, target)
        if y < 0:
            break
        _settle_after_action(driver, _FAST_ACTION_SETTLE_SECONDS)
        st = _modal_scroll_state(driver)
        y = float(st.get("top", y) if st else y)
        ch = int(st.get("ch") or ch)
        sh = int(st.get("sh") or sh)
        if segments and abs(y - float(segments[-1]["y"])) < 4:
            covered_bottom = True
            break
        b64 = _grab_viewport_screenshot(driver)
        if not b64:
            break
        shot_hash = hashlib.sha1(b64.encode("ascii", errors="ignore")).hexdigest()
        if shot_hash in seen_hashes:
            log(f"[visual] skipped duplicate modal screenshot at scrollTop={int(y)}")
        else:
            seen_hashes.add(shot_hash)
            segments.append({"y": y, "b64": b64})
        if y + ch >= sh - 4:
            covered_bottom = True
            break
        next_y = min(y + ch, max(0, sh - ch))
        if next_y <= y + 4:
            covered_bottom = True
            break
        target = next_y
    try:
        _modal_scroll_to(driver, segments[0]["y"] if segments else 0)
    except Exception:
        pass
    if len(segments) >= 2:
        log(
            f"[visual] modal full-page capture: {len(segments)} screenshot "
            f"segment(s) (scrollHeight={sh}, visible={ch})"
        )
        return segments, covered_bottom
    return [], True


# Fixed pause AFTER a segment scroll, BEFORE the action executes. Cut 1.5s → 0.5s
# (user 2026-06-13: "delete the 1.5 sec rule and put 0.5 sec instead" — the long
# pause made filling sluggish). The DOM-quiet poll alone returns while CSS
# animations / sticky-header reflows are still visually moving (they don't mutate
# the DOM), so 0.5s still gives the layout a moment to settle without the drag.
# Only applies when the scroll actually moved — actions already on the right
# segment stay instant.
_SEGMENT_SCROLL_SETTLE_S = float(
    os.environ.get("AUTO_APPLY_SEGMENT_SCROLL_SETTLE_S", "0.5")
)


def _scroll_to_segment(driver, seg_y: float, modal: bool = False) -> bool:
    """Put the page (or the Easy Apply modal) back at a captured segment's
    scroll offset so that segment's screenshot coordinates are live.

    Returns True iff the page/modal is now actually AT seg_y (within
    tolerance). The caller uses a False return to SKIP the coordinate action
    rather than click a wrong element — this is the exact failure that got
    full-page capture disabled on 2026-06-12 (Workday stayed at the wrong
    scrollY while a 'screen 1' coordinate fired, hitting the wrong element).
    """
    _TOL = 36.0  # px; segments are ~viewport-height apart, so this is tight.
    if modal:
        try:
            st = _modal_scroll_state(driver)
            if not st.get("found"):
                # No modal scroll container found — can't restore; treat the
                # current position as authoritative only if already close.
                return True
            if abs(float(st.get("top") or 0) - float(seg_y)) > 8:
                _modal_scroll_to(driver, float(seg_y))
                time.sleep(_SEGMENT_SCROLL_SETTLE_S)
            st2 = _modal_scroll_state(driver)
            return (
                bool(st2.get("found"))
                and abs(float(st2.get("top") or 0) - float(seg_y)) <= _TOL
            )
        except Exception:
            return False
    try:
        cur = float(driver.execute_script("return window.scrollY;") or 0)
        if abs(cur - float(seg_y)) > 8:
            before_y, _before_vh, _before_doc_h, _before_text_len = (
                _scroll_capture_state(driver)
            )
            driver.execute_script(
                "window.scrollTo({top: arguments[0], left: 0, behavior: 'instant'});",
                float(seg_y),
            )
            _wait_for_scroll_capture_ready(
                driver, float(seg_y), before_y, log=None, label="action screen"
            )
            time.sleep(_SEGMENT_SCROLL_SETTLE_S)
        # VERIFY the scroll actually landed (sticky headers / scroll-jacking
        # pages can clamp scrollY to a different value than requested).
        cur2 = float(driver.execute_script("return window.scrollY;") or 0)
        return abs(cur2 - float(seg_y)) <= _TOL
    except Exception:
        return False


def _settle_after_action(driver, settle_seconds: float = 0.6) -> None:
    """Return as soon as the page settles after the previous action.

    Settled = no DOM mutations for _SETTLE_QUIET_MS. `settle_seconds` is a
    CAP, not a fixed wait: an already-quiet page returns after one quiet
    window (~150ms) and a page mid-transition returns the moment its
    mutations stop — so the next screenshot is taken immediately once the
    page is stable, never after an arbitrary fixed delay.
    """
    if settle_seconds <= 0:
        return
    quiet_ms = max(50, _SETTLE_QUIET_MS)
    cap_ms = max(int(settle_seconds * 1000), quiet_ms + 50)
    try:
        driver.set_script_timeout(int(cap_ms / 1000) + 5)
        driver.execute_async_script(
            "var done = arguments[arguments.length - 1];"
            "var quiet = arguments[0], cap = arguments[1];"
            "var t0 = performance.now(), last = t0, obs;"
            "try {"
            "  obs = new MutationObserver(function(){ last = performance.now(); });"
            "  obs.observe(document, {subtree: true, childList: true,"
            "                         attributes: true, characterData: true});"
            "} catch (e) {}"
            "(function check(){"
            "  var now = performance.now();"
            "  if (now - last >= quiet || now - t0 >= cap) {"
            "    try { if (obs) obs.disconnect(); } catch (e) {}"
            "    done(Math.round(now - t0));"
            "  } else { setTimeout(check, 40); }"
            "})();",
            quiet_ms,
            cap_ms,
        )
    except Exception:
        time.sleep(min(0.4, settle_seconds))


_CLOUDFLARE_INTERSTITIAL_WAIT_S = float(
    os.environ.get("AUTO_APPLY_CLOUDFLARE_WAIT_S", "20")
)


def _cloudflare_interstitial(driver) -> bool:
    """True when the current document is a Cloudflare challenge interstitial.

    A Turnstile interstitial keeps the target URL and reports
    readyState=complete while the challenge is still running, so the page
    looks "loaded" to a navigation wait. Detecting it lets the bot wait for
    the automatic redirect instead of acting on the challenge page
    (Pinterest 2026-11-09).
    """
    try:
        probe = driver.execute_script(
            r"""
            try {
                var title = String(document.title || '').toLowerCase();
                var body = String((document.body && document.body.innerText) || '')
                             .toLowerCase();
                return {
                    title: title.slice(0, 120),
                    body: body.slice(0, 600),
                    node: !!(document.getElementById('challenge-running') ||
                             document.getElementById('cf-challenge-running') ||
                             document.querySelector('#cf-please-wait, .cf-browser-verification')),
                    frame: !!document.querySelector(
                        "iframe[src*='challenges.cloudflare.com']")
                };
            } catch (e) { return null; }
            """
        )
    except Exception:
        return False
    if not isinstance(probe, dict):
        return False
    title = str(probe.get("title") or "")
    body = str(probe.get("body") or "")
    if probe.get("node"):
        return True
    if any(
        marker in title
        for marker in ("just a moment", "checking your browser", "attention required")
    ):
        return True
    if probe.get("frame") and "verify you are human" in body:
        return True
    return False


def _wait_for_cloudflare_clear(driver, log=print, timeout_s: float = 20.0) -> bool:
    """Wait for a Cloudflare interstitial to clear itself.

    Turnstile interstitials normally redirect to the real page within a few
    seconds. Parking on the first probe wastes a solvable application, so
    give the challenge a bounded chance to finish before reporting failure.
    """
    if not _cloudflare_interstitial(driver):
        return False
    log(
        f"[visual] Cloudflare interstitial detected — waiting up to "
        f"{int(timeout_s)}s for it to clear"
    )
    deadline = time.time() + max(1.0, float(timeout_s))
    while time.time() < deadline:
        time.sleep(1.5)
        if not _cloudflare_interstitial(driver):
            log("[visual] Cloudflare interstitial cleared on its own")
            return True
    log("[visual] Cloudflare interstitial is still present")
    return False


def _visible_captcha_now(driver) -> bool:
    """Strict visible-widget probe, tolerant of solver import failures.

    Returns True when the probe cannot run, so callers keep the conservative
    "a challenge may still be present" behaviour instead of parking-free
    optimism.
    """
    try:
        import captcha_solver as _cs
    except Exception:
        return True
    try:
        return bool(_cs._visible_captcha_present(driver))
    except Exception:
        return True


def _url_is_known_bot_blocked(driver) -> bool:
    """True when this URL pattern has already failed a bot block repeatedly."""
    try:
        return bool(eas.is_url_known_blocked(driver.current_url or ""))
    except Exception:
        return False


def _park_cloudflare_bot_block(driver, log=print) -> str:
    """Record a persistent Cloudflare block and return the bot_block status."""
    try:
        count = eas.record_bot_block(driver.current_url or "")
        log(f"[visual] recorded bot block #{count} for this URL pattern")
    except Exception:
        pass
    run_visual_apply.last_review_reason = (
        "Cloudflare bot block persists after automatic recovery; retry later"
    )
    return "bot_block"


_ERROR_BANNER_SELECTORS = (
    "#et-ef-content-ftf-errorMessages",
    "[id*='errorMessages']",
    "[id*='error-messages']",
    "[class*='errorMessages']",
    "[class*='error-message']",
    "[role='alert']",
    ".alert-danger",
    ".error-banner",
    "[class*='errorBanner']",
)

_RESIDENCE_LABEL_KEYS = (
    ("country", ("country", "nation")),
    ("state", ("state", "province", "region", "county")),
    ("city", ("city", "town", "municipality")),
    ("zip_code", ("zip", "postal")),
    ("address_line_1", ("address", "street")),
)


def _page_error_banner_text(driver, max_chars: int = 400) -> str:
    """Return the visible page error-summary text, or "" when none is shown.

    Taleo refuses to advance with "Errors occurred on this page … You must
    select ALL possible values in the section Place of Residence" while the
    offending selects still show a placeholder and none is marked required, so
    `progress_state` reports required-missing=0 and the visual loop re-plans the
    same screenshot until it gives up (Cognizant 2026-11-09).
    """
    try:
        text = driver.execute_script(
            r"""
            try {
                var sels = arguments[0];
                var best = '';
                for (var i = 0; i < sels.length; i++) {
                    var nodes;
                    try { nodes = document.querySelectorAll(sels[i]); }
                    catch (e) { continue; }
                    for (var j = 0; j < nodes.length; j++) {
                        var n = nodes[j];
                        var r = n.getBoundingClientRect();
                        if (!r.width || !r.height) continue;
                        var t = String(n.innerText || n.textContent || '')
                                    .replace(/\s+/g, ' ').trim();
                        if (t && t.length > best.length) best = t;
                    }
                }
                if (best) return best;
                var all = document.querySelectorAll('body *');
                for (var k = 0; k < all.length; k++) {
                    var e = all[k];
                    if (e.children.length) continue;
                    var rt = e.getBoundingClientRect();
                    if (!rt.width || !rt.height) continue;
                    var tx = String(e.textContent || '')
                                .replace(/\s+/g, ' ').trim();
                    if (!tx || tx.length > 300) continue;
                    if (/^(errors? occurred|could not proceed|you must select)/i
                        .test(tx)) {
                        return tx;
                    }
                }
                return '';
            } catch (e) { return ''; }
            """,
            list(_ERROR_BANNER_SELECTORS),
        )
    except Exception:
        return ""
    return str(text or "").strip()[:max_chars]


_SELECT_REPAIR_SCAN_JS = r"""
    try {
        var MAX_OPTS = 400;
        var labelOf = function (e) {
            var parts = [];
            var push = function (t) {
                var s = String(t || '').replace(/\s+/g, ' ').trim();
                if (s) parts.push(s);
            };
            try {
                if (e.id) {
                    var l = document.querySelector(
                        'label[for="' + e.id.replace(/"/g, '\\"') + '"]');
                    if (l) push(l.innerText || l.textContent);
                }
            } catch (err) {}
            try {
                var labels = e.labels || [];
                for (var i = 0; i < labels.length; i++) {
                    push(labels[i].innerText || labels[i].textContent);
                }
            } catch (err) {}
            try {
                var tr = e.closest('tr');
                if (tr) {
                    var cells = tr.querySelectorAll('th, .labelcell, label, legend');
                    for (var j = 0; j < cells.length && j < 2; j++) {
                        push(cells[j].innerText || cells[j].textContent);
                    }
                }
            } catch (err) {}
            try {
                var prev = e.previousElementSibling, hops = 0;
                while (prev && hops < 4) {
                    if (/^(LABEL|SPAN|DIV|TD|TH|P)$/.test(prev.tagName)) {
                        var pt = String(prev.innerText || prev.textContent || '')
                                     .replace(/\s+/g, ' ').trim();
                        if (pt && pt.length <= 120) { push(pt); break; }
                    }
                    prev = prev.previousElementSibling;
                    hops++;
                }
            } catch (err) {}
            try {
                push(e.getAttribute('aria-label'));
                push(e.getAttribute('title'));
                push(e.getAttribute('name'));
                push(e.id);
            } catch (err) {}
            try {
                var sec = e.closest('fieldset');
                if (sec) {
                    var legend = sec.querySelector('legend');
                    if (legend) push(legend.innerText || legend.textContent);
                }
            } catch (err) {}
            return parts.join(' | ');
        };
        var out = [], seen = 0;
        var selects = document.querySelectorAll('select');
        for (var k = 0; k < selects.length; k++) {
            var e = selects[k];
            if (e.disabled || e.multiple) continue;
            var r = e.getBoundingClientRect();
            var st = getComputedStyle(e);
            if (!r.width || !r.height || st.visibility === 'hidden' ||
                st.display === 'none') continue;
            var opts = Array.from(e.options);
            if (opts.length < 2) continue;
            var first = opts[0];
            var placeholder = !String(first.value || '').trim() ||
                /^-1$/.test(String(first.value)) ||
                /^(-+|select|choose|please|none|not selected)\b/i.test(
                    String(first.textContent || '').trim());
            var cur = String(e.value || '').trim();
            var empty = !cur || cur === '-1' ||
                (placeholder && (e.selectedIndex === 0 ||
                                  cur === String(first.value)));
            if (!empty) continue;
            var choices = [];
            for (var m = 0; m < opts.length && m < MAX_OPTS; m++) {
                var o = opts[m];
                if (o.disabled) continue;
                if (m === 0 && placeholder) continue;
                var ov = String(o.value || '').trim();
                if (!ov && placeholder) continue;
                choices.push({
                    text: String(o.textContent || '').trim(),
                    value: ov
                });
            }
            if (!choices.length) continue;
            e.setAttribute('data-jt-repair', String(seen));
            out.push({
                index: seen,
                label: labelOf(e),
                value: cur,
                options: choices
            });
            seen++;
            if (seen >= 12) break;
        }
        return out;
    } catch (e) { return []; }
"""


def _applicant_location_values(applicant) -> dict:
    """Country/state/city/zip/address from the applicant profile."""
    profile = {}
    try:
        getter = getattr(applicant, "profile", None)
        if callable(getter):
            profile = getter() or {}
        if not profile:
            data = getattr(applicant, "data", None) or {}
            if isinstance(data, dict):
                profile = data.get("profile") or {}
    except Exception:
        profile = {}
    if not isinstance(profile, dict):
        return {}
    values = {}
    for key in ("country", "state", "city", "zip_code", "address_line_1"):
        text = str(profile.get(key) or "").strip()
        if text:
            values[key] = text
    return values


def _residence_key_for_label(label: str):
    """Map a control label to an applicant location field, if it is one."""
    text = str(label or "").casefold()
    if not text:
        return None
    if "phone" in text or "fax" in text or "dial" in text:
        return None
    for key, words in _RESIDENCE_LABEL_KEYS:
        for word in words:
            if re.search(rf"(?<![a-z]){re.escape(word)}(?![a-z])", text):
                return key
    return None


def _norm_choice(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold()).strip()


def _pick_location_option(options, wanted: str):
    """Best option dict for a saved location value, or None when unsure."""
    wanted_norm = _norm_choice(wanted)
    if not wanted_norm or not options:
        return None
    exact = [
        o
        for o in options
        if isinstance(o, dict)
        and (
            _norm_choice(o.get("text")) == wanted_norm
            or _norm_choice(o.get("value")) == wanted_norm
        )
    ]
    if exact:
        return exact[0]
    contains = [
        o
        for o in options
        if isinstance(o, dict)
        and (
            wanted_norm in _norm_choice(o.get("text"))
            or wanted_norm in _norm_choice(o.get("value"))
        )
    ]
    if contains:
        contains.sort(key=lambda o: len(str(o.get("text") or "")))
        return contains[0]
    reverse = [
        o
        for o in options
        if isinstance(o, dict)
        and len(_norm_choice(o.get("text"))) >= 3
        and _norm_choice(o.get("text")) in wanted_norm
    ]
    if len(reverse) == 1:
        return reverse[0]
    return None


def _repair_incomplete_sections(
    driver, applicant, log=print, banner_text: str = "", max_passes: int = 3
):
    """Fill empty Place-of-Residence selects that block a Taleo submission.

    Taleo's "Personal Information" flow refuses to continue while Country /
    State / City selects keep their placeholder, but marks none of them
    required, so nothing else in the pipeline notices. Only labels that map to
    saved applicant location data are touched; anything ambiguous is left for
    the planner. Returns the applied repairs for logging/tests.
    """
    values = _applicant_location_values(applicant)
    if not values:
        return []
    repairs = []
    applied_keys = set()
    for _pass in range(max(1, int(max_passes))):
        try:
            candidates = driver.execute_script(_SELECT_REPAIR_SCAN_JS) or []
        except Exception:
            break
        if not isinstance(candidates, list) or not candidates:
            break
        applied = 0
        for item in candidates:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "")
            key = _residence_key_for_label(label)
            if not key or key not in values:
                continue
            choice = _pick_location_option(item.get("options") or [], values[key])
            if not choice:
                continue
            wanted = str(choice.get("text") or choice.get("value") or "").strip()
            if (key, wanted) in applied_keys:
                continue
            applied_keys.add((key, wanted))
            try:
                target = driver.find_element(
                    "css selector", f'[data-jt-repair="{item.get("index")}"]'
                )
            except Exception:
                continue
            ok, _detail = select_option(driver, target, wanted)
            if not ok:
                ok, _detail = select_option(
                    driver, target, str(choice.get("value") or "").strip()
                )
            if not ok:
                continue
            applied += 1
            repairs.append(f"{label or key} -> {wanted}")
            log(f"[form-repair] {label or key} -> {wanted}")
        if not applied:
            break
        time.sleep(0.8)
    return repairs


def _cloudflare_checkbox_point(driver):
    """Center of a Turnstile checkbox, piercing open shadow roots.

    Cloudflare's interstitial renders the widget inside a shadow root, so
    document.querySelectorAll('iframe') reports zero frames and the generic
    captcha solver has nothing to click (Pinterest 2026-11-09).
    """
    try:
        pt = driver.execute_script(
            r"""
            try {
                var out = [];
                var walk = function (node) {
                    if (!node || !node.querySelectorAll) return;
                    try {
                        var boxes = node.querySelectorAll('input[type="checkbox"]');
                        for (var i = 0; i < boxes.length; i++) out.push(boxes[i]);
                    } catch (e) {}
                    try {
                        var all = node.querySelectorAll('*');
                        for (var j = 0; j < all.length; j++) {
                            if (all[j].shadowRoot) walk(all[j].shadowRoot);
                        }
                    } catch (e) {}
                };
                walk(document);
                for (var k = 0; k < out.length; k++) {
                    var r = out[k].getBoundingClientRect();
                    if (r.width >= 8 && r.height >= 8 &&
                        r.top >= 0 && r.left >= 0 &&
                        r.top < innerHeight && r.left < innerWidth) {
                        return {
                            x: Math.round(r.left + r.width / 2),
                            y: Math.round(r.top + r.height / 2)
                        };
                    }
                }
                return null;
            } catch (e) { return null; }
            """
        )
    except Exception:
        return None
    return pt if isinstance(pt, dict) else None


def _recover_cloudflare_interstitial(driver, log=print, reloads: int = 2) -> bool:
    """Clear a Cloudflare interstitial deterministically.

    Order: let it finish on its own, reload (a fresh navigation often gets a
    clearance cookie), then click the shadow-DOM Turnstile checkbox with
    trusted CDP input. Bounded; never loops.
    """
    if not _cloudflare_interstitial(driver):
        return False
    if _wait_for_cloudflare_clear(driver, log, timeout_s=15.0):
        return True
    for attempt in range(max(1, int(reloads))):
        log(
            "[visual] Cloudflare interstitial persists — reloading "
            f"({attempt + 1}/{reloads})"
        )
        try:
            driver.refresh()
        except Exception as exc:
            log(f"[visual] Cloudflare reload failed ({exc!r})")
            return False
        _wait_for_page_load(driver, timeout_s=8.0, log=log, label="cloudflare reload")
        if not _cloudflare_interstitial(driver):
            log("[visual] Cloudflare interstitial cleared after reload")
            return True
    point = _cloudflare_checkbox_point(driver)
    if point:
        log(
            "[visual] Cloudflare checkbox found in the shadow DOM at "
            f"({point['x']},{point['y']}) — trusted click"
        )
        try:
            cdp = driver.execute_cdp_cmd
            cdp(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": point["x"], "y": point["y"]},
            )
            time.sleep(0.2)
            cdp(
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": point["x"],
                    "y": point["y"],
                    "button": "left",
                    "clickCount": 1,
                },
            )
            time.sleep(0.1)
            cdp(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": point["x"],
                    "y": point["y"],
                    "button": "left",
                    "clickCount": 1,
                },
            )
        except Exception as exc:
            log(f"[visual] Cloudflare checkbox click failed ({exc!r})")
        if _wait_for_cloudflare_clear(driver, log, timeout_s=15.0):
            return True
    else:
        log("[visual] no Cloudflare checkbox exposed in the shadow DOM")
    return False


def _wait_for_page_load(
    driver, timeout_s: float = 10.0, log=print, label: str = ""
) -> bool:
    """Block until document.readyState === 'complete' (or timeout).

    Use after actions that navigate or spawn a new tab — so the next
    screenshot for Gemini sees the loaded page, not a blank/loading state.
    User 2026-06-08: "for if new tab open then wait for loading of web page
    and then take ss and send to gemini".
    """
    deadline = time.time() + max(0.5, timeout_s)
    last_state = ""
    cf_deadline = 0.0
    while time.time() < deadline:
        try:
            state = (
                (driver.execute_script("return document.readyState;") or "")
                .strip()
                .lower()
            )
        except Exception:
            state = ""
        if state and state != last_state:
            last_state = state
        if state == "complete":
            # A Cloudflare Turnstile interstitial also reports
            # readyState=complete while the challenge runs. Treat it as "not
            # loaded yet" and give the automatic redirect a bounded chance
            # (Pinterest 2026-11-09: the bot acted on the interstitial).
            if _cloudflare_interstitial(driver):
                if not cf_deadline:
                    cf_deadline = time.time() + max(
                        1.0, _CLOUDFLARE_INTERSTITIAL_WAIT_S
                    )
                    # The interstitial window must outlive the original page
                    # timeout, otherwise the outer loop exits before the
                    # challenge has a chance to clear.
                    deadline = max(deadline, cf_deadline)
                    if log:
                        log(
                            f"  [page-load] Cloudflare interstitial on "
                            f"{label or 'page'}; waiting for it to clear"
                        )
                if time.time() < cf_deadline:
                    time.sleep(0.5)
                    continue
                if log:
                    log("  [page-load] Cloudflare interstitial did not clear")
            # One extra animation frame so deferred renderers settle.
            try:
                driver.execute_script(
                    "return new Promise(function(r){"
                    "  requestAnimationFrame(function(){ requestAnimationFrame(r); }); });"
                )
            except Exception:
                time.sleep(0.05)
            if log and label:
                log(f"  [page-load] {label} loaded (readyState=complete)")
            return True
        time.sleep(0.15)
    if log:
        log(
            f"  [page-load] {label or 'page'} did NOT reach readyState=complete "
            f"within {timeout_s}s (last={last_state!r}); proceeding anyway"
        )
    return False


# Navigation commits and new-tab spawns are ASYNC relative to the click that
# triggers them. A single instantaneous post-action check raced the browser
# and lost: the OLD document still reported readyState=complete and the same
# URL, so no load-wait ran and the next screenshot captured the PREVIOUS
# page. Grace window (seconds) to poll for the navigation actually starting.
_NAV_COMMIT_GRACE_S = float(os.environ.get("AUTO_APPLY_VISUAL_NAV_GRACE_S", "1.5"))

# How many leading turns run with Gemini Extended Thinking. Extended replies
# took 24-27s vs ~6-10s standard in live runs — the single biggest per-turn
# cost (user 2026-06-11: speed pass). Default: extended on turn 1 only.
_EXTENDED_THINKING_TURNS = int(os.environ.get("AUTO_APPLY_VISUAL_EXTENDED_TURNS", "1"))

# Pages that contain an assessment / coding / aptitude section need real
# reasoning — standard mode answers them poorly (user 2026-06-12). When any
# of these keywords appears in the page/modal text, the turn is forced to
# Gemini EXTENDED mode regardless of turn number.
_EXTENDED_REASONING_KEYWORDS = (
    "assessment",
    "coding challenge",
    "coding test",
    "code test",
    "coding question",
    "coding exercise",
    "technical test",
    "online test",
    "take-home",
    "aptitude",
    "numerical reasoning",
    "verbal reasoning",
    "logical reasoning",
    "logic puzzle",
    "brain teaser",
    "timed test",
    "hackerrank",
    "codility",
    "codesignal",
    "leetcode",
    "testgorilla",
    "criteria corp",
    "pymetrics",
    "math problem",
    "solve the following",
    "english test",
    "grammar test",
    "proctored",
)


def _needs_extended_reasoning(driver) -> bool:
    """True when the current page/modal text contains assessment-style
    keywords that need Gemini's extended-thinking mode."""
    try:
        txt = (
            driver.execute_script(
                "return ((document.body && document.body.innerText) || '')"
                ".slice(0, 20000);"
            )
            or ""
        ).lower()
    except Exception:
        return False
    return any(k in txt for k in _EXTENDED_REASONING_KEYWORDS)


def _arm_nav_token(driver) -> None:
    """Mark the CURRENT document so a later poll can tell whether a click
    replaced it. The token lives on `window`, so any committed navigation
    (same tab) produces a fresh window without it."""
    try:
        driver.execute_script("window.__vad_nav_token = true;")
    except Exception:
        pass


def _poll_nav_or_new_tab(
    driver, pre_handles_n: int, pre_url: str, log=print, grace_s: float | None = None
) -> str:
    """Poll briefly after a page-changing action for what actually happened.

    Returns:
      "new_tab" — a window handle appeared beyond `pre_handles_n`
      "nav"     — the nav token vanished (new document committed in this tab)
                  or the URL changed or the driver briefly erred (mid-commit)
      "none"    — grace window expired with the same document still in place
    """
    grace = _NAV_COMMIT_GRACE_S if grace_s is None else grace_s
    deadline = time.time() + max(0.0, grace)
    while True:
        try:
            if pre_handles_n and len(driver.window_handles) > pre_handles_n:
                return "new_tab"
        except Exception:
            pass
        try:
            if (driver.current_url or "") != pre_url:
                return "nav"
        except Exception:
            return "nav"  # driver call failing usually means mid-navigation
        try:
            if not bool(driver.execute_script("return !!window.__vad_nav_token;")):
                return "nav"
        except Exception:
            return "nav"
        if time.time() >= deadline:
            return "none"
        time.sleep(0.1)


@requires_desktop
def _calibrate_viewport_to_screen(driver, vx: int, vy: int) -> tuple[int, int]:
    """Translate viewport pixels to screen pixels without browser-side input."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

        vw = int(driver.execute_script("return window.innerWidth;") or 0)
        vh = int(driver.execute_script("return window.innerHeight;") or 0)
        rect = driver.get_window_rect()
        hwnd = None
        try:
            import pygetwindow as gw

            for w in gw.getAllWindows():
                try:
                    if (
                        w.visible
                        and abs(w.left - rect["x"]) < 8
                        and abs(w.top - rect["y"]) < 8
                    ):
                        hwnd = int(w._hWnd)
                        break
                except Exception:
                    continue
        except Exception:
            hwnd = None

        if hwnd and vw and vh:
            child_rects: list[tuple[int, int, int, int, str]] = []

            class RECT(ctypes.Structure):
                _fields_ = [
                    ("left", wintypes.LONG),
                    ("top", wintypes.LONG),
                    ("right", wintypes.LONG),
                    ("bottom", wintypes.LONG),
                ]

            EnumChildProc = ctypes.WINFUNCTYPE(
                wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
            )

            def _add_child(ch, _param):
                try:
                    if not user32.IsWindowVisible(ch):
                        return True
                    r = RECT()
                    user32.GetWindowRect(ch, ctypes.byref(r))
                    buf = ctypes.create_unicode_buffer(256)
                    user32.GetClassNameW(ch, buf, 256)
                    child_rects.append(
                        (
                            int(r.left),
                            int(r.top),
                            int(r.right),
                            int(r.bottom),
                            buf.value or "",
                        )
                    )
                    user32.EnumChildWindows(ch, enum_proc, 0)
                except Exception:
                    pass
                return True

            enum_proc = EnumChildProc(_add_child)
            user32.EnumChildWindows(hwnd, enum_proc, 0)
            best = None
            best_score = 10**9
            for left, top, right, bottom, cls in child_rects:
                width = right - left
                height = bottom - top
                if width <= 0 or height <= 0:
                    continue
                if width < max(100, vw * 0.70) or height < max(100, vh * 0.70):
                    continue
                class_bonus = -10000 if "Chrome_RenderWidgetHostHWND" in cls else 0
                score = abs(width - vw) + abs(height - vh) + class_bonus
                if score < best_score:
                    best_score = score
                    best = (left, top, width, height)
            if best:
                left, top, width, height = best
                sx = left + (float(vx) * width / max(1, vw))
                sy = top + (float(vy) * height / max(1, vh))
                return _scale_browser_point_to_os(driver, sx, sy)
    except Exception:
        pass
    try:
        ch = (driver.execute_script("return window.outerHeight;") or 0) - (
            driver.execute_script("return window.innerHeight;") or 0
        )
        cw = (driver.execute_script("return window.outerWidth;") or 0) - (
            driver.execute_script("return window.innerWidth;") or 0
        )
        wx = (
            driver.execute_script("return window.screenLeft || window.screenX || 0;")
            or 0
        )
        wy = (
            driver.execute_script("return window.screenTop || window.screenY || 0;")
            or 0
        )
        return _scale_browser_point_to_os(
            driver, wx + max(0, cw) / 2 + vx, wy + max(0, ch) + vy
        )
    except Exception:
        return vx, vy


def _element_at(driver, vx: int, vy: int) -> dict:
    """Return a description of the DOM element at viewport (vx, vy).
    Used for pre-action sanity (refuse CLICK on decorative void) and
    post-action verification (confirm the click landed on the intended kind
    of element)."""
    try:
        return (
            driver.execute_script(
                r"""
            var x = arguments[0], y = arguments[1];
            var el = document.elementFromPoint(x, y);
            if (!el) return {tag: null, actionable: false, reason: 'no element'};
            var t = (el.tagName||'').toLowerCase();
            var role = (el.getAttribute('role')||'').toLowerCase();
            var actionable = false;
            var c = el;
            for (var i = 0; i < 6 && c; i++) {
                var tt = (c.tagName||'').toLowerCase();
                var rr = (c.getAttribute('role')||'').toLowerCase();
                if (tt==='button'||tt==='a'||tt==='input'||tt==='textarea'||
                    tt==='select'||tt==='label'||tt==='option'||
                    rr==='button'||rr==='link'||rr==='checkbox'||rr==='radio'||
                    rr==='option'||rr==='menuitem'||rr==='combobox'||
                    rr==='switch'||rr==='tab'||
                    c.onclick||c.tabIndex>=0||
                    (c.getAttribute('contenteditable')||'').length>0) {
                    actionable = true; break;
                }
                // Custom web components (tags with hyphens) that look like
                // buttons/links/inputs: ukg-button, mat-select, mwc-button, etc.
                if (tt.indexOf('-') >= 0 && (
                    tt.indexOf('button') >= 0 || tt.indexOf('btn') >= 0 ||
                    tt.indexOf('link') >= 0 || tt.indexOf('select') >= 0 ||
                    tt.indexOf('input') >= 0 || tt.indexOf('checkbox') >= 0 ||
                    tt.indexOf('radio') >= 0 || tt.indexOf('tab') >= 0 ||
                    tt.indexOf('menu') >= 0 || tt.indexOf('option') >= 0 ||
                    tt.indexOf('toggle') >= 0 || tt.indexOf('switch') >= 0 ||
                    (c.getAttribute('aria-label')||'').length > 0 ||
                    rr.length > 0)) {
                    actionable = true; break;
                }
                c = c.parentElement;
            }
            return {
                tag: t,
                role: role,
                id: el.id || '',
                name: el.getAttribute('name') || '',
                input_type: el.getAttribute('type') || '',
                actionable: actionable,
                text: (el.textContent || el.value || el.placeholder ||
                       el.getAttribute('aria-label') || '').slice(0, 80)
            };
        """,
                vx,
                vy,
            )
            or {}
        )
    except Exception:
        return {}


def _element_signature(info: dict) -> tuple:
    """Stable-enough identity for a screenshot coordinate target."""
    if not info:
        return ()
    return (
        (info.get("tag") or "").lower(),
        info.get("id") or "",
        info.get("name") or "",
        (info.get("input_type") or "").lower(),
        (info.get("role") or "").lower(),
        bool(info.get("actionable")),
    )


def _same_element_signature(a: dict, b: dict) -> bool:
    """Return True if a later hit-test still looks like the original target."""
    sig_a = _element_signature(a)
    sig_b = _element_signature(b)
    if not sig_a or not sig_b or sig_a != sig_b:
        return False
    # If no strong identifier exists, compare a small visible-text/placeholder
    # prefix too. This prevents two anonymous adjacent inputs from being
    # treated as interchangeable after layout shifts.
    has_strong_id = bool((a.get("id") or "") or (a.get("name") or ""))
    if has_strong_id:
        return True
    return (a.get("text") or "")[:40] == (b.get("text") or "")[:40]


def _denormalize_action(action: dict, vw: int, vh: int) -> dict:
    """Convert normalized Gemini coords into viewport pixels in-place."""
    nx, ny = action.get("x"), action.get("y")
    if nx is None or ny is None or not vw or not vh:
        return action
    try:
        norm_x = float(nx)
        norm_y = float(ny)
        action["_raw_x"], action["_raw_y"] = nx, ny
        if 0 <= norm_x <= 1000 and 0 <= norm_y <= 1000:
            # Clamp to the last viewport pixel — Gemini legitimately returns
            # edge coords (y=1000) for an element sitting on a segment
            # boundary; refusing them as outside-viewport burned a batch
            # failure slot (live 2026-06-12: click refused at (249,688) in a
            # 754x688 viewport killed screens 2..4). The element probe +
            # rect-center retry still decide what actually gets clicked.
            action["x"] = min(int(round(norm_x / 1000.0 * vw)), max(0, vw - 1))
            action["y"] = min(int(round(norm_y / 1000.0 * vh)), max(0, vh - 1))
        else:
            action["x"], action["y"] = int(norm_x), int(norm_y)
    except Exception:
        pass
    return action


def _cdp_accessibility_snapshot(
    driver, *, max_elements: int = 90, ref_prefix: str = "ax", log=print
) -> tuple[str, dict[str, dict]]:
    """Return a bounded current-viewport AX snapshot with stable turn refs."""
    if os.environ.get("AUTO_APPLY_CDP_AGENT", "1").lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return "", {}
    try:
        viewport = driver.execute_script(
            "return [window.innerWidth || 0, window.innerHeight || 0];"
        )
        vw, vh = int(viewport[0]), int(viewport[1])
        nodes = (
            driver.execute_cdp_cmd("Accessibility.getFullAXTree", {}).get("nodes", [])
            or []
        )
    except Exception as exc:
        log(f"[cdp-agent] accessibility snapshot unavailable: {exc}")
        return "", {}

    interactive_roles = {
        "button",
        "checkbox",
        "combobox",
        "link",
        "listbox",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "option",
        "radio",
        "searchbox",
        "slider",
        "spinbutton",
        "switch",
        "tab",
        "textbox",
        "treeitem",
    }

    def _value(raw) -> str:
        if isinstance(raw, dict):
            raw = raw.get("value", "")
        return str(raw or "").strip()

    def _props(node: dict) -> dict[str, str]:
        return {
            str(item.get("name") or ""): _value(item.get("value"))
            for item in (node.get("properties") or [])
            if isinstance(item, dict)
        }

    lines: list[str] = []
    refs: dict[str, dict] = {}
    for node in nodes:
        role = _value(node.get("role")).lower()
        backend_id = node.get("backendDOMNodeId")
        if role not in interactive_roles or not backend_id or node.get("ignored"):
            continue
        try:
            model = driver.execute_cdp_cmd(
                "DOM.getBoxModel", {"backendNodeId": int(backend_id)}
            ).get("model", {})
            quad = model.get("border") or model.get("content") or []
            xs = [float(quad[i]) for i in range(0, len(quad), 2)]
            ys = [float(quad[i]) for i in range(1, len(quad), 2)]
            if len(xs) < 4 or len(ys) < 4:
                continue
            left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
            if right <= 0 or bottom <= 0 or left >= vw or top >= vh:
                continue
            if right - left < 2 or bottom - top < 2:
                continue
        except Exception:
            continue

        ref = f"{ref_prefix}{len(refs) + 1}"
        name = _value(node.get("name"))
        native_name = name
        if not name or re.fullmatch(
            r"yes|no|month\.*|year\.*|search(?: schools?)?\.*|start typing\.*|select(?: one)?\.*|please select",
            name,
            re.I,
        ):
            try:
                object_id = driver.execute_cdp_cmd(
                    "DOM.resolveNode", {"backendNodeId": int(backend_id)}
                )["object"]["objectId"]
                inferred = (
                    driver.execute_cdp_cmd(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": object_id,
                            "returnByValue": True,
                            "functionDeclaration": "function(){" + FIELD_QUESTION_JS + r"""
                      if(this.getAttribute('role')==='combobox'){
                        const question=fieldQuestion(this);
                        if(question)return question;
                      }
                      let label='';
                      for(let p=this.parentElement,n=0;p&&n<4&&p.tagName!=='BODY';p=p.parentElement,n++){
                        const labels=Array.from(p.children).filter(e=>e.tagName==='LABEL'||e.tagName==='LEGEND');
                        if(labels.length===1){label=labels[0].textContent.trim();break;}
                      }
                      if(!label)return '';
                      const text=(this.innerText||'').trim();
                      if(this.tagName==='BUTTON'&&/^(yes|no)$/i.test(text))return text+' button for '+label;
                      if(this.tagName==='SELECT'){
                        const hint=(this.options[0]?.textContent||'').replace(/\.+$/,'').trim();
                        return label+(/^(month|year)$/i.test(hint)?' '+hint:'');
                      }
                      return label;
                    }""",
                        },
                    )
                    .get("result", {})
                    .get("value")
                )
                if inferred:
                    name = inferred
            except Exception:
                pass
        choice_metadata = {}
        if role in ("radio", "checkbox"):
            try:
                from external_control_identity import CHOICE_METADATA_JS

                object_id = driver.execute_cdp_cmd(
                    "DOM.resolveNode", {"backendNodeId": int(backend_id)}
                )["object"]["objectId"]
                choice_metadata = (
                    driver.execute_cdp_cmd(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": object_id,
                            "returnByValue": True,
                            "functionDeclaration": CHOICE_METADATA_JS,
                        },
                    )
                    .get("result", {})
                    .get("value")
                    or {}
                )
                if not isinstance(choice_metadata, dict):
                    choice_metadata = {}
                if choice_metadata.get("group_name") and choice_metadata.get(
                    "option_name"
                ):
                    name = (
                        choice_metadata["option_name"]
                        + " "
                        + role
                        + " for "
                        + choice_metadata["group_name"]
                    )
            except Exception:
                pass
        value = _value(node.get("value"))
        props = _props(node)
        state = []
        for key in ("required", "checked", "selected", "expanded", "disabled"):
            if key in props and props.get(key) not in ("", "false", "undefined"):
                state.append(f"{key}={props[key]}")
        detail = f'- {role} "{name}" [ref={ref}]'
        refs[ref] = {
            "backend_node_id": int(backend_id),
            "role": role,
            "name": name,
            "native_name": native_name,
            "expanded": props.get("expanded") in (True, "true"),
            **choice_metadata,
        }
        try:
            dom = driver.execute_cdp_cmd(
                "DOM.describeNode", {"backendNodeId": int(backend_id)}
            )["node"]
            raw_attrs = dom.get("attributes", [])
            attrs = dict(zip(raw_attrs[::2], raw_attrs[1::2]))
            refs[ref].update(
                dom_id=attrs.get("id", ""),
                dom_name=attrs.get("name", ""),
                input_type=attrs.get("type", ""),
                has_popup=attrs.get("aria-haspopup", ""),
                tag=dom.get("localName", ""),
            )
        except Exception:
            pass
        sensitive = refs[ref].get("input_type") == "password" or re.search(
            r"\b(?:password|passcode|verification code|one.time code|security code)\b",
            name, re.I,
        )
        if value and not sensitive:
            detail += f' value="{value[:120]}"'
        if state:
            detail += " " + " ".join(state)
        lines.append(detail)
        if len(refs) >= max_elements:
            break

    if lines:
        log(f"[cdp-agent] captured {len(lines)} visible accessibility refs")
    return "\n".join(lines), refs


def _trim_ax_sections(sections: list[str], max_chars: int = 12000) -> list[str]:
    """Cap total AX prompt size, never dropping required-field lines.

    Multi-segment pages concatenate every segment's tree; without a total
    budget the prompt truncates mid-tree and Gemini loses required fields.
    Required lines (containing "required=") are always kept; remaining
    budget is filled with other lines in original order.
    """
    try:
        budget = max(1000, int(max_chars))
    except Exception:
        budget = 12000
    flat: list[str] = []
    for section in sections or []:
        flat.extend(str(section or "").splitlines())
    required = [ln for ln in flat if "required=" in ln]
    other = [ln for ln in flat if "required=" not in ln]
    kept: list[str] = []
    used = 0
    for ln in required:
        kept.append(ln)
        used += len(ln) + 1
    for ln in other:
        if used + len(ln) + 1 > budget:
            break
        kept.append(ln)
        used += len(ln) + 1
    if not kept:
        return list(sections or [])
    return ["\n".join(kept)]


def _resolve_cdp_action_ref(
    driver, action: dict, ref_map: dict[str, dict], log=print
) -> tuple[bool, str]:
    """Resolve an AX ref to a live viewport center immediately before action."""
    ref = str(action.get("ref") or action.get("element_ref") or "").strip().lower()
    if not ref:
        return True, ""
    target = ref_map.get(ref)
    if not target:
        return False, f"unknown or stale accessibility ref {ref!r}"
    backend_id = int(target["backend_node_id"])
    try:
        if action.get("_external_live_geometry"):
            object_id = driver.execute_cdp_cmd(
                "DOM.resolveNode", {"backendNodeId": backend_id}
            )["object"]["objectId"]
            point = (
                driver.execute_cdp_cmd(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": object_id,
                        "functionDeclaration": "function(){this.scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'});const r=this.getBoundingClientRect();return r.width>0&&r.height>0?{x:r.left+r.width/2,y:r.top+r.height/2}:null;}",
                        "returnByValue": True,
                    },
                )
                .get("result", {})
                .get("value")
            )
            if not point:
                raise ValueError("live target has no visible viewport box")
            action["x"], action["y"] = round(point["x"]), round(point["y"])
        else:
            driver.execute_cdp_cmd(
                "DOM.scrollIntoViewIfNeeded", {"backendNodeId": backend_id}
            )
            model = driver.execute_cdp_cmd(
                "DOM.getBoxModel", {"backendNodeId": backend_id}
            ).get("model", {})
            quad = model.get("border") or model.get("content") or []
            xs = [float(quad[i]) for i in range(0, len(quad), 2)]
            ys = [float(quad[i]) for i in range(1, len(quad), 2)]
            if len(xs) < 4 or len(ys) < 4:
                raise ValueError("CDP returned no usable element box")
            action["x"] = int(round((min(xs) + max(xs)) / 2))
            action["y"] = int(round((min(ys) + max(ys)) / 2))
        action["_cdp_ref"] = ref
        screen_match = re.match(r"s(\d+)ax\d+$", ref)
        if screen_match:
            action["screen"] = int(screen_match.group(1))
        if not action.get("target_desc"):
            action["target_desc"] = target.get("name") or target.get("role") or ref
        try:
            # Coordinates just moved to the ref's live center — the
            # plan-time preflight (captured at Gemini's point) is stale.
            # Re-capture at the resolved point so the staleness gate
            # compares current-vs-current, not stale-vs-current.
            action["_preflight_info"] = _element_at(driver, action["x"], action["y"])
        except Exception:
            action.pop("_preflight_info", None)
        return True, f"resolved {ref} to ({action['x']},{action['y']})"
    except Exception as exc:
        log(f"[cdp-agent] could not resolve {ref}: {exc}")
        return False, f"accessibility ref {ref!r} became stale: {exc}"


# ──────────────────────────────────────────────────────────────────────────
# Action parser
# ──────────────────────────────────────────────────────────────────────────


def _external_target_label(description: str) -> str:
    text = str(description or "").strip()
    text = re.sub(
        r"^(?:(?:first|second|third|fourth|top|bottom)\s+)?(?:textarea|text area|textbox)\s*:\s*",
        "", text, flags=re.I,
    )
    text = re.sub(r"\(\s*if you\b[^)]*\)", "", text, flags=re.I).strip()
    text = re.sub(
        r"^(?:click(?:\s+on)?|focus(?:\s+on)?)\s+(?:the\s+)?"
        r"(?=(?:textarea|text area|textbox|input field|button|link|checkbox|radio|dropdown|combobox)\b)",
        "", text, flags=re.I,
    )
    text = re.sub(
        r"^click(?:\s+on)?\s+(?:the\s+)?(?=(?:submit|next|continue|apply|sign in|log in|login)\b)",
        "", text, flags=re.I,
    )
    text = re.sub(
        r"^(?:paste|type|enter|insert)\s+(?:['\"].*?['\"]|(?:the\s+)?(?:answer|text|value))"
        r"\s+(?:into|in)\s+(?:the\s+)?", "", text, flags=re.I,
    )
    text = re.sub(
        r"^(?:radio button|checkbox|button|link|textarea|text area|textbox|input field|dropdown|combobox)\s+(?:for|labeled|labelled|named)\s+",
        "",
        text,
        flags=re.I,
    )
    if re.match(r"^(?:(?:verify|confirm|new|current)\s+)*(?:your\s+)?password\b", text, re.I):
        text = re.sub(
            r"\s+(?:on|in)\s+(?:the\s+)?(?:create account|sign up|sign in|login|reset password)\s+(?:form|page|screen)\s*$",
            "", text, flags=re.I,
        )
    if re.match(r"^(?:sign in|log in|login|create account|sign up)\b", text, re.I):
        text = re.sub(r"\s+(?:inside|in|on)\s+(?:the\s+)?"
                      r"(?:modal|dialog|(?:workday\s+)?(?:registration|create account|sign up|sign in|login)"
                      r"\s+(?:form|page|screen))\s*$",
                      "", text, flags=re.I)
    while True:
        cleaned = re.sub(
            r"\s+(?:input field|text field|input box|radio button|input|field|button|link|textarea|text area|textbox|dropdown|combobox|control|checkbox|radio|option|tab|switch|menuitem|searchbox|spinbutton)$",
            "",
            text,
            flags=re.I,
        )
        if cleaned == text:
            break
        text = cleaned
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


_APPLICANT_WRITTEN_ANSWER = re.compile(
    r"\b(?:without\s+(?:(?:using|the use of)\s+)?ai|do not use\s+ai|no ai(?:\s+assistance)?)\b",
    re.I,
)


def _ground_external_action(driver, action: dict, refs: dict, log, *, focus=None,
                           require_exact_label=False) -> tuple[bool, str]:
    """Bind captured refs to live nodes; descriptions are advisory role hints."""
    action.pop("_target_token", None)
    action.pop("_external_grounded", None)
    action.pop("_final_application_submit", None)
    action.pop("_application_agreement", None)
    action.pop("_select_choice", None)
    action.pop("_choice_checked", None)
    action.pop("_password_input", None)
    action.pop("allow_password", None)
    verb = action.get("action")
    description = str(action.get("target_desc") or "")
    wanted = _external_target_label(description)
    if verb == "click" and wanted in {
        "linkedin",
        "facebook",
        "instagram",
        "twitter",
        "youtube",
        "x",
    }:
        return (
            False,
            "Social footer links are not application login methods; stay on the employer application.",
        )
    if verb == "upload" and wanted in (
        "autofill with resume",
        "autofill my application",
    ):
        action["action"] = verb = "click"
    if verb not in ("click", "paste", "type", "select"):
        return True, ""
    if verb == "click" and wanted == "autofill my application":
        identity_fields = {
            _external_target_label(item.get("name", ""))
            for item in refs.values()
            if item.get("role") == "textbox" and not item.get("invalid_reason")
        }
        if (
            len(identity_fields & {"first name", "last name", "email", "email address"})
            >= 2
        ):
            return (
                False,
                "Direct application contact fields are available. Skip optional account autofill; fill the employer form directly.",
            )
    roles = (
        {
            "button",
            "link",
            "checkbox",
            "radio",
            "switch",
            "tab",
            "menuitem",
            "option",
            "combobox",
            "textbox",
            "searchbox",
            "spinbutton",
        }
        if verb == "click"
        else {"textbox", "searchbox", "combobox", "spinbutton"}
    )
    explicit = str(action.get("ref") or action.get("element_ref") or "").lower()
    # Workday exposes custom selects as buttons, rather than comboboxes.
    # Accept that role only when this captured control owns a menu/listbox.
    dropdown_buttons = {
        ref
        for ref, target in refs.items()
        if target.get("role") == "button"
        and target.get("has_popup") in ("listbox", "menu")
    }
    if verb == "select" and (
        explicit in dropdown_buttons
        or any(
            _external_target_label(refs[ref].get("name", "")) == wanted
            for ref in dropdown_buttons
        )
    ):
        roles = set(roles) | {"button"}
    candidates = [
        (ref, target)
        for ref, target in refs.items()
        if target.get("role") in roles
        and wanted
        and _external_target_label(target.get("name", "")) == wanted
    ]
    if verb == "click" and not explicit and len(candidates) > 1:
        from external_control_identity import named_navigation_candidates

        by_role = named_navigation_candidates(description, dict(candidates))
        if by_role:
            candidates = by_role
        if wanted in {"sign in", "log in", "login"} and len(candidates) > 1:
            # A site's header and password form can both expose a Sign In button.
            # Scope only to a captured button inside a form with a visible password field.
            scoped = []
            for ref, target in candidates:
                if target.get("role") != "button" or target.get("invalid_reason"):
                    continue
                try:
                    node = driver.execute_cdp_cmd(
                        "DOM.resolveNode", {"backendNodeId": target["backend_node_id"]}
                    )["object"]["objectId"]
                    in_password_form = driver.execute_cdp_cmd(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": node,
                            "returnByValue": True,
                            "functionDeclaration": """function() {
                                const form = this.closest('form,[role="form"]');
                                return !!form && !this.closest('[aria-hidden="true"],[inert]') &&
                                    Array.from(form.querySelectorAll('input[type="password"]'))
                                        .some(field => field.checkVisibility() && !field.disabled);
                            }""",
                        },
                    ).get("result", {}).get("value")
                    if in_password_form:
                        scoped.append((ref, target))
                except Exception:
                    scoped.clear()
                    break
            if len(scoped) == 1:
                candidates = scoped
    if focus and verb in ("type", "paste", "select") and len(candidates) == 1:
        candidate_ref, candidate = candidates[0]
        if not candidate.get("invalid_reason") and matches_focused_field(
            focus, candidate.get("group_name") or candidate.get("name"), candidate.get("dom_id"),
        ):
            if explicit != candidate_ref:
                log(f"[external-target] Resolved the exact focused field to live ref {candidate_ref}.")
            explicit = candidate_ref
    if require_exact_label and not explicit:
        if len(candidates) != 1 or candidates[0][1].get("invalid_reason"):
            return False, "The requested label did not identify a unique live control."
        explicit = candidates[0][0]
    if explicit in refs and candidates and all(ref != explicit for ref, _ in candidates):
        matches = ", ".join(ref for ref, _ in candidates)
        return False, (
            f"Captured ref contradicts the named control: {explicit} instead of {matches}; "
            "use the current ref for the intended control."
        )
    if not explicit and len(candidates) != 1 and verb == "click":
        from external_control_identity import named_navigation_candidates

        named = named_navigation_candidates(action.get("target_desc", ""), refs)
        if named:
            candidates = named
    field_roles = roles & {"textbox", "searchbox", "spinbutton", "combobox"}
    if not explicit and not candidates and field_roles and wanted:
        # Match a field label written as a short noun phrase or a clipped
        # question. Navigation buttons and links never use this fallback.
        def field_label(value):
            return re.sub(r"^(?:what is your|what s your|what is the|enter your|please enter your)\s+", "", value)

        def matches_field(target):
            actual = _external_target_label(target.get("name", ""))
            if field_label(actual) == field_label(wanted):
                return True
            words = wanted.split()
            return len(words) >= 7 and (
                actual.startswith(wanted + " ")
                or (len(words[-1]) >= 3 and actual.startswith(wanted)
                    and actual[len(wanted):len(wanted) + 1].isalnum())
            )

        candidates = [
            (ref, target)
            for ref, target in refs.items()
            if target.get("role") in field_roles
            and (not re.search(r"\b(?:textarea|text area)\b", description, re.I)
                 or str(target.get("tag", "")).lower() == "textarea")
            and matches_field(target)
        ]
    if not explicit and not candidates and verb == "click":
        option = re.fullmatch(r"(?:click\s+)?(.+?)\s+option\s+(?:in|for)\s+(.+?)\s+(?:dropdown|combobox)", description, re.I)
        if option:
            expanded = [target for target in refs.values()
                        if target.get("role") == "combobox" and target.get("expanded")]
            context = _external_target_label(option[2]).split()
            if len(expanded) == 1 and len(context) >= 3:
                label = iter(_external_target_label(expanded[0].get("name", "")).split())
                if all(word in label for word in context):
                    candidates = [(ref, target) for ref, target in refs.items()
                                  if target.get("role") == "option"
                                  and _external_target_label(target.get("name", "")) == _external_target_label(option[1])]
    if not explicit and not candidates and verb == "click":
        from external_control_identity import scoped_choice_candidates

        candidates = scoped_choice_candidates(
            action.get("target_desc", ""), refs, roles
        )
    if not explicit and not candidates and wanted in {"textarea", "text area"}:
        candidates = [
            (ref, target) for ref, target in refs.items()
            if target.get("role") in roles
            and str(target.get("tag", "")).lower() == "textarea"
        ]
    if verb == "select" and not candidates and wanted:
        # Workday names the source dropdown "How Did You Hear About Us?
        # Select One Required" while Gemini describes it as "How Did You
        # Hear About Us? dropdown". The old exact-name rule refused every
        # select on these controls, stalling the form until the job failed
        # (Crowe 2026-11-08). Accept the unique popup-owning button whose
        # accessible name starts with the requested label.
        prefixed = [
            (ref, target)
            for ref, target in refs.items()
            if ref in dropdown_buttons
            and _external_target_label(target.get("name", "")).startswith(wanted + " ")
            and not target.get("invalid_reason")
        ]
        if len(prefixed) == 1:
            candidates = prefixed
            roles = set(roles) | {"button"}
            log(
                f"[external-target] select bound to the unique popup control {prefixed[0][0]}."
            )
    if (
        explicit
        and explicit not in refs
        and len(candidates) == 1
        and not candidates[0][1].get("invalid_reason")
    ):
        log(
            f"[external-target] Unknown ref {explicit!r}; using the unique exact captured name/role match {candidates[0][0]}."
        )
        explicit = candidates[0][0]
    if explicit:
        target = refs.get(explicit, {})
        if target.get("invalid_reason"):
            return False, target["invalid_reason"]
        _option_click = False
        if verb == "select" and target.get("role") in {"radio", "checkbox"}:
            option = target.get("option_name") or target.get("name", "")
            if not action.get("text") or _external_target_label(option) != _external_target_label(action["text"]):
                return False, "Requested selection does not match this captured choice; use its exact option text and ref."
            action["action"] = verb = "click"
            action["_select_choice"] = True
            _option_click = True
            roles = set(roles) | {target["role"]}
        if verb == "select" and target.get("role") in (
            "option",
            "menuitem",
            "listbox",
        ):
            # Live run 2026-11-04 (Greenhouse + react-select): Gemini answers
            # "select 3.75 - 4" while naming the OPTION element itself. Picking
            # an option is a click on that option, so refusing it as an
            # incompatible "select" role stalled the form for 8+ minutes.
            action["action"] = "click"
            verb = "click"
            _option_click = True
            roles = set(roles) | {"option", "menuitem", "listbox"}
        if target.get("role") not in roles:
            return (
                False,
                "Captured ref is unknown or incompatible with this action; request a fresh observation.",
            )
        desc = str(action.get("target_desc") or "").lower()
        role_hints = (
            {"radio"}
            if re.search(r"\bradio\b", desc)
            else {"checkbox", "switch"}
            if re.search(r"\b(checkbox|switch)\b", desc)
            else {"textbox", "searchbox", "combobox", "spinbutton"}
            if re.search(
                r"\b(textbox|textarea|text field|input|combobox|dropdown)\b", desc
            )
            else {"button", "link", "tab", "menuitem", "option"}
            if re.search(r"\b(button|link|tab)\b", desc)
            or wanted
            in {
                "sign in",
                "log in",
                "login",
                "submit",
                "submit application",
                "next",
                "continue",
            }
            else roles
        )
        if explicit in dropdown_buttons and re.search(r"\b(dropdown|combobox)\b", desc):
            role_hints = set(role_hints) | {"button"}
        if verb in ("paste", "type"):
            # A question label can contain "link"/"button" ("provide a link
            # to your GitHub..."), but a paste/type target is still an
            # editable field. Keep the text roles eligible so a textbox ref
            # is not refused because of wording in its label (Amplify
            # 2026-11-08: every GitHub-URL paste was refused, stalling the
            # form until the replay ended "stuck").
            role_hints = set(role_hints) | roles
        if not _option_click and target["role"] not in role_hints:
            return (
                False,
                "Captured ref contradicts the requested control role; request a fresh observation.",
            )
        password = (
            target.get("input_type") == "password"
            or "password" in str(target.get("name", "")).lower()
        )
        if verb in ("paste", "type") and ("password" in desc) != password:
            return False, "Password target does not match the requested field."
        ref, target = explicit, refs[explicit]
    elif len(candidates) == 1 and not candidates[0][1].get("invalid_reason"):
        ref, target = candidates[0]
    else:
        current_controls = "; ".join(
            f"{ref} [{target.get('role', '')}]: {target.get('name', '')}"
            for ref, target in refs.items()
            if target.get("role") in roles and not target.get("invalid_reason")
        )[:5000]
        choice_refs = "; ".join(
            f"{ref}: {target.get('name', '')}"
            for ref, target in refs.items()
            if target.get("role") in ("radio", "checkbox")
            and not target.get("invalid_reason")
        )
        return False, (
            "external target not uniquely grounded by accessible name and role; "
            "use an exact ref from this current capture, not the same rejected description. "
            + (
                "Question-scoped choices: " + choice_refs
                if choice_refs and not re.search(r"\b(?:textarea|textbox|text area)\b", str(action.get("target_desc") or ""), re.I)
                else "Current compatible controls: " + current_controls
                if current_controls
                else "Request a fresh screenshot."
            )
        )
    action["ref"] = ref
    if verb in ("paste", "type") and _APPLICANT_WRITTEN_ANSWER.search(
        str(target.get("name", "")),
    ):
        return False, "Employer requires the applicant to write this answer without AI."
    toggle = re.match(r"^(uncheck|deselect|check)\s+", str(action.get("target_desc", "")), re.I)
    if verb == "click" and target.get("role") == "checkbox" and toggle:
        action["_select_choice"] = True
        action["_choice_checked"] = toggle[1].lower() == "check"
    if verb in ("paste", "type") and re.search(
        r"\b(?:otp|verification code|security[-_ ](?:code|input)|one[ -]time (?:code|password)|digit \d+ of \d+)\b",
        str(target.get("name", ""))
        + " "
        + str(target.get("dom_id", ""))
        + " "
        + str(action.get("target_desc", "")),
        re.I,
    ):
        return (
            False,
            "Use verify_email to retrieve and fill the actual recent code through @Gmail. Never type a planner-generated OTP.",
        )
    action["_external_live_geometry"] = True
    action.pop("element_ref", None)
    ok, message = _resolve_cdp_action_ref(driver, action, refs, log=log)
    if not ok:
        return False, message
    try:
        object_id = driver.execute_cdp_cmd(
            "DOM.resolveNode",
            {
                "backendNodeId": int(target["backend_node_id"]),
            },
        )["object"]["objectId"]
        token = str(time.time_ns())
        hit = (
            driver.execute_cdp_cmd(
                "Runtime.callFunctionOn",
                {
                    "objectId": object_id,
                    "functionDeclaration": "function(x,y,token){const root=this.getRootNode();const hit=(root.elementFromPoint?root:document).elementFromPoint(x,y);if(!this.isConnected || this.disabled || this.getAttribute('aria-disabled')==='true' || !(hit===this || this.contains(hit)))return false;window.__jobTailorGroundedTargets={[token]:this};return true;}",
                    "arguments": [
                        {"value": action["x"]},
                        {"value": action["y"]},
                        {"value": token},
                    ],
                    "returnByValue": True,
                },
            )
            .get("result", {})
            .get("value")
        )
        if not hit:
            return (
                False,
                "resolved target is disabled, covered, or not under its live coordinates",
            )
        action["_target_token"] = token
    except Exception:
        return False, "could not verify the live accessible target before input"
    if verb in ("paste", "type") and target.get("input_type") == "password":
        action["_password_input"] = True
        action["allow_password"] = True
    action["_external_grounded"] = True
    log(f"[external-target] {verb} bound to captured {ref} ({target.get('role')})")
    return True, message


def _external_transition_state(driver) -> dict:
    try:
        return (
            driver.execute_script(r"""
            const visible = el => {
              const r=el.getBoundingClientRect(),s=getComputedStyle(el);
              return r.width>3 && r.height>3 && s.display!=='none' && s.visibility!=='hidden' && s.opacity!=='0';
            };
            const clean = value => (value||'').replace(/\s+/g,' ').trim();
            const controls = Array.from(document.querySelectorAll(
              'input,textarea,select,button,a,[role="button"],[role="combobox"],[role="checkbox"]'))
              .filter(visible).map(el => [el.tagName,el.type||'',el.id||'',el.getAttribute('role')||'',
                el.getAttribute('aria-label')||'',el.labels ? Array.from(el.labels).map(l=>l.innerText).join(' ') : '',
                el.getAttribute('name')||'',el.getAttribute('data-automation-id')||'']);
            const headings=Array.from(document.querySelectorAll('h1,h2,legend,[aria-current="step"]'))
              .filter(visible).map(el=>clean(el.innerText));
            const text=(document.body?.innerText||'').toLowerCase();
            const errorMatch=text.match(/wrong email|incorrect (?:email or )?password|invalid (?:password|credentials)|please enter your password|account already exists|failed to initiate password reset|unable to create account|couldn't find your account|could not find your account|no account found|not associated with an account|unable to reset your password|email address was not found/);
            const invalid = Array.from(document.querySelectorAll('input[aria-invalid="true"],textarea[aria-invalid="true"],select[aria-invalid="true"],[role="combobox"][aria-invalid="true"]')).some(visible);
            const busy=document.readyState==='loading'||Array.from(document.querySelectorAll('main[aria-busy="true"],form[aria-busy="true"],[role="form"][aria-busy="true"]')).some(visible);
            return {url:location.href,view:JSON.stringify([document.title,headings,controls]),busy,
              error:!!errorMatch||invalid,
              errorText:errorMatch?text.slice(Math.max(0,errorMatch.index-40),errorMatch.index+160):'',
              confirmation:/check your email|reset link.*sent|password reset.*sent|application.*submitted|thank you for applying/.test(text)};
        """)
            or {}
        )
    except Exception:
        return {}


def _requires_external_transition(action: dict) -> bool:
    name = _external_target_label(action.get("target_desc", ""))
    return action.get("action") == "click" and (
        name
        in {
            "sign in",
            "log in",
            "login",
            "create account",
            "create an ibmid",
            "sign up",
            "register",
            "next",
            "continue",
            "submit",
            "submit application",
            "apply",
            "apply now",
            "apply manually",
            "autofill with resume",
            "autofill my application",
            "review",
            "reset password",
        }
        or "forgot" in name
        and "password" in name
    )


def _safe_external_action_text(action: dict) -> str:
    if (
        "password" in str(action.get("target_desc", "")).lower()
        or (action.get("_preflight_info") or {}).get("input_type") == "password"
    ):
        return "***"
    return str(action.get("text") or "")


def _verify_external_transition(
    driver, before: dict, timeout: float = 3.0
) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout
    while True:
        after = _external_transition_state(driver)
        if before and after and not after.get("busy"):
            changed = after.get("url") != before.get("url") or after.get(
                "view"
            ) != before.get("view")
            if (changed and not after.get("error")) or (
                after.get("confirmation")
                and not before.get("confirmation")
                and not after.get("error")
            ):
                return True, "expected application/auth view transition observed"
            if after.get("error") and (
                not before.get("error") or time.monotonic() >= deadline
            ):
                detail = str(after.get("errorText") or "").strip()
                message = (
                    "application/auth transition rejected by a visible validation error"
                )
                if detail:
                    # The exact employer wording decides the recovery branch
                    # (wrong password vs. account not found vs. captcha), so it
                    # must reach the log instead of a generic rejection.
                    message += f": {detail[:160]}"
                return False, message
        if time.monotonic() >= deadline:
            return (
                False,
                "click registered but expected application/auth view did not change",
            )
        time.sleep(0.1)


_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")


def _extract_json_payload(reply: str):
    """Extract the first JSON object/array from a Gemini reply."""
    if not reply:
        return None, "empty reply"
    s = reply.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```\s*$", "", s)
    # strict=False: accept raw control characters (literal newlines) inside
    # string values — Gemini emits them in multi-line essay answers.
    decoder = json.JSONDecoder(strict=False)
    for idx, ch in enumerate(s):
        if ch not in "{[":
            continue
        raw = s[idx:]
        raw = re.sub(r",\s*([\]}])", r"\1", raw)
        try:
            obj, _end = decoder.raw_decode(raw)
            return obj, ""
        except Exception:
            pass
        # Gemini sometimes embeds Windows paths ("C:\Users\...") with raw
        # backslashes — invalid JSON escapes that made raw_decode fail and
        # the whole turn report STUCK "no JSON in reply" (live run
        # 2026-06-11, Ashby upload). Escape every backslash that does not
        # start a valid JSON escape sequence and retry.
        try:
            fixed = re.sub(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})', r"\\\\", raw)
            if fixed != raw:
                obj, _end = decoder.raw_decode(fixed)
                return obj, ""
        except Exception:
            pass
    return None, f"no JSON in reply: {s[:120]!r}"


def _normalize_action(obj) -> dict:
    if not isinstance(obj, dict):
        return {
            "action": "stuck",
            "reasoning": f"action is not an object: {type(obj).__name__}",
        }
    out = dict(obj)
    act = (out.get("action") or out.get("verb") or "").strip().lower()
    if not act:
        return {"action": "stuck", "reasoning": "missing 'action' key"}
    if "verb" in out and "action" not in obj:
        out["action"] = out.pop("verb")
    out["action"] = act
    # Gemini's per-action method hint: "cdp" (AX-ref style) or "os"
    # (screenshot-coordinate style). Canonicalise; drop anything else so a
    # hallucinated value can never change executor tier order.
    _method_hint = str(out.get("method") or "").strip().lower()
    if _method_hint in ("cdp", "os"):
        out["method"] = _method_hint
    else:
        out.pop("method", None)
    # Canonicalise common Gemini aliases once. Executors intentionally consume
    # one schema; leaving `target`/`value` in the action made valid visual
    # replies execute as an empty TYPE or lose their intended target.
    if not out.get("target_desc"):
        out["target_desc"] = out.get("target") or out.get("label") or ""
    if act in ("type", "paste", "select") and "text" not in out:
        out["text"] = out.get("value") or out.get("option") or ""
    if act in ("type", "paste"):
        target_desc = str(
            out.get("target_desc") or out.get("target") or out.get("label") or ""
        )
        value_key = "text"
        value = str(out.get("text") or "")
        is_salary = bool(
            re.search(
                r"salary|compensation|expected pay|pay expectation|desired pay|"
                r"hourly rate|wage|stipend",
                target_desc,
                re.IGNORECASE,
            )
        )
        is_zero = bool(
            re.fullmatch(
                r"\s*(?:[$€£₹]\s*)?0+(?:\.0+)?\s*",
                value,
                re.IGNORECASE,
            )
        )
        if is_salary and is_zero:
            if re.search(r"monthly|per\s+month", target_desc, re.IGNORECASE):
                out[value_key] = "4500"
            elif re.search(
                r"in\s+thousands|salary\s*\(\s*k\s*\)", target_desc, re.IGNORECASE
            ):
                out[value_key] = "65"
            elif re.search(
                r"hourly|per\s+hour|wage|stipend", target_desc, re.IGNORECASE
            ):
                out[value_key] = "28"
            else:
                out[value_key] = "65000"
            if "value" in out:
                out["value"] = out[value_key]
    if act == "scroll":
        raw_target = (
            out.get("scroll_target")
            or out.get("target")
            or out.get("target_desc")
            or ""
        )
        low = str(raw_target or "").lower()
        if any(w in low for w in ("outside modal", "outside the modal")):
            out["scroll_target"] = "page"
        elif any(w in low for w in ("modal", "modalr", "modlar", "popup", "dialog")):
            out["scroll_target"] = "modal"
        elif any(w in low for w in ("page", "web", "window", "browser")):
            out["scroll_target"] = "page"
    return out


def _action_screen(action: dict, total_screens: int = 1) -> int:
    """Return a bounded 1-based full-page screenshot number for an action."""
    try:
        screen = int(action.get("screen") or 1)
    except Exception:
        screen = 1
    if total_screens <= 1:
        return 1
    return max(1, min(total_screens, screen))


def _order_actions_by_screen(
    actions: list[dict], total_screens: int, log=print
) -> list[dict]:
    """Keep Gemini's intra-screen order, but enforce screen 1 -> screen N.

    Full-page mode sends several screenshots at once. Gemini sometimes lists a
    later screenshot first, which made the hand scroll down before completing
    the top-of-page work. This canonicalizes the batch to the user's desired
    human order: finish screen 1, then screen 2, and so on.
    """
    if total_screens <= 1:
        return actions
    indexed = list(enumerate(actions))
    ordered = [
        a
        for _, a in sorted(
            indexed, key=lambda pair: (_action_screen(pair[1], total_screens), pair[0])
        )
    ]
    if ordered != actions:
        try:
            before = [_action_screen(a, total_screens) for a in actions]
            after = [_action_screen(a, total_screens) for a in ordered]
            log(f"[visual] reordered full-page actions by screen: {before} -> {after}")
        except Exception:
            pass
    return ordered


# Reasoning markers emitted by `_parse_gemini_actions` when the reply could not
# be parsed into real actions — i.e. a Gemini chat-UI/formatting failure rather
# than a deliberate action or STUCK. Used to reload+retry instead of treating
# the synthetic STUCK as a page captcha (user 2026-06-18).
_PARSE_FAILURE_MARKERS = (
    "no json in reply",
    "empty actions array",
    "reply json is",
    "missing 'action' key",
)


def _is_parse_failure_actions(actions: list[dict]) -> bool:
    """True iff `actions` is the single synthetic STUCK that
    `_parse_gemini_actions` returns when a reply has no usable JSON."""
    if not actions or len(actions) != 1:
        return False
    a = actions[0]
    if (a.get("action") or "").lower() != "stuck":
        return False
    reason = (a.get("reasoning") or "").lower()
    return any(m in reason for m in _PARSE_FAILURE_MARKERS)


def _parse_gemini_actions(reply: str, max_actions: int = 0) -> list[dict]:
    """Parse a Gemini reply into 1..N action dicts.

    Accepts the new {"actions":[...]} shape, a raw JSON array, or the legacy
    single-action object used by older prompts/tests. `max_actions`
    overrides the per-screenshot cap (full-page capture allows
    cap × segments).
    """
    from json_syntax import quote_object_keys

    payload, err = _extract_json_payload(quote_object_keys(reply))
    if payload is None:
        return [{"action": "stuck", "reasoning": err}]
    if isinstance(payload, list):
        raw_actions = payload
    elif isinstance(payload, dict) and isinstance(payload.get("actions"), list):
        raw_actions = payload.get("actions") or []
    elif isinstance(payload, dict):
        raw_actions = [payload]
    else:
        return [
            {"action": "stuck", "reasoning": f"reply JSON is {type(payload).__name__}"}
        ]
    cap = max_actions or _MAX_SCREENSHOT_ACTIONS
    actions = [_normalize_action(a) for a in raw_actions[:cap]]
    if not actions:
        return [{"action": "stuck", "reasoning": "empty actions array"}]
    return actions


def _parse_gemini_action(reply: str) -> dict:
    """Parse one action JSON from Gemini's text reply. Tolerant to wrapping
    markdown fences, leading prose, and the occasional trailing comma."""
    return _parse_gemini_actions(reply)[0]


def _mcp_normalized_to_screen(
    rect: tuple[int, int, int, int], x: object, y: object
) -> tuple[int, int]:
    """Map Gemini's 0..1000 full-window coordinates to physical screen pixels."""
    left, top, width, height = rect
    nx = max(0.0, min(1000.0, float(x)))
    ny = max(0.0, min(1000.0, float(y)))
    return (
        int(round(left + (nx / 1000.0) * max(1, width - 1))),
        int(round(top + (ny / 1000.0) * max(1, height - 1))),
    )


# Last visual-shot geometry in run_mcp_visual_fallback: {"fullscreen": bool,
# "mon": (left, top, width, height)}. Executors branch on it so fullscreen
# shots map to the display, window shots to the window rect as before.
_VISUAL_SHOT_MODE: dict = {"fullscreen": False, "mon": None}


def _mcp_fullscreen_to_screen(
    mon: tuple[int, int, int, int], x: object, y: object
) -> tuple[int, int]:
    """Map 0..1000 FULL-DISPLAY coordinates to physical screen pixels
    (user 2026-09-10: screenshots like a user PrintScreen — whole laptop
    display incl. taskbar and all overlays)."""
    left, top, width, height = mon
    nx = max(0.0, min(1000.0, float(x)))
    ny = max(0.0, min(1000.0, float(y)))
    return (
        int(round(left + (nx / 1000.0) * max(1, width - 1))),
        int(round(top + (ny / 1000.0) * max(1, height - 1))),
    )


def _shot_coords_to_screen(rect, x, y):
    """Route 0..1000 coords to the display or window mapping depending on
    how the last visual shot was captured (user 2026-09-10 fullscreen)."""
    try:
        if _VISUAL_SHOT_MODE.get("fullscreen") and _VISUAL_SHOT_MODE.get("mon"):
            return _mcp_fullscreen_to_screen(_VISUAL_SHOT_MODE["mon"], x, y)
    except Exception:
        pass
    return _mcp_normalized_to_screen(rect, x, y)


def get_mcp_monitor(mcp_driver, log=print):
    """Display (left, top, width, height) containing the MCP window center
    (user 2026-09-10). Win32 EnumDisplayMonitors; falls back to the primary
    display. Never raises; returns None only off-Windows."""
    try:
        import ctypes
        from ctypes import wintypes

        rect = mcp_driver.window_rect() if mcp_driver is not None else None
        cx = cy = None
        if rect:
            cx = rect[0] + rect[2] / 2.0
            cy = rect[1] + rect[3] / 2.0
        mons: list = []

        def _cb(hmon, hdc, lprc, data):
            try:
                r = lprc.contents
                mons.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
            except Exception:
                pass
            return 1

        _MONITORENUMPROC = ctypes.WINFUNCTYPE(
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.RECT),
            ctypes.c_void_p,
        )
        ctypes.windll.user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), 0)
        if not mons:
            raise RuntimeError("no monitors enumerated")
        if cx is not None:
            for mon in mons:
                if mon[0] <= cx < mon[0] + mon[2] and mon[1] <= cy < mon[1] + mon[3]:
                    return mon
        return mons[0]
    except Exception as exc:
        log(f"[mcp-visual] monitor detect failed ({exc}); trying primary")
        try:
            import ctypes as _ct

            _w = _ct.windll.user32.GetSystemMetrics(0)
            _h = _ct.windll.user32.GetSystemMetrics(1)
            if _w and _h:
                return (0, 0, int(_w), int(_h))
        except Exception:
            pass
    return None


def _mcp_visual_snapshot_signature(snapshot_text: str) -> str:
    """Fingerprint meaningful visual-fallback state, ignoring focus/ref churn."""
    text = str(snapshot_text or "")
    text = re.sub(r"\[ref=(?:f\d+)?e\d+\]", "[ref]", text, flags=re.I)
    text = re.sub(r"\[(?:active|focused)\]", "", text, flags=re.I)
    text = re.sub(r"\[cursor=[^\]]+\]", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return (
        hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest() if text else ""
    )


def ensure_mcp_app_tab(mcp_driver, cur_url: str = "", log=print) -> bool:
    """Activate the tab owning cur_url (the CURRENT view) before any
    screenshot or OS input. Stale-tab captures (job posting while live
    page is sign-in) come from grabbing whichever tab happens to be
    active. Settles after switching. Never raises."""
    try:
        if mcp_driver is None:
            return True
        if getattr(mcp_driver, "_active_application_tab_index", None) is not None:
            return True
        if not cur_url:
            return True
        if not hasattr(mcp_driver, "switch_to_tab_by_url"):
            return True
        mcp_driver.switch_to_tab_by_url(cur_url)
        time.sleep(0.5)
        return True
    except Exception as exc:
        log(f"[mcp-visual] app-tab switch failed (non-fatal): {exc}")
        return False


def _apply_mcp_visual_zoom(mcp_driver, log=print) -> float:
    """Hold the existing visual zoom constant in the tiled MCP application tab."""
    if not _ZOOM_ENABLED or mcp_driver is None or not hasattr(mcp_driver, "run_code"):
        return 1.0
    target = max(0.4, min(1.0, round(_ZOOM_CONSTANT, 2)))
    code = f"""async (page) => await page.evaluate(() => {{
      const target = {target!r};
      const body = document.body;
      if (!body) return 1;
      const current = parseFloat(body.style.zoom || '1') || 1;
      if (Math.abs(current - target) >= 0.02 || !body.style.zoom) {{
        body.style.zoom = String(target);
      }}
      window.__vad_zoom = target;
      return parseFloat(body.style.zoom || String(target)) || target;
    }})"""
    try:
        response = str(mcp_driver.run_code(code) or "")
        match = re.search(r"(?:###\s*Result\s*)?\b(0?\.\d+|1(?:\.0+)?)\b", response)
        applied = float(match.group(1)) if match else target
        log(
            f"[mcp-visual] split-screen page zoom held at {applied:.2f} "
            "before screenshot"
        )
        return applied
    except Exception as exc:
        log(
            f"[mcp-visual] zoom setup failed; capturing tiled viewport unchanged: {exc}"
        )
        return 1.0


def _mcp_viewport_to_screen(mcp_driver, vx: float, vy: float):
    """Viewport CSS px -> physical screen px via window geometry + DPR.
    Returns (sx, sy) or None."""
    try:
        rect = mcp_driver.window_rect()
        if not rect:
            return None
        left, top, width, height = rect
        resp = mcp_driver.run_code(
            "async (page) => ({dpr: await page.evaluate(() => window.devicePixelRatio || 1), "
            "sl: await page.evaluate(() => window.screenLeft || window.screenX || 0), "
            "st: await page.evaluate(() => window.screenTop || window.screenY || 0), "
            "oh: await page.evaluate(() => window.outerHeight || 0), "
            "ih: await page.evaluate(() => window.innerHeight || 0)})"
        )
        payload, _ = _extract_json_payload(str(resp or ""))
        m = payload if isinstance(payload, dict) else {}
        dpr = float(m.get("dpr") or 1.0)
        sl = float(m.get("sl") or 0)
        st = float(m.get("st") or 0)
        chrome_h = max(0.0, float(m.get("oh") or 0) - float(m.get("ih") or 0))
        # OS chrome borders (~8px Win) included in screenLeft; viewport
        # origin sits below the top chrome bar.
        sx = int(round(sl + 8 + float(vx) * dpr))
        sy = int(round(st + chrome_h + float(vy) * dpr))
        if not (left - 50 <= sx <= left + width + 50):
            return None
        if not (top - 50 <= sy <= top + height + 50):
            return None
        return sx, sy
    except Exception:
        return None


def os_fallback_for_failed(mcp_driver, failed: list, log=print, max_actions: int = 3):
    """OS-level fallback for MCP-rejected CLICK/TYPE actions (user
    2026-09-09). Resolves each ref to viewport center via boundingBox,
    maps to screen, focuses the MCP window and clicks (+pastes value).
    Dropdown/combobox/listbox/select refs are SKIPPED (user rule: those
    stay MCP-only — OS clicks can't drive virtualized option lists).
    Returns (done_msgs, still_failed). Never raises."""
    if browser_scoped_only(mcp_driver):
        return [], ["Desktop fallback disabled in headless mode"]
    done, still = [], []
    if os.name != "nt":
        return done, [f"{v} {r}: OS fallback Windows-only" for v, r, _ in failed]
    try:
        from PIL import ImageGrab  # noqa: F401  (sanity: GUI session)
    except Exception as exc:
        return done, [f"OS fallback unavailable: {exc}"]
    for verb, ref, value in (failed or [])[: max(1, int(max_actions))]:
        try:
            if str(verb).upper() not in ("CLICK", "TYPE"):
                still.append(f"{verb} {ref}: OS fallback only handles CLICK/TYPE")
                continue
            line = ""
            try:
                line = mcp_driver.snapshot_line_for_ref(ref) or ""
            except Exception:
                line = ""
            if re.search(r"combobox|listbox|\bselect\b|role=.option", line, re.I):
                still.append(f"{verb} {ref}: dropdown stays MCP-only (user rule)")
                continue
            m = re.search(
                r"-\s*(button|link|textbox|searchbox|checkbox|radio|"
                r"heading|paragraph|generic|img|option)\s+[\"']([^\"']+)[\"']",
                line,
                re.I,
            )
            role = (m.group(1) if m else "button").lower()
            name = m.group(2) if m else ""
            code = (
                "async (page) => { const out = []; "
                "for (const frame of page.frames()) { try {"
                " const loc = frame.getByRole("
                + json.dumps(role)
                + ", {name: "
                + json.dumps(name)
                + "});"
                " const c = await loc.count().catch(() => 0);"
                " for (let i = 0; i < Math.min(c, 5); i++) {"
                " const b = await loc.nth(i).boundingBox().catch(() => null);"
                " if (b) out.push({x: b.x + b.width/2, y: b.y + b.height/2}); }"
                " } catch (e) {} } return out; }"
            )
            resp = mcp_driver.run_code(code)
            payload, _ = _extract_json_payload(str(resp or ""))
            pts = payload if isinstance(payload, list) else []
            if not pts:
                still.append(f"{verb} {ref}: no bounding box resolved")
                continue
            pt = pts[0]
            sp = _mcp_viewport_to_screen(mcp_driver, pt.get("x"), pt.get("y"))
            if not sp:
                still.append(f"{verb} {ref}: screen mapping failed")
                continue
            tabs_before = []
            if str(verb).upper() == "CLICK" and hasattr(mcp_driver, "list_tab_entries"):
                try:
                    tabs_before = mcp_driver.list_tab_entries()
                except Exception:
                    tabs_before = []
            mcp_driver.focus_window()
            time.sleep(0.2)
            eas._sendinput_click(sp[0], sp[1])
            if str(verb).upper() == "TYPE" and value:
                time.sleep(0.15)
                _send_os_hotkey("ctrl", "a")
                eas._sendinput_paste(str(value))
                time.sleep(0.2)
            new_tab = None
            if tabs_before and hasattr(mcp_driver, "activate_new_tab_if_opened"):
                try:
                    new_tab = mcp_driver.activate_new_tab_if_opened(
                        tabs_before, settle_seconds=0.2
                    )
                except Exception as exc:
                    log(f"[mcp-os] new-tab check failed after {verb} {ref}: {exc}")
            tab_note = ""
            if new_tab:
                tab_note = (
                    f"; switched to new MCP tab {new_tab.get('index')}: "
                    f"{str(new_tab.get('url') or '')[:100]}"
                )
            done.append(f"{verb} {ref} -> OS fallback at screen {sp}{tab_note}")
            log(f"[mcp-os] {verb} {ref} recovered via OS input at {sp}")
            if new_tab:
                log(
                    f"[mcp-os] selected spawned MCP tab {new_tab.get('index')}; "
                    "the next Gemini turn will screenshot that tab"
                )
                break
        except Exception as exc:
            still.append(f"{verb} {ref}: OS fallback raised {exc}")
    return done, still


def run_mcp_native_prompt_visual(
    mcp_driver, gemini_ask, log=print, max_turns: int = 2, cur_url: str = ""
) -> str:
    """Handle browser-native prompts that Playwright cannot expose in its tree.

    The MCP Chrome window remains alive and owns the page. We capture the full
    user-visible window (browser chrome included), ask Gemini for ordered OS-level
    actions, execute one page-changing action, then return control to the MCP loop
    for a fresh accessibility snapshot and deterministic verification.
    """
    if browser_scoped_only(mcp_driver):
        return "stuck"
    if os.name != "nt":
        log("[mcp-visual] native prompt capture is currently Windows-only")
        return "stuck"
    try:
        from PIL import ImageGrab
    except Exception as exc:
        log(f"[mcp-visual] Pillow ImageGrab unavailable: {exc}")
        return "stuck"

    for visual_turn in range(1, max(1, int(max_turns)) + 1):
        try:
            # User 2026-09-09: capture the CURRENT tab, never a stale one.
            ensure_mcp_app_tab(mcp_driver, cur_url, log=log)
            _apply_mcp_visual_zoom(mcp_driver, log=log)
            mcp_driver.focus_window()
            time.sleep(0.25)
            rect = mcp_driver.window_rect()
            if not rect:
                log("[mcp-visual] MCP Chrome rectangle unavailable")
                return "stuck"
            left, top, width, height = rect
            image = ImageGrab.grab(
                bbox=(left, top, left + width, top + height), all_screens=True
            )
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception as exc:
            log(f"[mcp-visual] full MCP-window screenshot failed: {exc}")
            return "stuck"

        prompt = f"""You are controlling the LIVE MCP Chrome window shown in the screenshot (visual turn {visual_turn}).
The screenshot includes browser chrome and browser-native UI that Playwright's accessibility tree cannot see.
A native Google/FedCM prompt may be visible. If it offers the signed-in applicant account, prefer and click "Continue as Shivam".
Return ONLY JSON in this exact form: {{"actions":[...]}}.
Allowed ordered actions:
  {{"action":"click","x":0..1000,"y":0..1000,"target_desc":"..."}}
  {{"action":"key","key":"Enter|Escape"}}
  {{"action":"done"}}
  {{"action":"stuck","reasoning":"..."}}
Coordinates are normalized across the ENTIRE attached tiled MCP Chrome window: top-left=0,0 and bottom-right=1000,1000. The web content is zoomed out to fit the split-screen viewport.
Read the window top-to-bottom. Return actions in exact execution order. Do not invent hidden form fields or jump to controls behind an authentication prompt.
Click only a clearly visible BROWSER-NATIVE floating prompt control (not an ordinary button inside the web page). If no such prompt is visible, return STUCK without clicking anything. One page-changing click is enough; the deterministic MCP loop will take a fresh snapshot afterward."""
        try:
            try:
                reply = (
                    gemini_ask(prompt, screenshot_b64=png_b64, model_mode="standard")
                    or ""
                )
            except TypeError:
                reply = gemini_ask(prompt, screenshot_b64=png_b64) or ""
            actions = _parse_gemini_actions(reply, max_actions=4)
        except Exception as exc:
            log(f"[mcp-visual] Gemini native-prompt pass failed: {exc}")
            continue

        if _is_parse_failure_actions(actions):
            log("[mcp-visual] Gemini returned no usable native-prompt action")
            continue
        for action in actions:
            verb = str(action.get("action") or "").lower()
            if verb in ("done", "stop"):
                return "resume"
            if verb == "stuck":
                log(
                    "[mcp-visual] Gemini could not identify a safe native prompt action: "
                    + str(action.get("reasoning") or "unknown")
                )
                return "stuck"
            if verb == "click":
                try:
                    tabs_before = (
                        mcp_driver.list_tab_entries()
                        if hasattr(mcp_driver, "list_tab_entries")
                        else []
                    )
                    sx, sy = _mcp_normalized_to_screen(
                        rect, action.get("x"), action.get("y")
                    )
                except (TypeError, ValueError):
                    log(
                        "[mcp-visual] rejected click with invalid normalized coordinates"
                    )
                    continue
                mcp_driver.focus_window()
                eas._sendinput_click(sx, sy)
                log(
                    f"[mcp-visual] OS click at ({sx},{sy}) on "
                    f"{action.get('target_desc') or 'native browser control'}"
                )
                time.sleep(1.0)
                if tabs_before and hasattr(mcp_driver, "activate_new_tab_if_opened"):
                    new_tab = mcp_driver.activate_new_tab_if_opened(
                        tabs_before, settle_seconds=0.2
                    )
                    if new_tab:
                        log(
                            f"[mcp-visual] selected spawned MCP tab "
                            f"{new_tab.get('index')}; next turn will capture it"
                        )
                return "resume"
            if verb in ("key", "press"):
                mcp_driver.focus_window()
                _send_os_key(str(action.get("key") or "Enter"))
                log(f"[mcp-visual] OS key {action.get('key') or 'Enter'}")
                time.sleep(0.6)
                return "resume"
    return "stuck"


def _captcha_patch_change(before, after, screen_x: int, screen_y: int, rect) -> float:
    """Return the changed-pixel ratio near one CAPTCHA target."""
    try:
        from PIL import ImageChops

        left, top, width, height = rect
        cx = int(screen_x) - int(left)
        cy = int(screen_y) - int(top)
        radius = 56
        box = (
            max(0, cx - radius),
            max(0, cy - radius),
            min(int(width), cx + radius),
            min(int(height), cy + radius),
        )
        if box[2] <= box[0] or box[3] <= box[1]:
            return 0.0
        diff = ImageChops.difference(before.crop(box), after.crop(box)).convert("L")
        histogram = diff.histogram()
        changed = sum(histogram[3:])
        pixels = max(1, diff.width * diff.height)
        return changed / pixels
    except Exception:
        return 0.0


@requires_desktop
def _mcp_force_foreground(mcp_driver, log=print) -> bool:
    """Restore and verify that the MCP Chrome HWND owns OS input."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = int(mcp_driver._resolve_browser_hwnd() or 0)
        if not hwnd or not user32.IsWindow(hwnd):
            log("[mcp-captcha] OS focus failed: MCP Chrome HWND unavailable")
            return False
        user32.ShowWindow(hwnd, 9)
        user32.BringWindowToTop(hwnd)
        try:
            user32.SwitchToThisWindow(hwnd, True)
        except Exception:
            pass
        if int(user32.GetForegroundWindow() or 0) != hwnd:
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            time.sleep(0.05)
            user32.SetForegroundWindow(hwnd)
        time.sleep(0.12)
        focused = int(user32.GetForegroundWindow() or 0) == hwnd
        log(
            "[mcp-captcha] OS target foreground verified"
            if focused
            else "[mcp-captcha] OS target foreground NOT acquired"
        )
        return focused
    except Exception as exc:
        log(f"[mcp-captcha] OS focus verification failed: {exc}")
        return False


@requires_desktop
def _mcp_captcha_click(mcp_driver, rect, action: dict, image_grab, log=print) -> bool:
    """Click a visual challenge target through Playwright, then OS fallback.

    The page-mouse route is stable across Windows DPI settings and still reaches
    cross-origin challenge iframes by viewport coordinate. A local before/after
    patch proves that object-selection clicks actually changed the challenge.
    """
    sx, sy = _mcp_normalized_to_screen(rect, action.get("x"), action.get("y"))
    point = _mcp_visual_page_point(mcp_driver, rect, action.get("x"), action.get("y"))
    desc = str(action.get("target_desc") or "target").strip()
    is_commit = bool(re.search(r"confirm|verify|submit|continue|done", desc, re.I))
    left, top, width, height = rect

    def grab():
        return image_grab.grab(
            bbox=(left, top, left + width, top + height), all_screens=True
        )

    if point:
        px, py = point
        try:
            mcp_driver.focus_window()
            mcp_driver.run_code(
                "async (page) => {"
                f"await page.mouse.move({px}, {py}); "
                "await page.waitForTimeout(180); return 'hovered';}"
            )
            time.sleep(0.15)
            before = grab()
            response = mcp_driver.run_code(
                "async (page) => {"
                f"await page.mouse.move({px}, {py}); await page.mouse.down(); "
                "await page.waitForTimeout(110); await page.mouse.up(); "
                "return 'clicked';}"
            )
            tool_error = False
            try:
                tool_error = bool(mcp_driver._tool_error(response))
            except Exception:
                tool_error = "### error" in str(response or "").lower()
            time.sleep(0.55)
            after = grab()
            change = _captcha_patch_change(before, after, sx, sy, rect)
            if not tool_error and (is_commit or change >= 0.0005):
                log(
                    f"[mcp-captcha] Playwright click registered for {desc!r} "
                    f"(local-change={change:.4f})"
                )
                return True
            log(
                f"[mcp-captcha] Playwright click had no visible effect for {desc!r} "
                f"(local-change={change:.4f}); trying OS input"
            )
        except Exception as exc:
            log(f"[mcp-captcha] Playwright coordinate click failed for {desc!r}: {exc}")

    try:
        if not _mcp_force_foreground(mcp_driver, log=log):
            return False
        import ctypes

        ctypes.windll.user32.SetCursorPos(int(sx), int(sy))
        time.sleep(0.18)
        before = grab()
        log(f"[mcp-captcha] OS mouse click -> ({sx}, {sy}) for {desc!r}")
        eas._sendinput_click(sx, sy)
        time.sleep(0.65)
        after = grab()
        change = _captcha_patch_change(before, after, sx, sy, rect)
        if is_commit or change >= 0.0005:
            log(
                f"[mcp-captcha] OS click registered for {desc!r} "
                f"(local-change={change:.4f})"
            )
            return True
        log(
            f"[mcp-captcha] OS click produced no visible effect for {desc!r} "
            f"(local-change={change:.4f})"
        )
    except Exception as exc:
        log(f"[mcp-captcha] OS click failed for {desc!r}: {exc}")
    return False


def run_mcp_captcha_visual(
    mcp_driver, gemini_ask, log=print, max_turns: int = 3
) -> tuple[bool, str]:
    """Dedicated screenshot solver for visual puzzles not covered by local CV."""
    if browser_scoped_only(mcp_driver):
        return False, ""
    if os.name != "nt" or not callable(gemini_ask):
        return False, ""
    try:
        from PIL import ImageGrab
    except Exception:
        return False, ""
    for turn in range(1, max(1, int(max_turns)) + 1):
        try:
            mcp_driver.focus_window()
            time.sleep(0.2)
            rect = mcp_driver.window_rect()
            if not rect:
                return False, ""
            left, top, width, height = rect
            image = ImageGrab.grab(
                bbox=(left, top, left + width, top + height), all_screens=True
            )
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception as exc:
            log(f"[mcp-captcha] visual capture failed: {exc}")
            return False, ""
        prompt = f"""Solve the visible CAPTCHA/security puzzle in this LIVE Playwright browser window (attempt {turn}).
This is CAPTCHA MODE, not ordinary job-form mode. Inspect the full screenshot and follow the puzzle instruction exactly. For a same-shape task, click the centers of exactly the two objects with the same shape, in the order they appear. Return all required clicks in one ordered array. Do not click Sign in, Continue, form fields, browser chrome, or background controls while the challenge is visible.
Return ONLY {{"actions":[...]}} JSON using normalized full-window coordinates 0..1000:
  {{"action":"click","x":0..1000,"y":0..1000,"target_desc":"matching object or verify control"}}
  {{"action":"key","key":"Enter"}}
  {{"action":"stuck","reasoning":"challenge is unreadable or ambiguous"}}
If the puzzle has a Verify/Submit button, put that click last. Never answer DONE merely because you selected objects."""
        try:
            try:
                reply = (
                    gemini_ask(prompt, screenshot_b64=png_b64, model_mode="standard")
                    or ""
                )
            except TypeError:
                reply = gemini_ask(prompt, screenshot_b64=png_b64) or ""
            actions = _parse_gemini_actions(reply, max_actions=6)
        except Exception as exc:
            log(f"[mcp-captcha] Gemini visual solve failed: {exc}")
            continue
        if _is_parse_failure_actions(actions):
            continue
        acted = False
        for action in actions:
            verb = str(action.get("action") or "").lower()
            if verb == "stuck":
                log(
                    "[mcp-captcha] visual puzzle ambiguous: "
                    + str(action.get("reasoning") or "unknown")
                )
                return False, ""
            if verb == "click":
                try:
                    if not _mcp_captcha_click(
                        mcp_driver, rect, action, ImageGrab, log=log
                    ):
                        log(
                            "[mcp-captcha] stopping this attempt because the "
                            "planned click was not observed"
                        )
                        break
                    acted = True
                except Exception as exc:
                    log(f"[mcp-captcha] visual click failed: {exc}")
                    return False, ""
            elif verb in ("key", "press"):
                _send_os_key(str(action.get("key") or "Enter"))
                acted = True
                time.sleep(0.5)
        if not acted:
            continue
        time.sleep(2.0)
        try:
            fresh = mcp_driver.snapshot() or ""
        except Exception:
            fresh = ""
        if fresh and not eas._mcp_snapshot_has_human_challenge(fresh):
            log("[mcp-captcha] visual puzzle SOLVED")
            return True, fresh
    return False, ""


def _mcp_visual_antibot(snapshot_text: str) -> bool:
    text = str(snapshot_text or "").lower()
    return any(
        marker in text
        for marker in (
            "captcha",
            "cloudflare",
            "verify you are human",
            "checking your browser",
            "perimeterx",
            "datadome",
            "hcaptcha",
            "recaptcha",
            "access denied",
            "security challenge",
        )
    )


def _mcp_visual_page_point(mcp_driver, rect, x: object, y: object):
    """Convert full-window normalized coordinates to Playwright viewport pixels."""
    left, top, width, height = rect
    response = mcp_driver.run_code(
        "async (page) => ({innerWidth: await page.evaluate(() => window.innerWidth), "
        "innerHeight: await page.evaluate(() => window.innerHeight)})"
    )
    payload, _ = _extract_json_payload(str(response or ""))
    metrics = payload if isinstance(payload, dict) else {}
    inner_w = int(metrics.get("innerWidth") or width)
    inner_h = int(metrics.get("innerHeight") or height)
    nx = max(0.0, min(1000.0, float(x)))
    ny = max(0.0, min(1000.0, float(y)))
    window_x = (nx / 1000.0) * max(1, width - 1)
    window_y = (ny / 1000.0) * max(1, height - 1)
    chrome_top = max(0, height - inner_h)
    page_x = int(round(max(0, min(inner_w - 1, window_x))))
    page_y = int(round(window_y - chrome_top))
    if page_y < 0 or page_y >= inner_h:
        return None
    return page_x, page_y


def _mcp_visual_dropdown_candidates(snapshot_text: str) -> list[dict]:
    """Refs in the MCP accessibility tree that can represent dropdown controls."""
    out: list[dict] = []
    for line in str(snapshot_text or "").splitlines():
        m = re.search(r"\[ref=([^\]\s]+)\]", line)
        if not m:
            continue
        if not re.search(
            r"\b(?:combobox|listbox|select)\b|aria-haspopup=.?(?:listbox|menu)|"
            r"\b(?:select|choose|dropdown)\b",
            line,
            re.I,
        ):
            continue
        role_m = re.search(r"-\s*([a-zA-Z]+)\b", line)
        label_m = re.search(r"-\s*[a-zA-Z]+\s+[\"']([^\"']+)[\"']", line)
        out.append(
            {
                "ref": m.group(1),
                "role": (role_m.group(1).lower() if role_m else ""),
                "label": label_m.group(1) if label_m else "",
                "line": line.strip(),
            }
        )
    return out


def _mcp_visual_dropdown_ref(
    mcp_driver, snapshot_text: str, action: dict
) -> tuple[str, str]:
    """Resolve a visual dropdown/select action to an MCP ref without coordinates."""
    ref = str(action.get("ref") or "").strip()
    if ref:
        return ref, "explicit ref"
    candidates = _mcp_visual_dropdown_candidates(snapshot_text)
    if not candidates:
        try:
            snapshot_text = mcp_driver.snapshot() or ""
            candidates = _mcp_visual_dropdown_candidates(snapshot_text)
        except Exception:
            candidates = []
    if not candidates:
        return "", "no dropdown ref visible in MCP snapshot"
    desc = str(action.get("target_desc") or action.get("label") or "").strip()
    if len(candidates) == 1:
        return candidates[0]["ref"], "only visible dropdown"
    if not desc:
        return "", "multiple dropdowns visible and no target description"
    scored: list[tuple[int, dict]] = []
    for item in candidates:
        hay = " ".join(
            str(item.get(k) or "") for k in ("label", "role", "line")
        ).strip()
        score = _score_option_match(hay, desc)
        scored.append((score, item))
    scored.sort(key=lambda item: item[0], reverse=True)
    best_score = scored[0][0] if scored else 0
    best = [item for score, item in scored if score == best_score]
    if best_score >= 55 and len(best) == 1:
        return best[0]["ref"], f"matched target_desc score={best_score}"
    return "", (
        f"ambiguous dropdown target {desc!r}; candidates="
        f"{[c.get('label') or c.get('line') for c in candidates[:6]]}"
    )


def _mcp_execute_dropdown_select(
    mcp_driver, action: dict, snapshot_text: str, log=print
) -> tuple[bool, str, bool]:
    """Use MCP, never OS keys, for a visual dropdown/select action.

    Returns (ok, message, opened_for_fresh_snapshot).
    """
    value = str(
        action.get("text") or action.get("value") or action.get("option") or ""
    ).strip()
    if not value:
        return False, "dropdown select missing exact option text", False
    ref, ref_reason = _mcp_visual_dropdown_ref(mcp_driver, snapshot_text, action)
    if not ref:
        return False, ref_reason, False
    vals = [v.strip() for v in value.split(",") if v.strip()]
    native_resp = ""
    native_exc = None
    try:
        native_resp = mcp_driver.select_option(ref, vals)
    except Exception as exc:
        native_exc = exc
        native_resp = f"### Error\n{exc}"
    tool_error = False
    try:
        tool_error = bool(mcp_driver._tool_error(native_resp))
    except Exception:
        tool_error = bool(
            re.search(r"\b(error|not a <select>|failed)\b", str(native_resp), re.I)
        )
    if not native_exc and not tool_error:
        return True, f"MCP native select {ref}={value!r} ({ref_reason})", False
    try:
        custom_resp = mcp_driver.select_custom_combobox(ref, value)
        return (
            True,
            f"MCP custom combobox {ref}={value!r}: {str(custom_resp)[:120]}",
            False,
        )
    except Exception as exc:
        try:
            mcp_driver.click(ref)
            return (
                False,
                f"MCP opened dropdown {ref} for fresh option snapshot after select miss: {exc}",
                True,
            )
        except Exception as open_exc:
            return (
                False,
                f"MCP dropdown select failed for {ref}: native={str(native_resp)[:90]}; "
                f"custom={exc}; open={open_exc}",
                False,
            )


def run_mcp_visual_fallback(
    mcp_driver,
    gemini_ask,
    *,
    profile_facts: str = "",
    upload_paths: dict | None = None,
    failure_reason: str = "",
    applicant=None,
    log=print,
    max_turns: int = 6,
) -> str:
    """Visual recovery on the same Playwright MCP Chrome window.

    Every visual action uses physical OS mouse/keyboard coordinates. Playwright
    is used only to capture/verify page state between batches, never to execute
    the visual action. A successful batch returns ``resume`` so MCP takes a
    fresh accessibility snapshot with all screenshot coordinates expired.
    """
    if browser_scoped_only(mcp_driver):
        return "stuck"
    if os.name != "nt":
        log("[mcp-visual] full visual recovery is currently Windows-only")
        return "stuck"
    try:
        from PIL import ImageGrab
    except Exception as exc:
        log(f"[mcp-visual] Pillow ImageGrab unavailable: {exc}")
        return "stuck"

    if hasattr(mcp_driver, "set_upload_paths"):
        try:
            mcp_driver.set_upload_paths(upload_paths or {})
        except Exception:
            pass

    try:
        _credential_url = mcp_driver.url() or ""
    except Exception:
        _credential_url = ""
    credential_values = _credential_values_for_applicant(applicant, _credential_url)

    # User 2026-09-09: FULL-PAGE fallback. When viewport turns stop
    # advancing the page, step through scroll sections top-to-bottom so
    # Gemini sees (and can act on) below-fold content with the SAME
    # window-coordinate mapping — no new math, just new views.
    _fp_misses: dict = {}
    _fp_sections: list = []
    _fp_armed: set = set()
    _fp_note = ""
    for visual_turn in range(1, max(1, int(max_turns)) + 1):
        try:
            snapshot_before = mcp_driver.snapshot() or ""
        except Exception:
            snapshot_before = ""
        antibot = _mcp_visual_antibot(snapshot_before)
        if antibot:
            try:
                ok, fresh_snapshot = eas._mcp_wait_for_human_challenge(
                    mcp_driver,
                    reason="visual fallback detected CAPTCHA/security verification",
                    log=log,
                    snapshot_text=snapshot_before,
                    gemini_ask=gemini_ask,
                )
            except Exception as exc:
                log(f"[mcp-visual] automated challenge recovery failed: {exc}")
                ok, fresh_snapshot = False, snapshot_before
            if ok:
                try:
                    if mcp_driver.page_looks_done(fresh_snapshot):
                        return "done"
                except Exception:
                    pass
                if hasattr(mcp_driver, "_last_snapshot"):
                    try:
                        mcp_driver._last_snapshot = fresh_snapshot or ""
                    except Exception:
                        pass
                return "resume"
            log("[mcp-visual] challenge remained after bounded recovery")
            return "stuck"
        mode = "OS coordinate mouse/keyboard"
        try:
            ensure_mcp_app_tab(mcp_driver, log=log)
            # Full-page section stepping: show the next unscrolled region
            # instead of re-grabbing the same viewport that just failed.
            _fp_note = ""
            if _fp_sections:
                _fp_frac, _fp_idx, _fp_total = _fp_sections.pop(0)
                try:
                    mcp_driver.focus_window()
                    _send_os_key("Home" if _fp_idx == 1 else "PageDown")
                    time.sleep(0.6)
                except Exception as _se:
                    log(f"[mcp-visual] section scroll failed: {_se}")
                _fp_note = (
                    f"FULL-PAGE section {_fp_idx}/{_fp_total} from the top "
                    "(page scrolled; later sections cover lower content). "
                    "Act on what is VISIBLE now; if the target is further "
                    "down, reply one scroll-down."
                )
                log(f"[mcp-visual] full-page section {_fp_idx}/{_fp_total}")
            _apply_mcp_visual_zoom(mcp_driver, log=log)
            mcp_driver.focus_window()
            time.sleep(0.25)
            rect = mcp_driver.window_rect()
            if not rect:
                log("[mcp-visual] MCP Chrome rectangle unavailable")
                return "stuck"
            # User 2026-09-10: FULL laptop display like a user PrintScreen
            # (whole page + taskbar + every overlay), NOT just the tiled
            # LinkedIn window. Window-grab stays as fallback only.
            _mon = get_mcp_monitor(mcp_driver, log=log)
            try:
                if _mon is not None:
                    _ml, _mt, _mw, _mh = _mon
                    image = ImageGrab.grab(
                        bbox=(_ml, _mt, _ml + _mw, _mt + _mh),
                        all_screens=True,
                    )
                    _VISUAL_SHOT_MODE["fullscreen"] = True
                    _VISUAL_SHOT_MODE["mon"] = _mon
                    log(f"[mcp-visual] fullscreen capture {_mw}x{_mh}")
                else:
                    raise RuntimeError("no monitor resolved")
            except Exception as _fs_exc:
                log(f"[mcp-visual] fullscreen grab failed ({_fs_exc}); window fallback")
                left, top, width, height = rect
                image = ImageGrab.grab(
                    bbox=(left, top, left + width, top + height),
                    all_screens=True,
                )
                _VISUAL_SHOT_MODE["fullscreen"] = False
                _VISUAL_SHOT_MODE["mon"] = None
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        except Exception as exc:
            log(f"[mcp-visual] full MCP-window screenshot failed: {exc}")
            return "stuck"

        prompt = f"""You are visually recovering the LIVE Playwright MCP Chrome window after MCP tools failed.
Failure reason: {failure_reason or "MCP action failed or did not update the page"}.
Execution mode for this page: {mode}.
VISUAL MODE ONLY for ordinary controls: return normalized x/y coordinates and never return MCP eN/fNeN refs. Ordinary click/type/upload/key/scroll actions are executed through real Windows mouse/keyboard input.
Dropdown exception: for action="select", the local hand will route to Playwright MCP. Use the exact visible option text. Never rely on ArrowDown/Enter for dropdowns.
Read the CURRENT screenshot strictly TOP TO BOTTOM. Return EVERY safe visible web action in one response, up to 12 actions, in exact execution order. Do not return only one ordinary click/type when multiple independent controls are visible.
{_fp_note}
SCREENSHOT SCOPE (user 2026-09-10): the attached image is a FULL LAPTOP DISPLAY capture — like a user PrintScreen — showing the whole screen including the browser window, taskbar, and every overlay/popup. Coordinates are 0..1000 over the ENTIRE DISPLAY (not just the browser window): a control at the screen's right edge is x~990 even if the browser occupies the left half. Read popups, cookie dialogs, toasts, and background page content all from this one image.
Put all visible ordinary click/type/upload/key actions that can safely execute without refreshing the page into the SAME JSON actions array. Do not split them across replies. A Continue/Next/Review/Submit/navigation action must be last.
FOREGROUND POPUP RULE: before reading or acting on background fields, inspect the whole screenshot for a modal, popup, cookie banner, consent banner, chat/AI assistant, newsletter, survey, or leave/discard confirmation. If one is present, return actions ONLY for that foreground surface this turn. Dismiss unrelated promotional/chat/newsletter overlays; prefer Reject/Decline/Only necessary for cookies when available; choose Continue/Resume for the current application; choose Cancel/Stay when the alternative would leave or discard the application. Never click a background field through an overlay. After resolving it, wait for the next screenshot before continuing the form.
EMAIL AUTH RULE: when Email and Mobile/Phone/SMS sign-in choices are both visible, return ONLY the click on Sign in with Email this turn. Do not type a phone number, click Get code, or request an SMS code. Email verification is recoverable through the connected Gmail workflow; SMS verification is not.
SALARY/PAY RULE: never enter 0, blank, negotiable-only, or an implausibly tiny amount. Use the applicant's explicit preference, then a posted range, then a realistic lower-middle market figure for the role/location/unit. For a US internship with no range, use 28 in a numeric hourly field or '$28/hour, negotiable' in free text. Match annual/monthly/hourly units.
Dropdown barrier: if the next unfinished control is a dropdown, return ONLY that one select action. The local hand routes it through fast Playwright MCP selection, refreshes the page, and the next screenshot will be used to batch all remaining visible actions.
Do not skip an earlier visible empty field or document control to operate a lower dropdown.
Resume/CV upload must happen before screening dropdowns. If a transcript/academic-record upload is requested, use file=transcript.
A visible "Autofill with Resume" / "Apply with Resume" button is navigation, not the upload control. Return a CLICK for it as the final action; only return UPLOAD when a real file-picker/drop-zone control is visible.
A Continue/Next/Review/Submit action must be LAST because it changes the page.
Return ONLY {{"actions":[...]}} JSON. Allowed actions:
  {{"action":"click","x":0..1000,"y":0..1000,"target_desc":"..."}}
  {{"action":"type","x":0..1000,"y":0..1000,"text":"...","target_desc":"..."}}
  {{"action":"select","x":0..1000,"y":0..1000,"text":"exact option","target_desc":"..."}}
  {{"action":"upload","file":"resume|cover|transcript","x":0..1000,"y":0..1000,"target_desc":"..."}}
  {{"action":"key","key":"Tab|Enter|Escape|ArrowDown|ArrowUp"}}
  {{"action":"scroll","scroll_direction":"up|down","scroll_amount":500}}
  {{"action":"done"}}
  {{"action":"stuck","reasoning":"..."}}
Coordinates cover the ENTIRE tiled MCP Chrome window, including browser chrome. Web content is zoomed out to fit the split-screen viewport; the image is not a partial crop. Never invent hidden fields.

Applicant/document context:
{str(profile_facts or "")[:5000]}

AUTH CREDENTIAL TOKENS:
{_credential_token_prompt()}
AUTH PRIORITY: Google SSO first, LinkedIn SSO second, Email sign-in third, saved-site credentials next, and Create account only when no saved credential works or exists. Never choose Mobile/Phone/SMS while Email is available."""
        try:
            try:
                reply = (
                    gemini_ask(prompt, screenshot_b64=png_b64, model_mode="standard")
                    or ""
                )
            except TypeError:
                reply = gemini_ask(prompt, screenshot_b64=png_b64) or ""
            actions = _parse_gemini_actions(
                reply, max_actions=max(8, _MAX_SCREENSHOT_ACTIONS)
            )
        except Exception as exc:
            log(f"[mcp-visual] Gemini visual recovery failed: {exc}")
            continue
        if _is_parse_failure_actions(actions):
            log("[mcp-visual] Gemini returned no usable ordered visual actions")
            continue

        plan_summary: list[str] = []
        for planned in actions:
            planned_verb = str(planned.get("action") or "unknown").upper()
            planned_target = str(planned.get("target_desc") or "").strip()
            if planned_verb == "UPLOAD":
                planned_target = str(planned.get("file") or "resume")
            coords = ""
            if planned.get("x") is not None and planned.get("y") is not None:
                coords = f"@{planned.get('x')},{planned.get('y')}"
            plan_summary.append(
                ":".join(
                    part for part in (planned_verb, planned_target, coords) if part
                )
            )
        log("[mcp-visual] ordered OS plan: " + " -> ".join(plan_summary))

        did_action = False
        create_submitted = False
        for index, action in enumerate(actions):
            action = _resolve_action_credential_tokens(action, credential_values)
            verb = str(action.get("action") or "").lower()
            if verb == "click" and re.search(
                r"create\s+(?:an\s+)?account|sign\s*up|register",
                str(action.get("target_desc") or ""),
                re.I,
            ):
                create_submitted = True
            if verb in ("done", "stop"):
                try:
                    return (
                        "done"
                        if mcp_driver.page_looks_done(snapshot_before)
                        else "resume"
                    )
                except Exception:
                    return "resume"
            if verb == "stuck":
                _stuck_reason = str(action.get("reasoning") or "unknown")
                if eas._mcp_snapshot_has_human_challenge(
                    f"{snapshot_before}\n{_stuck_reason}"
                ):
                    log(
                        "[mcp-captcha] visual fallback labeled a challenge STUCK; "
                        "invoking the dedicated solver"
                    )
                    solved, fresh = eas._mcp_wait_for_human_challenge(
                        mcp_driver,
                        reason="visual Gemini identified a CAPTCHA/security puzzle",
                        log=log,
                        snapshot_text=snapshot_before,
                        gemini_ask=gemini_ask,
                    )
                    if solved:
                        try:
                            mcp_driver._last_snapshot = fresh or ""
                        except Exception:
                            pass
                        return "resume"
                log(
                    "[mcp-visual] Gemini reported visual recovery stuck: "
                    + _stuck_reason
                )
                return "stuck"
            if verb == "upload":
                try:
                    kind, path = _resolve_upload_kind_path(action, upload_paths or {})
                    if not path or not os.path.isfile(path):
                        raise RuntimeError(f"no configured {kind} file")
                    screen_x, screen_y = _shot_coords_to_screen(
                        rect, action.get("x"), action.get("y")
                    )
                    mcp_driver.focus_window()
                    eas._sendinput_click(screen_x, screen_y)
                    if not _drive_native_file_dialog(path, log=log):
                        _dismiss_native_file_dialog(log)
                        raise RuntimeError("native file dialog did not accept the path")
                    if hasattr(mcp_driver, "mark_files_uploaded"):
                        mcp_driver.mark_files_uploaded([path])
                    log(
                        f"[mcp-visual] OS-uploaded {kind} at ({screen_x},{screen_y}): "
                        f"{os.path.basename(path)}"
                    )
                    did_action = True
                except Exception as exc:
                    log(f"[mcp-visual] OS document upload failed: {exc}")
                continue
            if verb == "scroll":
                direction = str(
                    action.get("scroll_direction") or action.get("direction") or "down"
                ).lower()
                amount = max(120, min(1200, int(action.get("scroll_amount") or 500)))
                try:
                    mcp_driver.focus_window()
                    _send_os_key("PageUp" if direction == "up" else "PageDown")
                    did_action = True
                except Exception as exc:
                    log(f"[mcp-visual] scroll failed; refreshing screenshot: {exc}")
                continue
            if verb in ("key", "press"):
                key = str(action.get("key") or "Enter")
                try:
                    mcp_driver.focus_window()
                    _send_os_key(key)
                    did_action = True
                except Exception as exc:
                    log(f"[mcp-visual] key action failed; refreshing screenshot: {exc}")
                continue
            if verb not in ("click", "type", "paste", "select"):
                continue
            if verb == "select":
                ok, msg, opened = _mcp_execute_dropdown_select(
                    mcp_driver, action, snapshot_before, log=log
                )
                log(f"[mcp-visual] dropdown via MCP: {'OK' if ok else 'WAIT'} — {msg}")
                if ok or opened:
                    try:
                        mcp_driver._last_snapshot = ""
                    except Exception:
                        pass
                    return "resume"
                continue
            try:
                screen_x, screen_y = _shot_coords_to_screen(
                    rect, action.get("x"), action.get("y")
                )
            except (TypeError, ValueError):
                log(f"[mcp-visual] rejected {verb} with invalid coordinates")
                continue
            text_value = str(action.get("text") or action.get("value") or "")
            try:
                tabs_before = []
                if verb == "click" and hasattr(mcp_driver, "list_tab_entries"):
                    try:
                        tabs_before = mcp_driver.list_tab_entries()
                    except Exception:
                        tabs_before = []
                mcp_driver.focus_window()
                eas._sendinput_click(screen_x, screen_y)
                if verb in ("type", "paste"):
                    _send_os_hotkey("ctrl", "a")
                    eas._sendinput_paste(text_value)
            except Exception as exc:
                log(f"[mcp-visual] {verb} failed; refreshing screenshot: {exc}")
                continue
            did_action = True
            if tabs_before and hasattr(mcp_driver, "activate_new_tab_if_opened"):
                try:
                    new_tab = mcp_driver.activate_new_tab_if_opened(
                        tabs_before, settle_seconds=0.2
                    )
                except Exception as exc:
                    log(f"[mcp-visual] new-tab check failed: {exc}")
                    new_tab = None
                if new_tab:
                    log(
                        f"[mcp-visual] selected spawned MCP tab "
                        f"{new_tab.get('index')} ({str(new_tab.get('url') or '')[:120]}); "
                        "expiring coordinates so Gemini screenshots the new tab"
                    )
                    try:
                        mcp_driver._last_snapshot = ""
                    except Exception:
                        pass
                    return "resume"
            if verb == "click" and re.search(
                r"continue|next|review|submit|apply|autofill|sign.?in|sign.?up",
                str(action.get("target_desc") or ""),
                re.I,
            ):
                break
            if index >= 7:
                break

        time.sleep(0.8)
        try:
            snapshot_after = mcp_driver.snapshot() or ""
            if mcp_driver.page_looks_done(snapshot_after):
                return "done"
        except Exception:
            snapshot_after = ""
        before_sig = _mcp_visual_snapshot_signature(snapshot_before)
        after_sig = _mcp_visual_snapshot_signature(snapshot_after)
        if did_action and before_sig and after_sig and after_sig != before_sig:
            if create_submitted and not re.search(
                r"sign\s*up|create\s+(?:an\s+)?account|confirm\s+password|password\s+textbox",
                snapshot_after,
                re.I,
            ):
                try:
                    _created_url = mcp_driver.url() or _credential_url
                except Exception:
                    _created_url = _credential_url
                _store_created_site_credential(_created_url, credential_values, log=log)
            mcp_driver._last_snapshot = ""
            log(
                f"[mcp-visual] visual {mode} batch changed meaningful page state; "
                "expiring all coordinates and returning to fresh MCP refs"
            )
            return "resume"
        if did_action:
            log(
                f"[mcp-visual] visual {mode} batch did not update the MCP page; "
                "taking a fresh screenshot"
            )
            # User 2026-09-09: two consecutive no-advance batches on the
            # same page state trigger the FULL-PAGE fallback (scroll
            # sections top-to-bottom on subsequent turns). One pass per
            # page state; cleared when the page advances (resume path).
            try:
                _fp_key = after_sig or before_sig
                _fp_n = int(_fp_misses.get(_fp_key, 0) or 0) + 1
                _fp_misses[_fp_key] = _fp_n
                if _fp_n == 2 and not _fp_sections and _fp_key not in _fp_armed:
                    _nsec = 5
                    _fp_armed.add(_fp_key)
                    _fp_sections = [
                        (round(i / max(1, _nsec - 1), 3), i + 1, _nsec)
                        for i in range(_nsec)
                    ]
                    log(
                        "[mcp-visual] FULL-PAGE OS fallback armed: "
                        f"Home + {_nsec - 1} PageDown sections"
                    )
            except Exception as _fp_e:
                log(f"[mcp-visual] full-page arming failed: {_fp_e}")
    return "stuck"


# ──────────────────────────────────────────────────────────────────────────
# Shared focus + value helpers — used by paste/type executors.
# ──────────────────────────────────────────────────────────────────────────


def _read_active_value(driver) -> str:
    """Read .value of document.activeElement, safely (returns '' if no
    activeElement or it lacks a value property — never raises)."""
    try:
        return (
            driver.execute_script(
                "var a = document.activeElement;"
                "if (!a) return '';"
                "if (a.isContentEditable) return a.innerText || '';"
                "return ('value' in a) ? (a.value || '') : '';"
            )
            or ""
        )
    except Exception:
        return ""


def _target_at(driver, vx: int, vy: int):
    """Return the exact DOM element under a viewport point."""
    try:
        return driver.execute_script(
            "return document.elementFromPoint(arguments[0], arguments[1]);", vx, vy
        )
    except Exception:
        return None


def _resolve_fill_target(driver, el):
    """Resolve a visual hit/wrapper to the actual fillable element."""
    if el is None:
        return None
    try:
        return driver.execute_script(
            r"""
            var el = arguments[0];
            function fillable(n) {
                if (!n) return false;
                var tag = (n.tagName || '').toLowerCase();
                return tag === 'input' || tag === 'textarea' ||
                       tag === 'select' || n.isContentEditable;
            }
            if (fillable(el)) return el;
            var tag = (el.tagName || '').toLowerCase();
            if (tag === 'html' || tag === 'body') return el;
            var r = el.getBoundingClientRect && el.getBoundingClientRect();
            if (r && (r.width > window.innerWidth * 0.80 ||
                      r.height > window.innerHeight * 0.40)) {
                return el;
            }
            if (tag === 'label' && el.htmlFor) {
                var byFor = document.getElementById(el.htmlFor);
                if (byFor && fillable(byFor)) return byFor;
            }
            var inner = el.querySelector && el.querySelector(
                "input:not([type=hidden]),textarea,select,[contenteditable=true]");
            return inner || el;
        """,
            el,
        )
    except Exception:
        return el


def _find_fill_target_by_desc(driver, desc: str) -> dict | None:
    """Find a visible fillable/dropdown target by Gemini's target_desc.

    Used only as a recovery path when the screenshot coordinate lands on
    nearby label/alert text instead of the actual input. Keeps the primary
    execution visual/coordinate-driven, but prevents one bad pixel from making
    a clear action like "Country dropdown" do nothing.
    """
    desc = str(desc or "").strip()
    if not desc:
        return None
    try:
        return driver.execute_script(
            r"""
            var desc = (arguments[0] || '').toLowerCase();
            var generic = new Set([
                'field','input','dropdown','select','combobox','combo','box',
                'button','text','required','mandatory','the','a','an','for'
            ]);
            var words = desc.split(/[^a-z0-9]+/)
                .filter(function(w){ return w && w.length > 1 && !generic.has(w); });
            if (!words.length) return null;
            function visible(el) {
                if (!el) return false;
                var r = el.getBoundingClientRect();
                if (!r || r.width < 8 || r.height < 8) return false;
                if (r.bottom < 0 || r.top > (window.innerHeight || 0)) return false;
                var s = getComputedStyle(el);
                return s.display !== 'none' && s.visibility !== 'hidden' &&
                       parseFloat(s.opacity || '1') > 0.05;
            }
            function labelFor(el) {
                var out = [];
                try {
                    if (el.id) {
                        document.querySelectorAll('label[for="' +
                            (window.CSS && CSS.escape ? CSS.escape(el.id) : el.id) +
                            '"]').forEach(function(l){ out.push(l.innerText || l.textContent || ''); });
                    }
                } catch(e) {}
                try {
                    var labelled = el.getAttribute('aria-labelledby') || '';
                    labelled.split(/\s+/).forEach(function(id){
                        var n = id && document.getElementById(id);
                        if (n) out.push(n.innerText || n.textContent || '');
                    });
                } catch(e) {}
                try {
                    var p = el.closest('label,[data-automation-id],[class],[role=group]');
                    if (p) out.push(p.innerText || p.textContent || '');
                } catch(e) {}
                return out.join(' ');
            }
            function hay(el) {
                return [
                    el.getAttribute('aria-label') || '',
                    el.getAttribute('placeholder') || '',
                    el.getAttribute('name') || '',
                    el.id || '',
                    el.getAttribute('data-automation-id') || '',
                    el.getAttribute('title') || '',
                    labelFor(el)
                ].join(' ').toLowerCase().replace(/\s+/g, ' ');
            }
            function fillableSelector() {
                return [
                    'input:not([type=hidden]):not([type=file])',
                    'textarea',
                    'select',
                    '[contenteditable=true]',
                    '[role=combobox]',
                    '[role=textbox]',
                    '[role=searchbox]',
                    '[aria-haspopup=listbox]',
                    '[aria-haspopup=menu]',
                    'button[aria-haspopup]',
                    'div[aria-haspopup]'
                ].join(',');
            }
            var best = null, bestScore = 0;
            Array.from(document.querySelectorAll(fillableSelector())).forEach(function(el){
                if (!visible(el)) return;
                var h = hay(el);
                if (!h) return;
                var score = 0;
                words.forEach(function(w){
                    if (h.indexOf(w) >= 0) score += (w.length >= 4 ? 3 : 1);
                });
                if (score <= 0) return;
                var r = el.getBoundingClientRect();
                var cy = r.top + Math.min(Math.max(r.height / 2, 10), 26);
                var item = {
                    el: el,
                    x: Math.round(r.left + r.width / 2),
                    y: Math.round(cy),
                    score: score,
                    text: h.slice(0, 120)
                };
                if (!best || item.score > best.score ||
                    (item.score === best.score && item.y < best.y)) {
                    best = item;
                }
            });
            return best;
        """,
            desc,
        )
    except Exception:
        return None


def _fill_target_meta(driver, el) -> dict:
    try:
        return (
            driver.execute_script(
                r"""
            var el = arguments[0];
            if (!el) return {};
            var wrap = el.closest ? el.closest('[role=combobox]') : null;
            return {
                tag: (el.tagName || '').toLowerCase(),
                input_type: (el.getAttribute('type') || '').toLowerCase(),
                role: (el.getAttribute('role') || '').toLowerCase(),
                id: el.id || '',
                contenteditable: el.isContentEditable === true,
                haspopup: (el.getAttribute('aria-haspopup') || '').toLowerCase(),
                aauto: (el.getAttribute('aria-autocomplete') || '').toLowerCase(),
                in_combobox_wrap: !!(wrap && wrap !== el)
            };
        """,
                el,
            )
            or {}
        )
    except Exception:
        return {}


def _read_element_value(driver, el) -> str:
    """Read the value from a pinned element instead of activeElement."""
    if el is None:
        return ""
    try:
        return (
            driver.execute_script(
                r"""
            var el = arguments[0];
            if (!el) return '';
            var tag = (el.tagName || '').toLowerCase();
            if (tag === 'select') {
                var opt = el.options && el.options[el.selectedIndex];
                return opt ? ((opt.text || opt.value || '').toString()) : '';
            }
            if (el.isContentEditable) return el.innerText || '';
            return ('value' in el) ? (el.value || '') : '';
        """,
                el,
            )
            or ""
        )
    except Exception:
        return ""


def _clear_element_value(driver, el) -> None:
    """Clear a pinned fillable element without touching any other focus."""
    if el is None:
        return
    try:
        driver.execute_script(
            r"""
            var el = arguments[0];
            if (!el) return;
            if (el.isContentEditable) {
                el.innerText = '';
            } else if ('value' in el) {
                el.value = '';
            }
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
        """,
            el,
        )
    except Exception:
        pass


def _value_matches(landed: str, want: str) -> bool:
    """Loose equality — accepts prefix-match either way so OS auto-completion
    (e.g. a date picker formatting our text) doesn't false-fail."""
    if not landed or not want:
        return False
    l = landed.strip().lower()
    w = want.strip().lower()
    return w in l or l in w or w[: max(1, len(w) // 2)] in l


def _wait_for_focus(driver, target_el, timeout: float = 0.18) -> bool:
    deadline = time.time() + max(0.0, timeout)
    while True:
        ok, _diag = _focus_still_on_target(driver, target_el)
        if ok:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.015)


def _wait_for_value(driver, target_el, want: str = "", timeout: float = 0.20) -> str:
    deadline = time.time() + max(0.0, timeout)
    last = ""
    while True:
        last = _read_element_value(driver, target_el)
        if want:
            if _value_matches(last, want):
                return last
        elif last:
            return last
        if time.time() >= deadline:
            return last
        time.sleep(0.015)


def _wait_for_click_result(
    driver, pre_url: str, timeout: float = 0.35
) -> tuple[bool, bool]:
    deadline = time.time() + max(0.0, timeout)
    while True:
        landed = False
        url_changed = False
        try:
            landed = bool(
                driver.execute_script("return !!window.__vad_target_clicked;")
            )
        except Exception:
            pass
        try:
            url_changed = driver.current_url != pre_url
        except Exception:
            pass
        if landed or url_changed or time.time() >= deadline:
            return landed, url_changed
        time.sleep(0.015)


@requires_desktop
def _send_os_key(key: str, presses: int = 1) -> None:
    key = (key or "").strip().lower()
    presses = max(1, int(presses or 1))
    try:
        import pyautogui

        pyautogui.FAILSAFE = False
        pyautogui.press(key, presses=presses, interval=0.015)
        return
    except Exception:
        pass
    import ctypes

    user32 = ctypes.windll.user32
    vk_map = {
        "tab": 0x09,
        "enter": 0x0D,
        "esc": 0x1B,
        "escape": 0x1B,
        "space": 0x20,
        "down": 0x28,
        "up": 0x26,
        "left": 0x25,
        "right": 0x27,
        "backspace": 0x08,
        "delete": 0x2E,
        "home": 0x24,
        "end": 0x23,
        "pagedown": 0x22,
        "pageup": 0x21,
    }
    vk = vk_map.get(key)
    if not vk:
        return
    for _ in range(presses):
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.015)
        user32.keybd_event(vk, 0, 2, 0)
        time.sleep(0.015)


@requires_desktop
def _send_os_hotkey(*keys: str) -> None:
    keys = tuple((k or "").strip().lower() for k in keys if k)
    if not keys:
        return
    try:
        import pyautogui

        pyautogui.FAILSAFE = False
        pyautogui.hotkey(*keys)
        return
    except Exception:
        pass
    import ctypes

    user32 = ctypes.windll.user32
    vk_map = {
        "alt": 0x12,
        "ctrl": 0x11,
        "control": 0x11,
        "shift": 0x10,
        "down": 0x28,
        "up": 0x26,
        "enter": 0x0D,
        "space": 0x20,
        "home": 0x24,
        "end": 0x23,
        "0": 0x30,
        "-": 0xBD,
        "minus": 0xBD,
    }
    vks = [vk_map.get(k) for k in keys]
    vks = [vk for vk in vks if vk]
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.015)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, 2, 0)


@requires_desktop
def _send_os_clear_field() -> None:
    try:
        import pyautogui

        pyautogui.FAILSAFE = False
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.02)
        pyautogui.press("backspace")
        return
    except Exception:
        pass
    import ctypes

    user32 = ctypes.windll.user32
    VK_CONTROL = 0x11
    VK_A = 0x41
    VK_BACK = 0x08
    KEYUP = 0x0002
    user32.keybd_event(VK_CONTROL, 0, 0, 0)
    user32.keybd_event(VK_A, 0, 0, 0)
    user32.keybd_event(VK_A, 0, KEYUP, 0)
    user32.keybd_event(VK_CONTROL, 0, KEYUP, 0)
    time.sleep(0.02)
    user32.keybd_event(VK_BACK, 0, 0, 0)
    user32.keybd_event(VK_BACK, 0, KEYUP, 0)


def _auto_accept_cookie_banners(driver, log=print) -> bool:
    """Click 'Accept All' / 'Accept Cookies' / 'Got it' on cookie/consent
    banners before Gemini sees the page. One-shot — runs only when visible.
    Returns True if a banner was clicked, False if none found."""
    _JS_CLICK_ACCEPT = r"""
(function(){
  var sels = [
    '#onetrust-accept-btn-handler',
    '.cookie-accept', '.accept-cookies',
    '.cc-btn', '.cc-allow', '.agree-button',
    '#cookiescript_accept', '#cookiescript_accept_all',
    '.fc-cta-consent', '.fc-button.fc-cta-consent',
    '.osano-cm-accept', '.osano-cm-accept-all',
    '[id*="accept" i][id*="cookie" i]',
  ];
  for (var i=0; i<sels.length; i++){
    var el = document.querySelector(sels[i]);
    if (el && el.offsetParent !== null){ el.click(); return true; }
  }
  var all = document.querySelectorAll('button,a,span,div[role="button"]');
  for (var i=0; i<all.length; i++){
    if (all[i].offsetParent === null) continue;
    var t = (all[i].textContent||'').trim().toLowerCase();
    if (t.indexOf('accept all')>=0 || t.indexOf('accept cookies')>=0 ||
        t.indexOf('got it')>=0 ||
        (t.indexOf('accept')>=0 && (t.indexOf('cookie')>=0||t.indexOf('consent')>=0))){
      all[i].click(); return true;
    }
  }
  return false;
})()
"""
    try:
        clicked = driver.execute_script(_JS_CLICK_ACCEPT)
        if clicked:
            log("[cookie] auto-accepted cookie/consent banner")
            time.sleep(0.5)
            return True
    except Exception:
        pass
    return False


@requires_desktop
def _send_os_wheel(direction: str, amount: int) -> None:
    # Chrome scrolls ~100px per wheel notch. The old /45 divisor (plus a
    # 4-notch floor) overshot every scroll ~2.2x, so Gemini kept burning a
    # turn scrolling back up (user 2026-06-11). Calibrate at 110px/notch.
    clicks = max(1, min(40, round(abs(amount or 800) / 110)))
    delta_clicks = clicks if direction == "up" else -clicks
    try:
        import ctypes

        user32 = ctypes.windll.user32
        MOUSEEVENTF_WHEEL = 0x0800
        remaining = abs(delta_clicks)
        sign = 1 if delta_clicks > 0 else -1
        while remaining > 0:
            chunk = min(12, remaining)
            user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(sign * chunk * 120), 0)
            remaining -= chunk
            time.sleep(0.01)
        return
    except Exception:
        pass
    try:
        import pyautogui

        pyautogui.FAILSAFE = False
        pyautogui.scroll(delta_clicks)
        return
    except Exception:
        pass
    import ctypes

    user32 = ctypes.windll.user32
    MOUSEEVENTF_WHEEL = 0x0800
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, int(delta_clicks * 120), 0)


def _read_scroll_y(driver) -> float:
    try:
        return float(driver.execute_script("return window.scrollY || 0;") or 0)
    except Exception:
        return 0.0


def _dynamic_scroll_plan(driver, direction: str, amount: int) -> dict:
    try:
        return (
            driver.execute_script(
                r"""
            var dir = (arguments[0] || 'down').toLowerCase();
            var requested = Math.max(600, Number(arguments[1] || 1200));
            var y = window.scrollY || 0;
            var vh = window.innerHeight || 600;
            var doc = document.documentElement, body = document.body;
            var maxY = Math.max(0,
                Math.max(doc.scrollHeight, body ? body.scrollHeight : 0) - vh);
            var selectors = [
                'input:not([type=hidden])','textarea','select','button',
                'a[href]','[role=button]','[role=link]','[role=checkbox]',
                '[role=radio]','[role=combobox]','[contenteditable=true]',
                'fieldset','legend','h1','h2','h3','h4','p','.row',
                'section','article','[id]'
            ];
            var seen = new Set(), items = [];
            function visible(el) {
                if (!el || seen.has(el)) return false;
                seen.add(el);
                var r = el.getBoundingClientRect();
                if (!r || r.width < 8 || r.height < 8) return false;
                var st = getComputedStyle(el);
                if (st.visibility === 'hidden' || st.display === 'none' ||
                    Number(st.opacity || 1) <= 0.05) return false;
                var text = ((el.innerText || el.value ||
                    el.getAttribute('aria-label') || el.placeholder || '')
                    + '').trim();
                var tag = (el.tagName || '').toLowerCase();
                if (!text && !/input|select|textarea|button|a/.test(tag) &&
                    !el.id) return false;
                return true;
            }
            selectors.forEach(function(sel) {
                Array.prototype.forEach.call(
                    document.querySelectorAll(sel), function(el) {
                        if (!visible(el)) return;
                        var r = el.getBoundingClientRect();
                        items.push({
                            top: r.top + y,
                            bottom: r.bottom + y,
                            tag: (el.tagName || '').toLowerCase(),
                            id: el.id || '',
                            text: ((el.innerText || el.value ||
                                el.getAttribute('aria-label') ||
                                el.placeholder || '') + '').trim().slice(0, 80)
                        });
                    });
            });
            items.sort(function(a, b) { return a.top - b.top; });
            // Land the goal element ~25% down the viewport, not flush at the
            // top — keeps the question/label context above it visible so
            // Gemini doesn't ask to scroll back up (user 2026-06-11).
            var margin = Math.round(vh * 0.25);
            var target = null, chosen = null;
            if (dir === 'up') {
                var upThreshold = y - Math.max(140, vh * 0.30);
                for (var i = items.length - 1; i >= 0; i--) {
                    if (items[i].top < upThreshold) {
                        chosen = items[i];
                        target = Math.max(0, chosen.top - margin);
                        break;
                    }
                }
                if (target === null) target = Math.max(0, y - Math.max(requested, vh * 0.85));
            } else {
                var downThreshold = y + Math.max(180, vh * 0.62);
                for (var j = 0; j < items.length; j++) {
                    if (items[j].top > downThreshold) {
                        chosen = items[j];
                        target = Math.min(maxY, Math.max(0, items[j].top - margin));
                        break;
                    }
                }
                if (target === null) target = Math.min(maxY, y + Math.max(requested, vh * 0.88));
            }
            return {
                start: y, target: target, maxY: maxY, vh: vh,
                chosen: chosen,
                reason: chosen ? ((chosen.tag || '') + (chosen.id ? '#' + chosen.id : '') +
                    (chosen.text ? ' ' + chosen.text : '')) : 'viewport chunk'
            };
        """,
                direction,
                amount,
            )
            or {}
        )
    except Exception:
        cur = _read_scroll_y(driver)
        fallback = cur + (amount if direction == "down" else -amount)
        return {"start": cur, "target": max(0, fallback), "reason": "fallback"}


def _find_modal_scroll_surface(driver) -> dict:
    """Find the best visible modal scroll container for OS-wheel fallback."""
    try:
        return (
            driver.execute_script(r"""
            function visible(el){
                if (!el || el.nodeType !== 1) return false;
                var s; try { s = getComputedStyle(el); } catch(e) { return false; }
                if (s.display === 'none' || s.visibility === 'hidden') return false;
                if (parseFloat(s.opacity || '1') < 0.05) return false;
                var r = el.getBoundingClientRect();
                return r.width >= 160 && r.height >= 120;
            }
            function validRoot(el){
                if (!visible(el)) return false;
                var tag = (el.tagName || '').toLowerCase();
                var id = (el.id || '').toLowerCase();
                var inIframe = !!window.__easy_apply_in_iframe;
                var r = el.getBoundingClientRect();
                var vw = window.innerWidth || 1, vh = window.innerHeight || 1;
                if (!inIframe && (tag === 'body' || tag === 'html' || id === 'root')) return false;
                if (!inIframe && r.width >= vw * 0.94 && r.height >= vh * 0.94) return false;
                return true;
            }
            function canScroll(el){
                if (!visible(el)) return false;
                var s = getComputedStyle(el);
                if (s.overflowY !== 'auto' && s.overflowY !== 'scroll'
                        && s.overflowY !== 'overlay') return false;
                return el.scrollHeight > el.clientHeight + 4;
            }
            var roots = [];
            var pinned = window.__easy_apply_scope_el;
            if (pinned && validRoot(pinned)) roots.push(pinned);
            document.querySelectorAll(
                '.jobs-easy-apply-modal, .jobs-easy-apply-content, ' +
                '.artdeco-modal, [role="dialog"], [aria-modal="true"], ' +
                '[class*="easy-apply" i], [class*="modal" i]'
            ).forEach(function(el){ if (validRoot(el)) roots.push(el); });
            var best = null, bestScore = -1;
            for (var i = 0; i < roots.length; i++){
                var cands = [roots[i]].concat(Array.from(roots[i].querySelectorAll('*')));
                for (var j = 0; j < cands.length; j++){
                    var c = cands[j];
                    if (!canScroll(c)) continue;
                    var r = c.getBoundingClientRect();
                    var range = c.scrollHeight - c.clientHeight;
                    var hasFields = c.querySelector(
                        'input,textarea,select,[role=combobox],button') ? 1 : 0;
                    var score = range + (r.width * r.height) / 1000 + hasFields * 10000;
                    if (score > bestScore) { best = c; bestScore = score; }
                }
            }
            if (!best) return {ok:false};
            var br = best.getBoundingClientRect();
            return {
                ok: true,
                x: Math.round(br.left + br.width / 2),
                y: Math.round(br.top + br.height / 2),
                top: best.scrollTop,
                max: best.scrollHeight - best.clientHeight
            };
        """)
            or {}
        )
    except Exception:
        return {}


def _cursor_still_on_target(driver, target_el, vx: int, vy: int) -> tuple[bool, str]:
    if target_el is None:
        return False, "no pinned target element"
    return eas._cursor_on_intended_element(driver, target_el, vx, vy)


def _focus_still_on_target(driver, target_el) -> tuple[bool, str]:
    if target_el is None:
        return False, "no pinned target element"
    return eas._focus_on_intended_element(driver, target_el)


def _install_input_guard(driver, target_el) -> bool:
    """Block paste/key input if focus drifts away from the pinned target."""
    if target_el is None:
        return False
    try:
        return bool(
            driver.execute_script(
                r"""
            var target = arguments[0];
            if (!target) return false;
            if (window.__vadInputGuardCleanup) {
                try { window.__vadInputGuardCleanup(); } catch (_) {}
            }
            window.__vadInputGuardBlocked = false;
            function owns(node) {
                if (!node || !target) return false;
                if (node === target) return true;
                if (target.contains && target.contains(node)) return true;
                if (node.contains && node.contains(target)) return true;
                return false;
            }
            function guard(e) {
                if (owns(e.target)) return;
                window.__vadInputGuardBlocked = true;
                try { e.preventDefault(); } catch (_) {}
                try { e.stopImmediatePropagation(); } catch (_) {}
            }
            document.addEventListener('beforeinput', guard, true);
            document.addEventListener('paste', guard, true);
            document.addEventListener('keydown', guard, true);
            document.addEventListener('keypress', guard, true);
            window.__vadInputGuardCleanup = function() {
                document.removeEventListener('beforeinput', guard, true);
                document.removeEventListener('paste', guard, true);
                document.removeEventListener('keydown', guard, true);
                document.removeEventListener('keypress', guard, true);
            };
            return true;
        """,
                target_el,
            )
        )
    except Exception:
        return False


def _finish_input_guard(driver) -> bool:
    """Remove the input guard and return whether it blocked any input."""
    try:
        return bool(
            driver.execute_script(r"""
            var blocked = !!window.__vadInputGuardBlocked;
            if (window.__vadInputGuardCleanup) {
                try { window.__vadInputGuardCleanup(); } catch (_) {}
            }
            window.__vadInputGuardCleanup = null;
            window.__vadInputGuardBlocked = false;
            return blocked;
        """)
        )
    except Exception:
        return False


def _click_to_focus(driver, target_el, vx, vy, log, label="click") -> tuple[bool, str]:
    """Focus a field using only OS-level mouse clicks."""

    def _describe_active() -> str:
        try:
            return (
                driver.execute_script(
                    "var a=document.activeElement;"
                    "return a ? (a.tagName.toLowerCase() + (a.id?'#'+a.id:'')) : 'none';"
                )
                or ""
            )
        except Exception:
            return ""

    click_x, click_y = vx, vy
    try:
        rect = driver.execute_script(
            r"""
            var r = arguments[0] && arguments[0].getBoundingClientRect();
            if (!r || r.width < 2 || r.height < 2) return null;
            return {x: Math.round(r.left + r.width / 2),
                    y: Math.round(r.top + r.height / 2)};
        """,
            target_el,
        )
        if rect and rect.get("x") is not None and rect.get("y") is not None:
            click_x, click_y = int(rect["x"]), int(rect["y"])
    except Exception:
        pass

    for attempt in range(1, 3):
        ok_cursor, cursor_msg = _cursor_still_on_target(
            driver, target_el, click_x, click_y
        )
        if not ok_cursor:
            return False, f"pixel is no longer over pinned target: {cursor_msg}"
        eas._foreground_browser_global(driver)
        sx, sy = _calibrate_viewport_to_screen(driver, click_x, click_y)
        log(
            f"  [{label}] OS mouse focus attempt {attempt}: "
            f"viewport({click_x},{click_y}) -> screen({sx},{sy}) "
            f"(pre-active={_describe_active()!r})"
        )
        try:
            eas._sendinput_click(sx, sy)
        except Exception as exc:
            return False, f"OS click raised: {exc}"
        if _wait_for_focus(driver, target_el, timeout=0.18):
            return True, f"OS mouse click; active={_describe_active()!r}"
    return False, (
        f"OS mouse click did not focus target; active is {_describe_active()!r}"
    )


# ──────────────────────────────────────────────────────────────────────────
# Action executors — eye/brain/hand "HAND" layer
# ──────────────────────────────────────────────────────────────────────────


def _wanted_option_from_desc(desc: str) -> str:
    """Extract the intended radio/checkbox OPTION from Gemini's target_desc.

    e.g. "Yes radio button for Bachelor's Degree" -> "yes". Lets a refused
    click (Gemini aimed at the question label, not the control) snap to the
    right option by intent, not pixel.
    """
    d = (desc or "").lower()
    # EEO/self-id option phrases first — descs like "Race Decline to
    # self-identify radio button" carry no yes/no and no quotes (live
    # 2026-06-12: wrong race radio clicked because intent was empty).
    for phrase in (
        "decline to self-identify",
        "decline to self identify",
        "i don't wish to answer",
        "i do not wish to answer",
        "i do not want to answer",
        "i don't want to answer",
        "do not want to answer",
        "prefer not to say",
        "prefer not to answer",
        "decline to answer",
        "decline to state",
    ):
        if phrase in d:
            return phrase
    m = re.search(r"\b(yes|no)\b", d)
    if m:
        return m.group(1)
    m = re.search(r"[\"'‘“]([^\"'’”]{1,40})[\"'’”]", desc or "")
    if m:
        return m.group(1).strip().lower()
    return ""


def _find_option_click_target(driver, vx: int, vy: int, want: str) -> dict | None:
    """Find the nearest visible radio/checkbox OPTION matching `want` to (vx,vy).

    LinkedIn radios are visually-hidden inputs whose clickable target is the
    wrapping/associated <label>; a coordinate that lands on the question text
    is 'not actionable' even though the option is right below. This resolves
    the option control by its label text + proximity so Gemini's answer is
    executed. Returns {x,y} viewport center of the clickable label, or None.
    """
    try:
        return driver.execute_script(
            r"""
            var wx = arguments[0], wy = arguments[1];
            var want = (arguments[2] || '').toLowerCase().trim();
            if (!want) return null;
            function vis(el){
                if (!el) return false;
                var r = el.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) return false;
                var s = getComputedStyle(el);
                if (s.display==='none'||s.visibility==='hidden') return false;
                if (parseFloat(s.opacity||'1') < 0.05) return false;
                return true;
            }
            var nodes = Array.from(document.querySelectorAll(
                'input[type=radio],input[type=checkbox],' +
                '[role=radio],[role=checkbox]'));
            var best = null, bestD = 1e9;
            nodes.forEach(function(n){
                var lab = null;
                if (n.id) {
                    try {
                        var sel = 'label[for="' +
                            (window.CSS && CSS.escape ? CSS.escape(n.id) : n.id) +
                            '"]';
                        lab = document.querySelector(sel);
                    } catch(e) {}
                }
                if (!lab && n.closest) lab = n.closest('label');
                var clickEl = (lab && vis(lab)) ? lab : n;
                var r = clickEl.getBoundingClientRect();
                if (r.width < 2 || r.height < 2) return;
                var txt = ((lab ? lab.textContent : '') ||
                           n.getAttribute('aria-label') || n.value ||
                           '').toLowerCase().replace(/\s+/g,' ').trim();
                if (!txt) return;
                var words = txt.split(' ');
                var match = (txt === want) ||
                    (want.length > 3 && txt.indexOf(want) >= 0) ||
                    (words.indexOf(want) >= 0);
                if (!match) return;
                var cx = r.left + r.width/2, cy = r.top + r.height/2;
                var dy = cy - wy;
                if (dy < -140 || dy > 360) return;   // option sits at/below the question
                var d = Math.abs(cx - wx) + Math.abs(dy);
                if (d < bestD) { bestD = d; best = {x: Math.round(cx),
                                                    y: Math.round(cy)}; }
            });
            return best;
        """,
            vx,
            vy,
            want,
        )
    except Exception:
        return None


# ──────────────────────────────────────────────────────────────────────────
# Dropdown / combobox option picking — single-action, no Gemini round-trip.
# User 2026-06-11: the menu options visible in a screenshot are GONE by the
# time Gemini's answer arrives (focus moves to the Gemini browser while it
# thinks, custom menus close on blur). So the driver must open + type +
# pick the option itself within ONE action.
# ──────────────────────────────────────────────────────────────────────────


def _visible_menu_options(driver) -> list[dict]:
    """Return visible open-menu options as [{x, y, text}] viewport entries."""
    try:
        return (
            driver.execute_script(r"""
            var sels = ['[role=option]', '[role=listbox] li',
                        'ul[role=listbox] > *', '[role=menuitem]',
                        '.select__option', '[data-option-index]',
                        '[id*="-option-" i]', '.autocomplete-option',
                        '[class*="menu" i] [class*="option" i]',
                        '[class*="dropdown" i] [class*="item" i]',
                        '[class*="select" i] [class*="option" i]',
                        '[class*="listbox" i] li,[class*="listbox" i] div',
                        '.rc-select__menu li,.rc-select-item',
                        '[class*="rc-select" i] [role=option]'];
            var out = [], seen = new Set();
            for (var s = 0; s < sels.length; s++) {
                var els;
                try { els = document.querySelectorAll(sels[s]); }
                catch (e) { continue; }
                for (var i = 0; i < els.length; i++) {
                    var el = els[i];
                    if (seen.has(el)) continue;
                    seen.add(el);
                    var r = el.getBoundingClientRect();
                    if (r.width < 20 || r.height < 10) continue;
                    if (r.bottom < 0 || r.top > (window.innerHeight || 800))
                        continue;
                    var st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden')
                        continue;
                    var t = (el.innerText || '').replace(/\s+/g, ' ').trim();
                    if (!t || t.length > 120) continue;
                    out.push({x: Math.round(r.left + r.width / 2),
                              y: Math.round(r.top +
                                            Math.min(r.height / 2, 22)),
                              text: t.slice(0, 80)});
                }
            }
            return out.slice(0, 60);
        """)
            or []
        )
    except Exception:
        return []


def _option_label_text(driver, vx: int, vy: int) -> str:
    """Accessible label text of the radio/checkbox under a viewport point."""
    try:
        return (
            driver.execute_script(
                r"""
            var el = document.elementFromPoint(arguments[0], arguments[1]);
            if (!el) return '';
            var n = el.closest && (el.closest(
                'input[type=radio],input[type=checkbox],' +
                '[role=radio],[role=checkbox],label') || el) || el;
            if ((n.tagName || '').toLowerCase() === 'label')
                return (n.textContent || '').replace(/\s+/g, ' ').trim();
            var lab = null;
            if (n.id) {
                try {
                    lab = document.querySelector('label[for="' +
                        (window.CSS && CSS.escape ? CSS.escape(n.id) : n.id) +
                        '"]');
                } catch (e) {}
            }
            if (!lab && n.closest) lab = n.closest('label');
            var txt = (lab ? lab.textContent : '') ||
                n.getAttribute('aria-label') || '';
            if (!txt && n.getAttribute('aria-labelledby')) {
                n.getAttribute('aria-labelledby').split(/\s+/).forEach(
                    function(id){
                        var r = document.getElementById(id);
                        if (r) txt += ' ' + (r.textContent || '');
                    });
            }
            return (txt || '').replace(/\s+/g, ' ').trim();
        """,
                vx,
                vy,
            )
            or ""
        )
    except Exception:
        return ""


def _score_option_match(text: str, want: str) -> int:
    """Word-overlap score — requires REAL overlap, never a stray match."""
    t = (text or "").lower().strip()
    w = (want or "").lower().strip()
    if not t or not w:
        return 0
    if t == w:
        return 100
    if t.startswith(w):
        # option text starts with wanted text — check word boundary. If the
        # character AFTER the wanted prefix is NOT a letter/digit, this is a
        # clean prefix match (e.g. "United States" in "United States of America"
        # → " " after "United States"). Score 95 near-perfect. If it IS a letter/
        # digit continuation, give 80 (e.g. "united" in "united states" is fine
        # but "united states" also matches "united states minor" → penalise).
        _next = t[len(w) : len(w) + 1] if len(t) > len(w) else ""
        if _next and not _next.isalnum():
            return 95
        return 80
    if w.startswith(t):
        return 80
    tw = set(re.findall(r"[a-z0-9]+", t))
    ww = set(re.findall(r"[a-z0-9]+", w))
    ov = len(tw & ww)
    if ov == 0:
        return 0
    return 40 + min(30, 10 * ov) - abs(len(t) - len(w)) // 10


def _pick_menu_option(driver, want: str, log, wait_s: float = 1.6) -> tuple[bool, str]:
    """Wait for the open menu to render, then OS-click the closest option."""
    deadline = time.time() + max(0.2, wait_s)
    opts: list[dict] = []
    while time.time() < deadline:
        opts = _visible_menu_options(driver)
        if opts:
            break
        time.sleep(0.08)
    if not opts:
        return False, "no dropdown options rendered"
    best, best_score = None, 0
    for o in opts:
        s = _score_option_match(o.get("text", ""), want)
        if s > best_score:
            best, best_score = o, s
    # FIRST-OPTION FALLBACK (user 2026-06-13: "when typed into the dropdown,
    # select the FIRST option by mouse — Gemini typed the correct value but
    # the select kept failing"). Typing FILTERS the menu, so the option at the
    # top of the filtered list is the intended match even when its visible
    # text doesn't word-overlap the typed value (e.g. typed "USA" → option
    # "United States"). When nothing scores high enough, click the first
    # NON-empty-state visible option instead of giving up.
    picked_via = "match"
    if best is None or best_score < 40:
        _EMPTY = (
            "no results",
            "no options",
            "no matches",
            "nothing found",
            "type to search",
            "start typing",
            "loading",
            "—",
            "select",
        )
        first = None
        for o in opts:
            _t = (o.get("text") or "").strip().lower()
            if _t and not any(_t == e or _t.startswith(e) for e in _EMPTY):
                first = o
                break
        if first is None:
            return False, (
                f"no option matched {want!r} and no selectable "
                f"first option; visible: "
                f"{[o.get('text', '')[:25] for o in opts[:6]]}"
            )
        best, picked_via = first, "first-option"
    bx, by = int(best["x"]), int(best["y"])
    try:
        eas._foreground_browser_global(driver)
        sx, sy = _calibrate_viewport_to_screen(driver, bx, by)
        log(
            f"  [dropdown] clicking {picked_via} option {best['text']!r} "
            f"(score={best_score}) at viewport({bx},{by})"
        )
        eas._sendinput_click(sx, sy)
        time.sleep(0.12)
    except Exception as exc:
        return False, f"option click raised: {exc}"
    # OS-CLICK → CDP/JS FALLBACK (user 2026-06-13: "if OS-level fails to perform
    # a web action, try CDP/JS as well — when anti-bot is NOT detected"). If the
    # menu is STILL open with the same options, the OS click missed (zoom mis-
    # calibration / focus stolen) — JS-click the option directly. Gated to
    # non-anti-bot hosts: a DOM .click() on a menu option is benign there, and
    # _CDP_INPUT_PRIMARY is True only when no anti-bot was detected.
    if _CDP_INPUT_PRIMARY and _visible_menu_options(driver):
        try:
            js_ok = driver.execute_script(
                r"""
                var x = arguments[0], y = arguments[1];
                var el = document.elementFromPoint(x, y);
                if (!el) return false;
                var opt = (el.closest && el.closest(
                    '[role=option],[role=menuitem],li,[data-option-index],'
                    + '.select__option,[class*="option" i]')) || el;
                ['pointerdown','mousedown','pointerup','mouseup','click']
                  .forEach(function(t){
                    try { opt.dispatchEvent(new MouseEvent(t,
                        {bubbles:true, cancelable:true, view:window,
                         clientX:x, clientY:y})); } catch(e){}
                  });
                return true;
            """,
                bx,
                by,
            )
            if js_ok:
                time.sleep(0.12)
                log(
                    f"  [dropdown] OS click missed (menu still open) → "
                    f"JS-clicked option {best['text']!r}"
                )
                return True, (
                    f"picked {picked_via} option {best['text']!r} (JS fallback)"
                )
        except Exception as exc:
            log(f"  [dropdown] JS option-click fallback raised: {exc}")
    return True, f"picked {picked_via} option {best['text']!r}"


def _install_click_probe(driver, target_el) -> None:
    """Arm a 5s capture-phase listener that records a click landing on (or
    inside) the target element — `_wait_for_click_result` reads the flag."""
    try:
        driver.execute_script(
            r"""
            window.__vad_target_clicked = false;
            var el = arguments[0];
            if (el) {
                var h = function(e){
                    if (e.target === el || el.contains(e.target)) {
                        window.__vad_target_clicked = true;
                    }
                };
                el.addEventListener('click', h, true);
                setTimeout(function(){
                    try { el.removeEventListener('click', h, true); }
                    catch(_){ }
                }, 5000);
            }
        """,
            target_el,
        )
    except Exception:
        pass


def _click_tier_order(
    method: object = "", strict_os: bool = False, cdp_primary: bool = True
) -> tuple:
    """Click tier order for one action. Gemini's per-action "method" hint
    ("cdp" = AX-ref style, "os" = screenshot-coordinate style) wins;
    otherwise the global policy applies. strict_os forces OS-only. The
    caller always tries every listed tier in order (auto-fallback)."""
    if browser_scoped_only():
        return ("cdp",)
    if strict_os:
        return ("os",)
    m = str(method or "").strip().lower()
    if m in ("cdp", "os"):
        return ("cdp", "os") if m == "cdp" else ("os", "cdp")
    return ("cdp", "os") if cdp_primary else ("os", "cdp")


def _execute_click(driver, action: dict, log) -> tuple[bool, str]:
    """OS-level click with read-only target verification."""
    if browser_scoped_only(driver):
        return execute_background_action(driver, {**action, "action": "click", "method": "cdp"}, {"background_only": True})
    strict_os = bool(action.get("_strict_os_actions"))
    try:
        vx, vy = int(action.get("x", -1)), int(action.get("y", -1))
    except Exception:
        return False, "click missing or invalid x,y"
    try:
        vw = driver.execute_script("return window.innerWidth;") or 0
        vh = driver.execute_script("return window.innerHeight;") or 0
    except Exception:
        vw, vh = 0, 0
    if not vw or not vh:
        # Session dying/page not ready: never fire a real OS click from
        # unverifiable coordinates (live 2026-06-12: invalid session id →
        # vw=0 → normalized coords treated as pixels).
        return False, "click refused — viewport size unreadable (page not ready)"
    if vx < 0 or vy < 0 or vx >= vw or vy >= vh:
        return False, f"click refused: ({vx},{vy}) outside viewport {vw}x{vh}"

    target_info = _element_at(driver, vx, vy)

    # Dropdown-menu option RECOVERY (user 2026-06-11, narrowed same day —
    # the first version intercepted ANY click whose desc contained
    # "option"/"dropdown", which refused legit radio clicks like "Yes
    # option" and broke OS-level execution). Now strictly a recovery path:
    # it only runs when the pixel target is NOT actionable (the click would
    # be refused anyway). If a menu IS open, snap to the matching visible
    # option by text; if the desc clearly names a dropdown-menu pick and no
    # menu is open, fail with use-type guidance instead of a bare refusal.
    if not action.get("_snapped") and not target_info.get("actionable", False):
        _desc = (action.get("target_desc") or "").strip()
        if _desc:
            _menu_opts = _visible_menu_options(driver)
            _best, _bs = None, 0
            for _o in _menu_opts:
                _s = _score_option_match(_o.get("text", ""), _desc)
                if _s > _bs:
                    _best, _bs = _o, _s
            if (
                _best is not None
                and _bs >= 40
                and (abs(_best["x"] - vx) > 4 or abs(_best["y"] - vy) > 4)
            ):
                log(
                    f"  [click] pixel missed the menu option; snapping to "
                    f"{_best['text']!r} at ({_best['x']},{_best['y']})"
                )
                action2 = dict(action)
                action2["x"], action2["y"] = _best["x"], _best["y"]
                action2["_snapped"] = True
                action2.pop("_preflight_info", None)
                return _execute_click(driver, action2, log)
            _dl = _desc.lower()
            if not _menu_opts and any(
                w in _dl
                for w in (
                    "dropdown option",
                    "menu option",
                    "from the dropdown",
                    "from the list",
                    "suggestion",
                )
            ):
                return False, (
                    f"click refused — the dropdown menu is no longer open "
                    f'(menus close while you think). Use action="type" on '
                    f"the dropdown field with the option text; the driver "
                    f"opens it, types, and clicks the matching option itself."
                )

    # Radio/checkbox recovery: Gemini frequently aims an option click at the
    # QUESTION label (not actionable) or a generic container that happens to
    # pass the guard (a tabindex'd dialog), instead of the option control
    # itself. When target_desc names an option (Yes/No/…) and the element
    # under the pixel is NOT itself an option control, snap to the nearest
    # matching option by intent + proximity so the answer gets executed.
    if not action.get("_snapped"):
        _tag = (target_info.get("tag") or "").lower()
        _role = (target_info.get("role") or "").lower()
        _itype = (target_info.get("input_type") or "").lower()
        _is_option_el = (
            _tag in ("input", "label", "option") and _itype in ("", "radio", "checkbox")
        ) or _role in ("radio", "checkbox", "option")
        if not _is_option_el:
            want = _wanted_option_from_desc(action.get("target_desc", ""))
            snap = _find_option_click_target(driver, vx, vy, want) if want else None
            if snap and (snap.get("x") != vx or snap.get("y") != vy):
                log(
                    f"  [click] ({vx},{vy}) is {_tag or '?'} "
                    f"{target_info.get('text', '')[:30]!r}, not the option "
                    f"control; snapping to {want!r} at "
                    f"({snap['x']},{snap['y']})"
                )
                action2 = dict(action)
                action2["x"], action2["y"] = snap["x"], snap["y"]
                action2["_snapped"] = True
                action2.pop("_preflight_info", None)
                return _execute_click(driver, action2, log)
        elif _itype in ("radio", "checkbox") or _role in ("radio", "checkbox"):
            # WRONG-option guard: the pixel IS a radio/checkbox, but in a
            # long option list a slightly-off Gemini coordinate lands on a
            # DIFFERENT row (live 2026-06-12: "Race Decline to self-identify"
            # clicked "Black or African American"). Verify the option's own
            # label against the intended option and snap to the matching
            # sibling — never silently click a wrong answer.
            want = _wanted_option_from_desc(action.get("target_desc", ""))
            if want:
                own_label = _option_label_text(driver, vx, vy)
                own_score = _score_option_match(own_label, want)
                if own_label and own_score < 40:
                    snap = _find_option_click_target(driver, vx, vy, want)
                    if snap and (snap.get("x") != vx or snap.get("y") != vy):
                        log(
                            f"  [click] pixel option is {own_label[:40]!r} "
                            f"but you asked for {want!r}; snapping to the "
                            f"matching option at ({snap['x']},{snap['y']})"
                        )
                        action2 = dict(action)
                        action2["x"], action2["y"] = snap["x"], snap["y"]
                        action2["_snapped"] = True
                        action2.pop("_preflight_info", None)
                        return _execute_click(driver, action2, log)
                    return False, (
                        f"click refused — the option under ({vx},{vy}) is "
                        f"{own_label[:50]!r}, not the requested {want!r}, "
                        f"and no nearby option matched. Re-check the "
                        f"option's exact y coordinate."
                    )

    if not target_info.get("actionable", False):
        _tag_lower = (target_info.get("tag") or "").lower()
        _text_lower = (target_info.get("text") or "").lower()
        _desc_lower = (action.get("target_desc") or "").lower()
        # Custom web components (tags with hyphens: ukg-button, mat-select,
        # etc.) or elements whose text/desc suggests a clickable target:
        # fall through to OS-level click instead of hard-refusing.
        _is_custom_element = "-" in _tag_lower
        _looks_clickable = any(
            w in _text_lower or w in _desc_lower
            for w in (
                "apply",
                "submit",
                "next",
                "continue",
                "sign",
                "login",
                "register",
                "create",
                "save",
                "button",
                "upload",
                "accept",
            )
        )
        if _is_custom_element or _looks_clickable:
            log(
                f"  [click] non-standard element {_tag_lower!r} at ({vx},{vy}) "
                f"text={target_info.get('text', '')[:40]!r} — "
                f"attempting OS-level click anyway"
            )
            try:
                try:
                    _pre_click_url = driver.current_url
                except Exception:
                    _pre_click_url = ""
                eas._foreground_browser_global(driver)
                sx, sy = _calibrate_viewport_to_screen(driver, vx, vy)
                eas._sendinput_click(sx, sy)
                time.sleep(0.5)
                try:
                    new_url = driver.current_url
                except Exception:
                    new_url = ""
                if new_url and new_url != _pre_click_url:
                    return True, (
                        f"OS-clicked custom element {_tag_lower!r} "
                        f"at ({vx},{vy}) — page navigated"
                    )
                # Check for any visible change (modal opened, form appeared)
                _after_info = _element_at(driver, vx, vy)
                if _after_info.get("tag") != target_info.get("tag"):
                    return True, (
                        f"OS-clicked custom element {_tag_lower!r} "
                        f"at ({vx},{vy}) — DOM changed"
                    )
                if strict_os:
                    return False, (
                        f"OS click on custom element {_tag_lower!r} at "
                        f"({vx},{vy}) did not produce a verifiable page change; "
                        "fresh screenshot retry required"
                    )
                # CDP fallback for custom elements
                try:
                    _target = _target_at(driver, vx, vy)
                    if _target is not None:
                        driver.execute_script("arguments[0].click();", _target)
                        time.sleep(0.5)
                        try:
                            new_url2 = driver.current_url
                        except Exception:
                            new_url2 = ""
                        if new_url2 and new_url2 != new_url:
                            return True, (
                                f"JS-clicked custom element "
                                f"{_tag_lower!r} at ({vx},{vy})"
                            )
                        # Try shadow DOM inner button
                        driver.execute_script(
                            """
                            var el = arguments[0];
                            if (el.shadowRoot) {
                                var btn = el.shadowRoot.querySelector(
                                    'button, a, [role="button"]');
                                if (btn) btn.click();
                            }
                        """,
                            _target,
                        )
                        time.sleep(0.5)
                        return True, (
                            f"clicked custom element {_tag_lower!r} "
                            f"at ({vx},{vy}) (shadow DOM attempted)"
                        )
                except Exception as _ce_exc:
                    log(f"  [click] CDP fallback on custom element raised: {_ce_exc}")
                return True, (
                    f"OS-clicked custom element {_tag_lower!r} "
                    f"at ({vx},{vy}) — best-effort"
                )
            except Exception as exc:
                return False, (
                    f"OS click on custom element {_tag_lower!r} raised: {exc}"
                )
        return False, (
            f"click refused at ({vx},{vy}): not actionable "
            f"{target_info.get('tag')}#{target_info.get('id')} "
            f"text={target_info.get('text', '')[:40]!r}"
        )
    # Native <select>: clicking only opens the OS popup, which CLOSES the
    # moment focus moves to the Gemini browser for the next turn — so a bare
    # click can never select anything (live run 2026-06-11: "dropdown open
    # then closes"). Redirect Gemini to the one-shot type flow.
    if (target_info.get("tag") or "").lower() == "select":
        return False, (
            "click refused — this is a native dropdown (<select>); its popup "
            "closes as soon as focus leaves the page, so clicking it open "
            'achieves nothing. Use action="type" on this dropdown with the '
            "wanted option's full text instead; the driver selects the "
            "option itself in one action."
        )
    target_el = _target_at(driver, vx, vy)
    if target_el is None:
        return False, f"click refused at ({vx},{vy}): no target element"
    ok_cursor, cursor_msg = _cursor_still_on_target(driver, target_el, vx, vy)
    if not ok_cursor and "stale" in (cursor_msg or "").lower():
        # React re-render between probe and verify — re-resolve once.
        _el2 = _target_at(driver, vx, vy)
        if _el2 is not None:
            target_el = _el2
            ok_cursor, cursor_msg = _cursor_still_on_target(driver, target_el, vx, vy)
    if not ok_cursor:
        return False, f"click refused: target check failed: {cursor_msg}"

    _install_click_probe(driver, target_el)
    try:
        pre_url = driver.current_url
    except Exception:
        pre_url = ""

    def _refresh_stale_target(px, py, cursor_msg):
        """Re-resolve the element at the same pixel after a React re-render.

        Earlier actions in a full-page batch (EEO radios) re-render the whole
        form, so the node handle fetched milliseconds ago can already be
        stale (live 2026-06-12: the final Submit click aborted stale after 4
        radio clicks). One re-resolve at the same coordinate + a fresh click
        probe keeps the batch's last action alive.
        """
        nonlocal target_el
        if "stale" not in (cursor_msg or "").lower():
            return False
        el2 = _target_at(driver, px, py)
        if el2 is None:
            return False
        target_el = el2
        _install_click_probe(driver, target_el)
        log(
            "  [click] target re-resolved after stale element "
            "(page re-rendered mid-batch)"
        )
        return True

    # ── Ordered click cascade (user 2026-06-12): Easy Apply modal =
    # CDP-first (fast, trusted events, no bot wall on logged-in LinkedIn);
    # EXTERNAL apply = OS-first (real Win32 mouse — full human event stream
    # with trajectory, nothing for behavioral anti-bot to flag) with CDP as
    # the automatic fallback when OS misses. JS click is always last.
    last_screen = (0, 0)

    def _try_cdp_click():
        """CDP tier: exact pixel, then rect-center retry. Returns the
        success tuple or None to fall through to the next tier."""
        cdp_points = [(vx, vy)]
        try:
            c = driver.execute_script(
                "var r = arguments[0].getBoundingClientRect();"
                "return [Math.round(r.left + r.width / 2),"
                "        Math.round(r.top + r.height / 2)];",
                target_el,
            )
            if c and len(c) == 2 and (int(c[0]), int(c[1])) != (vx, vy):
                # Second attempt at the element's CURRENT rect center —
                # Gemini's point can sit on the edge of a 13px radio.
                cdp_points.append((int(c[0]), int(c[1])))
        except Exception:
            pass
        for attempt, (cx_, cy_) in enumerate(cdp_points, start=1):
            ok_cursor, cursor_msg = _cursor_still_on_target(driver, target_el, cx_, cy_)
            if not ok_cursor and _refresh_stale_target(cx_, cy_, cursor_msg):
                ok_cursor, cursor_msg = _cursor_still_on_target(
                    driver, target_el, cx_, cy_
                )
            if not ok_cursor:
                log(f"  [click] CDP attempt {attempt} skipped: {cursor_msg}")
                continue
            try:
                for _ev in ("mouseMoved", "mousePressed", "mouseReleased"):
                    params = {
                        "type": _ev,
                        "x": int(cx_),
                        "y": int(cy_),
                        "button": ("left" if _ev != "mouseMoved" else "none"),
                    }
                    if _ev != "mouseMoved":
                        params["clickCount"] = 1
                    driver.execute_cdp_cmd("Input.dispatchMouseEvent", params)
            except Exception as exc:
                log(f"  [click] CDP attempt {attempt} raised: {exc}")
                break
            landed, url_changed = _wait_for_click_result(driver, pre_url)
            if landed or url_changed:
                if attempt > 1:
                    log(f"  [click] CDP click landed at element center ({cx_},{cy_})")
                return True, (
                    f"CDP-clicked viewport({cx_},{cy_}) on "
                    f"{target_info.get('tag')}#"
                    f"{target_info.get('id') or '?'}"
                )
            log(f"  [click] CDP attempt {attempt} at ({cx_},{cy_}) did not register")
        return None

    def _try_os_click():
        """OS tier: real Win32 SendInput at calibrated screen pixels.
        Returns a (False, msg) HARD abort when the pixel is verifiably off
        target (CDP at the same pixel would hit the same wrong element),
        the success tuple, or None to fall through."""
        nonlocal vx, vy, last_screen
        # When the DOM is OPAQUE at the pixel (cross-origin iframe / shadow DOM),
        # the cursor hit-test can't confirm the element — but a real OS click at
        # the pixel still lands exactly where Gemini pointed, and the next
        # screenshot shows the result. Don't abort; fire the click (user
        # 2026-06-15: OS-level must work on complex pages, not be gated by DOM).
        _blind_click = _dom_opaque_tag((target_info.get("tag") or "").lower())
        for attempt in range(1, 3):
            if attempt == 2 and not _blind_click:
                try:
                    c = driver.execute_script(
                        "var r = arguments[0].getBoundingClientRect();"
                        "return [Math.round(r.left + r.width / 2),"
                        "        Math.round(r.top + r.height / 2)];",
                        target_el,
                    )
                    if c and len(c) == 2 and (int(c[0]), int(c[1])) != (vx, vy):
                        log(
                            f"  [click] OS attempt 2 snaps to element center "
                            f"({int(c[0])},{int(c[1])})"
                        )
                        vx, vy = int(c[0]), int(c[1])
                except Exception:
                    pass
            if not _blind_click:
                ok_cursor, cursor_msg = _cursor_still_on_target(
                    driver, target_el, vx, vy
                )
                if not ok_cursor and _refresh_stale_target(vx, vy, cursor_msg):
                    ok_cursor, cursor_msg = _cursor_still_on_target(
                        driver, target_el, vx, vy
                    )
                if not ok_cursor:
                    return False, f"click aborted before OS input: {cursor_msg}"
            elif attempt == 1:
                log(
                    f"  [click] DOM opaque at ({vx},{vy}) "
                    f"(tag={(target_info.get('tag') or 'none')!r}) — firing OS "
                    f"click at the pixel without DOM hit-test gate"
                )
            eas._foreground_browser_global(driver)
            sx, sy = _calibrate_viewport_to_screen(driver, vx, vy)
            last_screen = (sx, sy)
            if not _blind_click:
                ok_cursor, cursor_msg = _cursor_still_on_target(
                    driver, target_el, vx, vy
                )
                if not ok_cursor:
                    return False, f"click aborted before OS input: {cursor_msg}"
            log(
                f"  [click] OS mouse attempt {attempt}: "
                f"viewport({vx},{vy}) -> screen({sx},{sy})"
            )
            # For DOM-opaque targets, snapshot the widget region BEFORE the
            # click so we can confirm a state change visually (no DOM/url
            # signal will be available for an in-iframe checkbox/radio/button).
            _before_blind = (
                _capture_region_b64(driver, vx, vy, 84, 40) if _blind_click else ""
            )
            try:
                eas._sendinput_click(sx, sy)
            except Exception as exc:
                # SendInput machinery broken → let the CDP/JS tiers try.
                log(f"  [click] OS click raised ({exc}); falling through")
                return None
            landed, url_changed = _wait_for_click_result(driver, pre_url)
            if landed or url_changed:
                return True, (
                    f"OS-clicked viewport({vx},{vy}) -> "
                    f"screen({sx},{sy}) on "
                    f"{target_info.get('tag')}#"
                    f"{target_info.get('id') or '?'}"
                )
            if _blind_click:
                # Origin-independent verification for non-text actions: did the
                # widget's pixels change (tick appeared / radio filled / menu
                # opened)? Page screenshots exclude the OS cursor, so the diff
                # is clean (user 2026-06-15).
                time.sleep(0.28)
                _after_blind = _capture_region_b64(driver, vx, vy, 84, 40)
                frac = _region_diff_fraction(_before_blind, _after_blind)
                if frac is None:
                    return True, (
                        f"OS-clicked opaque target ({vx},{vy}); visual "
                        f"diff unavailable — best-effort"
                    )
                if frac >= _CLICK_REGION_CHANGE_MIN_FRAC:
                    return True, (
                        f"OS-clicked opaque target ({vx},{vy}); region "
                        f"changed {frac:.1%} (visually verified)"
                    )
                log(
                    f"  [click] opaque target: region unchanged ({frac:.1%}) "
                    f"after OS click; retrying"
                )
            log("  [click] OS click did not register; retrying with OS mouse")
        return None

    _tier_fns = {"cdp": _try_cdp_click, "os": _try_os_click}
    tiers = tuple(
        _tier_fns[t]
        for t in _click_tier_order(action.get("method"), strict_os, _CDP_INPUT_PRIMARY)
    )
    for _tier in tiers:
        result = _tier()
        if result is not None:
            return result

    if strict_os:
        return False, (
            f"OS click did not register on target at ({vx},{vy}); fresh screenshot retry required"
        )

    # ── JS last resort: target was verified actionable + still under
    # (vx,vy), so a browser-internal click is safe.
    try:
        driver.execute_script("arguments[0].click();", target_el)
        landed, url_changed = _wait_for_click_result(driver, pre_url)
        if landed or url_changed:
            log("  [click] JS fallback click landed")
            return True, (
                f"clicked via JS fallback on "
                f"{target_info.get('tag')}#"
                f"{target_info.get('id') or '?'} after CDP+OS miss"
            )
    except Exception as exc:
        log(f"  [click] JS fallback raised: {exc}")
    return False, (
        f"click did not register on target at ({vx},{vy}) — "
        f"OS attempts at screen{last_screen}, CDP, then JS "
        f"fallback all failed"
    )


def _value_already_matches(cur: str, intended: str) -> bool:
    """True when a field's current value already equals the intended text.

    Digit-normalized comparison for phone-like values (≥7 digits) so
    '' counts as '' with/without country code.
    """
    cur = (cur or "").strip()
    intended = (intended or "").strip()
    if not cur or not intended:
        return False
    if cur == intended:
        return True
    cur_d = re.sub(r"\D", "", cur)
    int_d = re.sub(r"\D", "", intended)
    if (
        len(cur_d) >= 7
        and len(int_d) >= 7
        and (cur_d == int_d or int_d.endswith(cur_d) or cur_d.endswith(int_d))
    ):
        return True
    return False


def _execute_paste(driver, action: dict, log) -> tuple[bool, str]:
    """OS-level: click to focus, then clipboard paste. Pre-action verifies
    the click landed on an input/textarea/contenteditable; aborts if not.

    STRICT mode (user 2026-06-08): the pre-check now REQUIRES the element
    at (x,y) to be a genuine text-input element. Previously the check was
    'is text field OR has any text', which let coords like (50, 5) — page
    body margin — pass because the BODY has text. That caused a stray OS
    click into the browser chrome / URL bar before any verification.
    """
    if browser_scoped_only(driver):
        return execute_background_action(driver, {**action, "action": "paste", "method": "cdp"}, {"background_only": True})
    strict_os = bool(action.get("_strict_os_actions"))
    try:
        vx, vy = int(action.get("x", -1)), int(action.get("y", -1))
    except Exception:
        return False, "paste missing or invalid x,y"
    value = str(action.get("text", "") or "")
    if not value:
        return False, "paste action with empty text"
    # Refuse coords outside the current viewport BEFORE any DOM hit-test.
    try:
        vw = driver.execute_script("return window.innerWidth;") or 0
        vh = driver.execute_script("return window.innerHeight;") or 0
        if vx < 0 or vy < 0 or vx >= vw or vh and vy >= vh:
            return False, (f"paste refused — ({vx},{vy}) outside viewport {vw}x{vh}")
    except Exception:
        pass
    target_el = _target_at(driver, vx, vy)
    if target_el is None:
        return False, f"paste refused at ({vx},{vy}) — no target element"
    target_el = _resolve_fill_target(driver, target_el) or target_el
    target_info = _element_at(driver, vx, vy)
    tag = (target_info.get("tag") or "").lower()
    inp_t = (target_info.get("input_type") or "").lower()
    role = (target_info.get("role") or "").lower()
    is_contenteditable = bool(
        driver.execute_script(
            "return arguments[0] && arguments[0].isContentEditable === true;", target_el
        )
    )
    # ONLY accept real text-input elements. We deliberately do NOT fall back
    # to "has any textContent" — body / heading have text but aren't fillable.
    NON_TEXT_INPUT_TYPES = {
        "button",
        "submit",
        "reset",
        "checkbox",
        "radio",
        "file",
        "image",
        "color",
        "range",
        "hidden",
    }
    is_text_input = (
        (tag == "input" and inp_t not in NON_TEXT_INPUT_TYPES)
        or tag == "textarea"
        or role in ("textbox", "combobox", "searchbox")
        or is_contenteditable
    )
    if not is_text_input:
        # DOM can't see inside a cross-origin iframe / shadow DOM — it returns
        # the <iframe> here, never the input. Don't block OS-level for that;
        # fire the real OS paste and verify VISUALLY (user 2026-06-15).
        if _dom_opaque_tag(tag):
            log(
                f"  [paste] DOM opaque at ({vx},{vy}) (tag={tag or 'none'!r}) — "
                f"OS-level paste with visual (OCR) verification"
            )
            return _os_blind_input(driver, action, vx, vy, value, "paste", log)
        return False, (
            f"paste refused at ({vx},{vy}) — not a text field: "
            f"{tag}#{target_info.get('id')} type={inp_t!r} "
            f"role={role!r} contenteditable={is_contenteditable}"
        )
    # Password fields reject programmatic PASTE (many strip clipboard input as
    # a security measure — live 2026-06-12 Workday: paste refused, then Gemini
    # burned turns retrying). Instead of failing the action, auto-fall-back to
    # TYPING the value into the password field (OS keyboard) — same value, the
    # method that actually works — so the apply doesn't stall on a wasted turn.
    if inp_t == "password" and not action.get("allow_password"):
        log(
            f"  [paste] password field at ({vx},{vy}) — pasting is rejected by "
            f"password inputs; typing the value instead"
        )
        return _execute_type(driver, action, log)
    # Idempotent success: a resume-parse autofill (Ashby etc.) may have
    # filled this field between capture and execution, and its toast can
    # swallow the focus click. When the value is already what we'd paste,
    # don't fail — and don't disturb the field (live 2026-06-12: phone was
    # pre-filled '', focus-fail killed the remaining 8 actions).
    try:
        cur_val = (
            driver.execute_script(
                "var el = arguments[0];"
                "if (el && el.isContentEditable) return el.innerText || '';"
                "return (el && 'value' in el) ? (el.value || '') : '';",
                target_el,
            )
            or ""
        )
    except Exception:
        cur_val = ""
    if _value_already_matches(cur_val, value):
        return True, (
            f"paste skipped — field already holds the intended "
            f"value {cur_val[:40]!r} (autofill)"
        )

    # ── Ordered paste cascade (user 2026-06-12): Easy Apply modal =
    # CDP-first (trusted focus click + Input.insertText — fires beforeinput/
    # input like real typing so React accepts it, no OS foreground needed);
    # EXTERNAL apply = OS-first (real mouse focus click + real Ctrl+V — full
    # human event stream for behavioral anti-bot) with the CDP tier as the
    # automatic fallback when the OS flow fails. The same focus-on-target
    # and landed-value verifications gate every tier.
    def _try_cdp_paste():
        """CDP tier: trusted focus click, select-all pre-clear, insertText.
        Returns the success tuple or None to fall through."""
        try:
            for _ev in ("mouseMoved", "mousePressed", "mouseReleased"):
                params = {
                    "type": _ev,
                    "x": int(vx),
                    "y": int(vy),
                    "button": "left" if _ev != "mouseMoved" else "none",
                }
                if _ev != "mouseMoved":
                    params["clickCount"] = 1
                driver.execute_cdp_cmd("Input.dispatchMouseEvent", params)
            ok_focus_c, focus_msg_c = _focus_still_on_target(driver, target_el)
            if ok_focus_c:
                # Select existing content so insertText REPLACES instead of
                # appending (pre-filled wrong values must be overwritten).
                driver.execute_script(
                    "var el = arguments[0];"
                    "if (el.select) { el.select(); }"
                    "else if (el.isContentEditable) {"
                    "  var r = document.createRange();"
                    "  r.selectNodeContents(el);"
                    "  var s = window.getSelection(); s.removeAllRanges();"
                    "  s.addRange(r);"
                    "}",
                    target_el,
                )
                driver.execute_cdp_cmd("Input.insertText", {"text": value})
                landed_c = _wait_for_value(driver, target_el, value)
                if _value_matches(landed_c, value):
                    return True, (
                        f"CDP-pasted at ({vx},{vy}); landed={landed_c[:60]!r}"
                    )
                log(f"  [paste] CDP insertText did not land (got {landed_c!r})")
            else:
                log(f"  [paste] CDP focus click missed target ({focus_msg_c})")
        except Exception as exc:
            log(f"  [paste] CDP paste tier raised: {exc}")
        return None

    cdp_paste_done = False
    if _CDP_INPUT_PRIMARY and not strict_os:
        cdp_paste_done = True
        _cdp_r = _try_cdp_paste()
        if _cdp_r is not None:
            return _cdp_r
        log("  [paste] CDP tier missed; falling back to OS paste")

    def _cdp_fallback_or(fail_msg):
        """On an OS-flow failure: try the CDP tier once (when it hasn't run
        yet — external OS-first mode), else return the failure."""
        nonlocal cdp_paste_done
        if strict_os:
            return False, f"{fail_msg}; fresh screenshot retry required"
        if not cdp_paste_done:
            cdp_paste_done = True
            log("  [paste] OS flow failed; trying CDP fallback")
            _r = _try_cdp_paste()
            if _r is not None:
                return _r
        return False, fail_msg

    # ─────────────────────────────────────────────────────────────────────
    # OS tier — user-mandated two-step flow (user 2026-06-08):
    #   STEP 1: CLICK on the field's (x,y) to give it focus
    #   STEP 2: Once focus is on THE INTENDED field, paste/type the value
    # No silent fallback to JS-set on the wrong element — refuse instead.
    # ─────────────────────────────────────────────────────────────────────
    ok, focus_msg = _click_to_focus(driver, target_el, vx, vy, log, label="paste")
    if not ok:
        return _cdp_fallback_or(f"paste aborted — focus step failed: {focus_msg}")
    log(f"  [paste] STEP 1 OK — focus is on target ({focus_msg})")

    # STEP 2 — paste the value. Try clipboard Ctrl+V first; fall back to
    # per-char SendInput if clipboard paste didn't land (some payment
    # fields block paste).
    ok_focus, focus_msg = _focus_still_on_target(driver, target_el)
    if not ok_focus:
        return _cdp_fallback_or(
            f"paste aborted before clipboard input — focus moved "
            f"off target: {focus_msg}"
        )
    # Re-assert the JOB browser as the OS foreground window IMMEDIATELY
    # before the keystroke burst — anything else foreground here means the
    # paste lands in the wrong app (2026-06-11: it landed in Gemini).
    eas._foreground_browser_global(driver)
    guard_installed = _install_input_guard(driver, target_el)
    try:
        _send_os_clear_field()
        eas._sendinput_paste(value)
    except Exception as exc:
        log(f"  [paste] OS paste raised: {exc}")
    finally:
        guard_blocked = _finish_input_guard(driver) if guard_installed else False
    if guard_blocked:
        return _cdp_fallback_or("paste blocked because focus moved off pinned target")
    landed = _wait_for_value(driver, target_el, value)
    if not _value_matches(landed, value):
        log(f"  [paste] clipboard did not land (got {landed!r}); keyboard retry")
        ok_focus, focus_msg = _focus_still_on_target(driver, target_el)
        if not ok_focus:
            return _cdp_fallback_or(
                f"paste retry aborted — focus moved off target: {focus_msg}"
            )
        eas._foreground_browser_global(driver)
        try:
            guard_installed = _install_input_guard(driver, target_el)
            _send_os_clear_field()
            eas._sendinput_type(value)
        except Exception as exc:
            return _cdp_fallback_or(f"OS keyboard type raised: {exc}")
        finally:
            guard_blocked = _finish_input_guard(driver) if guard_installed else False
        if guard_blocked:
            return _cdp_fallback_or(
                "paste retry blocked because focus moved off target"
            )
        landed = _wait_for_value(driver, target_el, value)
    if not landed:
        return _cdp_fallback_or(
            "paste landed empty (value did not show in active element)"
        )
    return True, f"pasted at ({vx},{vy}); landed={landed[:60]!r}"


def _collect_workday_dropdown_options(driver, log=print) -> list[str]:
    """Collect visible options from an open Workday popup/listbox."""
    try:
        opts = (
            driver.execute_script(r"""
            var out = [];
            // Workday uses [role=listbox] > [role=option] or ul > li
            var boxes = document.querySelectorAll(
                '[role="listbox"], [role="menu"], ul[id*="listbox"], '
                + 'ul.css-1baxm83, div[data-automation-id="promptOption"]');
            for (var b = 0; b < boxes.length; b++) {
                var items = boxes[b].querySelectorAll(
                    '[role="option"], [role="menuitem"], li, '
                    + 'div[data-automation-id="promptOption"]');
                for (var i = 0; i < items.length && out.length < 20; i++) {
                    var t = (items[i].textContent || '').trim();
                    if (t && t.length < 120) out.push(t);
                }
            }
            if (!out.length) {
                // Broader fallback: any visible popup/dropdown near top z-index
                var all = document.querySelectorAll(
                    '[data-automation-id*="prompt"] li, '
                    + '[class*="promptDropdown"] li, '
                    + '[class*="dropdown"] [role="option"], '
                    + '[class*="POPUP"] [role="option"]');
                for (var i = 0; i < all.length && out.length < 20; i++) {
                    var t = (all[i].textContent || '').trim();
                    if (t && t.length < 120) out.push(t);
                }
            }
            return out;
        """)
            or []
        )
    except Exception:
        opts = []
    return opts


def _pick_workday_dropdown_option(driver, value: str, trigger_el, log=print) -> bool:
    """After a Workday dropdown button was clicked and the listbox is open,
    find the matching option and click it. Returns True on success."""
    want = value.strip().lower()
    # Poll for options to appear (async rendering)
    for _wait in range(8):
        time.sleep(0.5)
        try:
            result = (
                driver.execute_script(
                    r"""
                var want = (arguments[0] || '').trim().toLowerCase();
                var boxes = document.querySelectorAll(
                    '[role="listbox"], [role="menu"], ul[id*="listbox"], '
                    + 'div[data-automation-id="selectWidget"]');
                for (var b = 0; b < boxes.length; b++) {
                    var items = boxes[b].querySelectorAll(
                        '[role="option"], li, '
                        + 'div[data-automation-id="promptOption"]');
                    var best = null, bestScore = 9999;
                    for (var i = 0; i < items.length; i++) {
                        var t = (items[i].textContent || '').trim();
                        var tl = t.toLowerCase();
                        if (!tl) continue;
                        var score = 9000;
                        if (tl === want) score = 0;
                        else if (tl.startsWith(want) || want.startsWith(tl)) score = 1;
                        else if (tl.indexOf(want) >= 0 || want.indexOf(tl) >= 0) score = 2;
                        // Word overlap for partial matches like "Arizona"
                        else {
                            var wWords = want.split(/\s+/);
                            var tWords = tl.split(/\s+/);
                            var overlap = 0;
                            for (var w = 0; w < wWords.length; w++)
                                for (var tw = 0; tw < tWords.length; tw++)
                                    if (tWords[tw].indexOf(wWords[w]) >= 0 ||
                                        wWords[w].indexOf(tWords[tw]) >= 0)
                                        overlap++;
                            if (overlap > 0) score = 3 + (wWords.length - overlap);
                        }
                        if (score < bestScore) { bestScore = score; best = items[i]; }
                    }
                    if (best && bestScore < 9000) {
                        best.scrollIntoView({block: 'nearest'});
                        best.click();
                        return (best.textContent || '').trim();
                    }
                }
                return null;
            """,
                    value,
                )
                or None
            )
        except Exception:
            result = None
        if result:
            log(f"  [dropdown] picked option {result[:60]!r} for {value!r}")
            time.sleep(0.3)
            return True
    # No option found via JS — try typing to filter then picking
    try:
        # Look for a search input inside the popup
        search_input = driver.execute_script(r"""
            var inp = document.querySelector(
                '[role="listbox"] input, [role="menu"] input, '
                + 'input[data-automation-id*="search"], '
                + 'input[aria-label*="Search"]');
            return inp && inp.offsetParent !== null ? inp : null;
        """)
        if search_input:
            search_input.clear()
            search_input.send_keys(value)
            time.sleep(1.0)
            result = (
                driver.execute_script(
                    r"""
                var want = (arguments[0] || '').trim().toLowerCase();
                var items = document.querySelectorAll(
                    '[role="option"], div[data-automation-id="promptOption"]');
                for (var i = 0; i < items.length; i++) {
                    var t = (items[i].textContent || '').trim().toLowerCase();
                    if (t && (t.indexOf(want) >= 0 || want.indexOf(t) >= 0)) {
                        items[i].scrollIntoView({block: 'nearest'});
                        items[i].click();
                        return (items[i].textContent || '').trim();
                    }
                }
                return null;
            """,
                    value,
                )
                or None
            )
            if result:
                log(f"  [dropdown] searched + picked {result[:60]!r}")
                time.sleep(0.3)
                return True
    except Exception:
        pass
    return False


def _execute_type(driver, action: dict, log) -> tuple[bool, str]:
    """Type/select using only OS mouse focus plus OS keyboard input."""
    if browser_scoped_only(driver):
        return execute_background_action(driver, {**action, "action": "type", "method": "cdp"}, {"background_only": True})
    strict_os = bool(action.get("_strict_os_actions"))
    try:
        vx, vy = int(action.get("x", -1)), int(action.get("y", -1))
    except Exception:
        return False, "type missing or invalid x,y"
    value = str(action.get("text", "") or "")
    if not value:
        return False, "type action with empty text"
    try:
        vw = driver.execute_script("return window.innerWidth;") or 0
        vh = driver.execute_script("return window.innerHeight;") or 0
        if vx < 0 or vy < 0 or vx >= vw or vh and vy >= vh:
            return False, f"type refused: ({vx},{vy}) outside viewport {vw}x{vh}"
    except Exception:
        pass

    target_el = _target_at(driver, vx, vy)
    if target_el is None:
        return False, f"type refused at ({vx},{vy}): no target element"
    target_el = _resolve_fill_target(driver, target_el) or target_el
    meta = _fill_target_meta(driver, target_el)
    tag = (meta.get("tag") or "").lower()
    inp_t = (meta.get("input_type") or "").lower()
    role = (meta.get("role") or "").lower()
    is_contenteditable = bool(meta.get("contenteditable"))
    non_text = {
        "button",
        "submit",
        "reset",
        "checkbox",
        "radio",
        "file",
        "image",
        "color",
        "range",
        "hidden",
    }
    is_text_input = (
        (tag == "input" and inp_t not in non_text)
        or tag == "textarea"
        or role in ("textbox", "combobox", "searchbox")
        or is_contenteditable
    )
    is_select = tag == "select" or role in ("listbox", "combobox")
    # Custom (non-native) dropdown/typeahead: handle open + type + option
    # click locally in THIS action — menu options do not survive a Gemini
    # round-trip (user 2026-06-11).
    is_combobox = tag != "select" and (
        role in ("combobox", "listbox")
        or (meta.get("haspopup") or "") in ("listbox", "menu", "true")
        or (meta.get("aauto") or "") in ("list", "both")
        or bool(meta.get("in_combobox_wrap"))
    )
    if not is_text_input and not is_select:
        fallback = _find_fill_target_by_desc(driver, action.get("target_desc", ""))
        if fallback and fallback.get("el") is not None:
            try:
                target_el = fallback["el"]
                vx, vy = int(fallback["x"]), int(fallback["y"])
                meta = _fill_target_meta(driver, target_el)
                tag = (meta.get("tag") or "").lower()
                inp_t = (meta.get("input_type") or "").lower()
                role = (meta.get("role") or "").lower()
                is_contenteditable = bool(meta.get("contenteditable"))
                is_text_input = (
                    (tag == "input" and inp_t not in non_text)
                    or tag == "textarea"
                    or role in ("textbox", "combobox", "searchbox")
                    or is_contenteditable
                )
                is_select = tag == "select" or role in ("listbox", "combobox")
                is_combobox = tag != "select" and (
                    role in ("combobox", "listbox")
                    or (meta.get("haspopup") or "") in ("listbox", "menu", "true")
                    or (meta.get("aauto") or "") in ("list", "both")
                    or bool(meta.get("in_combobox_wrap"))
                )
                log(
                    f"  [type] coordinate hit non-fillable {tag or '?'}; "
                    f"recovered target by label/description at ({vx},{vy}) "
                    f"score={fallback.get('score')} text={fallback.get('text', '')[:60]!r}"
                )
            except Exception:
                pass
        if not is_text_input and not is_select:
            # Workday-style custom dropdown: a <button> that opens a popup
            # listbox when clicked. Click it, wait for the listbox, then pick
            # the matching option programmatically.
            _is_dropdown_button = tag == "button" and (
                (meta.get("haspopup") or "") in ("listbox", "menu", "true", "dialog")
                or "select" in (meta.get("text") or "").lower()
                or "select one" in (meta.get("text") or "").lower()
            )
            if _is_dropdown_button:
                log(
                    f"  [dropdown] Workday-style dropdown button at ({vx},{vy})"
                    f" — click to open, then select {value!r}"
                )
                try:
                    eas._foreground_browser_global(driver)
                    sx, sy = _calibrate_viewport_to_screen(driver, vx, vy)
                    eas._sendinput_click(sx, sy)
                    time.sleep(0.5)
                except Exception as exc:
                    return False, f"dropdown button click raised: {exc}"
                if strict_os:
                    _send_os_key("home")
                    eas._sendinput_type(value)
                    _send_os_key("enter")
                    time.sleep(0.3)
                    landed = _wait_for_value(driver, target_el, value, timeout=0.5)
                    if _value_matches(landed, value):
                        return True, f"OS keyboard selected {landed[:60]!r}"
                    return False, (
                        f"OS keyboard could not select {value!r}; use action=select"
                    )
                picked = _pick_workday_dropdown_option(driver, value, target_el, log)
                if picked:
                    return True, f"dropdown selected {value!r} via click-open+pick"
                # Fallback: collect visible options and report back to Gemini
                avail = _collect_workday_dropdown_options(driver, log)
                if avail:
                    return False, (
                        f"dropdown opened but no option matching "
                        f"{value!r}; visible options: {avail[:12]}"
                    )
                return False, (
                    f"dropdown button clicked but no listbox/options "
                    f"appeared for {value!r}"
                )
            # Cross-origin iframe / shadow DOM: the DOM only sees the opaque
            # container, not the field inside. Fire OS-level type + verify
            # visually instead of blocking (user 2026-06-15).
            if _dom_opaque_tag(tag):
                log(
                    f"  [type] DOM opaque at ({vx},{vy}) (tag={tag or 'none'!r}) "
                    f"— OS-level type with visual (OCR) verification"
                )
                return _os_blind_input(driver, action, vx, vy, value, "type", log)
            return False, (
                f"type refused at ({vx},{vy}): not fillable "
                f"{tag}#{meta.get('id') or ''} type={inp_t!r} "
                f"role={role!r}"
            )

    ok, focus_msg = _click_to_focus(
        driver, target_el, vx, vy, log, label="select" if is_select else "type"
    )
    if not ok:
        return False, f"type aborted: focus step failed: {focus_msg}"
    if is_select and tag == "select":
        try:
            option_plan = (
                driver.execute_script(
                    r"""
                var el = arguments[0];
                var want = (arguments[1] || '').toString().trim().toLowerCase();
                if (!el || el.tagName !== 'SELECT') return null;
                var best = null, bestIndex = -1, bestScore = 9999;
                for (var i = 0; i < el.options.length; i++) {
                    var o = el.options[i];
                    var txt = (o.text || '').trim();
                    var val = (o.value || '').trim();
                    var hay = (txt + ' ' + val).trim().toLowerCase();
                    if (!hay) continue;
                    var score = 9000;
                    if (txt.toLowerCase() === want || val.toLowerCase() === want) score = 0;
                    else if (txt.toLowerCase().startsWith(want) ||
                             val.toLowerCase().startsWith(want)) score = 1;
                    else if (hay.indexOf(want) >= 0) score = 2;
                    else if (want.indexOf(txt.toLowerCase()) >= 0 && txt) score = 3;
                    if (score < bestScore) {
                        bestScore = score; best = {text: txt, value: val}; bestIndex = i;
                    }
                }
                if (!best || bestScore >= 9000) {
                    // SEMANTIC POLARITY FALLBACK (user 2026-06-12: Gemini
                    // answered 'Yes' but the only option was 'I understand' →
                    // hard-failed). An affirmative answer (Yes / I agree /
                    // I understand / Accept / Confirm / True) should pick the
                    // agreement option even when the literal word differs; a
                    // negative answer the decline / No option.
                    var AFF = ['yes','agree','understand','declare','accept',
                               'acknowledge','confirm','true','consent','sure',
                               'okay','of course'];
                    var NEG = ['no','disagree','decline','false','deny',
                               'do not','dont',"don't"];
                    function isPlaceholder(t, v){
                        var s=(t||'').toLowerCase();
                        return !s || s.indexOf('select an option')>=0
                            || s.indexOf('please select')>=0 || s==='select'
                            || s==='choose' || (v==='' && s.indexOf('select')>=0);
                    }
                    function pol(s){
                        s=(s||'').toLowerCase();
                        for (var k=0;k<NEG.length;k++){ if (s.indexOf(NEG[k])>=0) return -1; }
                        for (var k=0;k<AFF.length;k++){ if (s.indexOf(AFF[k])>=0) return 1; }
                        return 0;
                    }
                    // exact-word yes/no take precedence for want polarity
                    var wantPol = (want==='yes'||want==='y')?1
                                : (want==='no'||want==='n')?-1 : pol(want);
                    if (wantPol !== 0) {
                        var reals = [];
                        for (var i = 0; i < el.options.length; i++) {
                            var o = el.options[i];
                            var txt = (o.text || '').trim();
                            var val = (o.value || '').trim();
                            if (isPlaceholder(txt, val)) continue;
                            reals.push({index:i, text:txt, value:val,
                                        pol:pol(txt+' '+val)});
                        }
                        for (var r=0;r<reals.length;r++){
                            if (reals[r].pol === wantPol)
                                return {index:reals[r].index, text:reals[r].text,
                                        value:reals[r].value,
                                        current: el.selectedIndex||0};
                        }
                        // Affirmative want + a single real (agreement) option:
                        // pick it ('I agree to terms' style fields).
                        if (wantPol === 1 && reals.length === 1)
                            return {index:reals[0].index, text:reals[0].text,
                                    value:reals[0].value,
                                    current: el.selectedIndex||0};
                    }
                    return null;
                }
                return {
                    index: bestIndex, text: best.text, value: best.value,
                    current: el.selectedIndex || 0
                };
            """,
                    target_el,
                    value,
                )
                or {}
            )
        except Exception:
            option_plan = {}
        if not option_plan:
            # No option resembles the wanted text — typing is pointless.
            # Report the real options so Gemini re-issues with an exact one.
            try:
                opts = (
                    driver.execute_script(
                        "var el = arguments[0]; var out = [];"
                        "for (var i = 0; i < el.options.length && i < 12; i++)"
                        "    out.push((el.options[i].text || '').trim());"
                        "return out;",
                        target_el,
                    )
                    or []
                )
            except Exception:
                opts = []
            return False, (f"select has no option matching {value!r}; options: {opts}")
        option_text = str(option_plan.get("text") or value)
        option_index = int(option_plan.get("index") or 0)
        # EASY APPLY = CDP/JS FIRST, OS FALLBACK (user 2026-06-12: "for easy
        # apply first try cdp/js, if not work then os level as fallback").
        # LinkedIn modal dropdowns are real <select> elements, so the JS
        # value-setter is the fast, reliable PRIMARY here — set selectedIndex +
        # dispatch input/change, verify, and only fall through to the OS
        # keyboard cascade below if it doesn't take. External apply keeps OS
        # keystrokes first (set via _CDP_INPUT_PRIMARY=False) for anti-bot
        # trajectory realism, with this same JS as its LAST-resort fallback.
        if _CDP_INPUT_PRIMARY and not strict_os:
            try:
                landed = (
                    driver.execute_script(
                        """
                    var el = arguments[0], idx = arguments[1];
                    if (!el || el.tagName !== 'SELECT') return '';
                    el.selectedIndex = idx;
                    var proto = window.HTMLSelectElement.prototype;
                    var d = Object.getOwnPropertyDescriptor(proto, 'value');
                    var v = el.options[idx] ? el.options[idx].value : '';
                    if (d && d.set) d.set.call(el, v); else el.value = v;
                    el.dispatchEvent(new Event('input',  {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                    var o = el.selectedOptions && el.selectedOptions[0];
                    return (o && (o.text || o.value)) || '';
                """,
                        target_el,
                        option_index,
                    )
                    or ""
                )
            except Exception:
                landed = ""
            if _value_matches(landed, option_text):
                log(f"  [select] CDP/JS-first picked {landed[:40]!r}")
                return True, f"selected {landed[:60]!r} via JS (CDP-first)"
            log("  [select] CDP/JS-first miss — falling back to OS keyboard")
        # Re-assert the JOB browser as OS foreground IMMEDIATELY before the
        # keystrokes — every other input branch got this on 2026-06-11 but
        # the select branch was missed: keystrokes went to whatever window
        # held focus, so the popup stayed on 'Please Select' (live run
        # 2026-06-11 Thornton Tomasetti, sourceType/previousWorkerData).
        eas._foreground_browser_global(driver)
        try:
            eas._sendinput_type(option_text)
            _send_os_key("enter")
        except Exception as exc:
            return False, f"OS keyboard select raised: {exc}"
        landed = _wait_for_value(driver, target_el, option_text, timeout=0.30)
        if not _value_matches(landed, option_text):
            try:
                eas._foreground_browser_global(driver)
                _send_os_hotkey("alt", "down")
                time.sleep(0.03)
                _send_os_key("home")
                if option_index > 0:
                    _send_os_key("down", presses=option_index)
                _send_os_key("enter")
            except Exception as exc:
                return False, f"OS keyboard select fallback raised: {exc}"
            landed = _wait_for_value(driver, target_el, option_text, timeout=0.35)
        if not _value_matches(landed, option_text):
            if strict_os:
                _send_os_key("esc")
                return False, (
                    f"OS keyboard could not select {option_text!r}; "
                    f"landed={landed!r}; use action=select"
                )
            # JS fallback (standing rule 2026-06-08: OS first, JS cascade is
            # the AUTOMATIC fallback — the select branch had none, so a
            # missed keystroke burst looped the same FAIL every turn).
            # Esc first: a still-open native popup would swallow the change.
            _send_os_key("esc")
            time.sleep(0.05)
            try:
                landed = (
                    driver.execute_script(
                        """
                    var el = arguments[0], idx = arguments[1];
                    if (!el || el.tagName !== 'SELECT') return '';
                    el.selectedIndex = idx;
                    var proto = window.HTMLSelectElement.prototype;
                    var d = Object.getOwnPropertyDescriptor(proto, 'value');
                    var v = el.options[idx] ? el.options[idx].value : '';
                    if (d && d.set) d.set.call(el, v); else el.value = v;
                    el.dispatchEvent(new Event('input',  {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                    var o = el.selectedOptions && el.selectedOptions[0];
                    return (o && (o.text || o.value)) || '';
                """,
                        target_el,
                        option_index,
                    )
                    or ""
                )
            except Exception as exc:
                return False, f"JS select fallback raised: {exc}"
            if _value_matches(landed, option_text):
                log(
                    f"  [select] JS fallback picked {landed[:40]!r} after "
                    f"OS keyboard miss"
                )
                return True, (
                    f"selected {landed[:60]!r} via JS fallback (OS keyboard missed)"
                )
            return False, (
                f"select did not pick {option_text!r} via OS "
                f"keyboard or JS; landed={landed!r}"
            )
        return True, f"OS keyboard selected {landed[:60]!r}"

    if is_combobox:
        # One-shot custom-dropdown flow: open menu with Alt+Down, type to
        # filter, then click the closest visible option ourselves. No second
        # Gemini turn, no race with the menu closing on blur.
        ok_focus, focus_msg = _focus_still_on_target(driver, target_el)
        if not ok_focus:
            return False, f"combobox type aborted: {focus_msg}"
        eas._foreground_browser_global(driver)
        if not strict_os:
            _clear_element_value(driver, target_el)
        guard_installed = _install_input_guard(driver, target_el)
        try:
            _send_os_clear_field()
            # Open dropdown with Alt+Down first — many custom comboboxes
            # require explicit menu opening before they accept filter input
            # (user 2026-06-27: "unable to select the dropdown").
            _send_os_hotkey("alt", "down")
            time.sleep(0.2)
            eas._sendinput_type(value)
            time.sleep(0.3)  # let the filter settle
        except Exception as exc:
            return False, f"OS combobox typing raised: {exc}"
        finally:
            guard_blocked = _finish_input_guard(driver) if guard_installed else False
        if guard_blocked:
            return False, "combobox typing blocked — focus moved off target"
        # Longer wait for menu options (3s) — slow ATS pages filter async
        ok_pick, pick_msg = _pick_menu_option(driver, value, log, wait_s=3.0)
        if ok_pick:
            landed = _wait_for_value(driver, target_el, value, timeout=0.5)
            if landed:
                return True, (
                    f"combobox: typed {value[:40]!r} and {pick_msg}"
                    f"; field shows {landed[:40]!r}"
                )
            if strict_os:
                return False, (
                    f"OS menu selection left the combobox empty for {value!r}; "
                    "use action=select"
                )
            # Picked an option but field is still empty — JS direct-set
            log(f"  [dropdown] option picked but field empty — JS direct-set")
            _js_ok = driver.execute_script(
                r"""
                var el = arguments[0], val = arguments[1];
                if (!el) return false;
                el.value = val;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            """,
                target_el,
                value,
            )
            if _js_ok:
                landed = _wait_for_value(driver, target_el, value, timeout=0.3)
                if landed:
                    return True, (
                        f"combobox: JS direct-set {value[:40]!r} "
                        f"(menu pick left field empty)"
                    )
            return True, (f"combobox: typed {value[:40]!r} and {pick_msg}")
        if "no dropdown options rendered" in pick_msg:
            if strict_os:
                landed = _wait_for_value(driver, target_el, value, timeout=0.4)
                if _value_matches(landed, value):
                    return True, f"OS keyboard typed combobox value {landed[:40]!r}"
                _send_os_key("enter")
                landed = _wait_for_value(driver, target_el, value, timeout=0.4)
                if _value_matches(landed, value):
                    return True, f"OS keyboard committed combobox value {landed[:40]!r}"
                return False, (
                    f"OS combobox action did not render an option for {value!r}; "
                    "use action=select"
                )
            # No menu ever appeared — try JS direct-set before giving up
            _js_ok = driver.execute_script(
                r"""
                var el = arguments[0], val = arguments[1];
                if (!el) return false;
                el.value = val;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            """,
                target_el,
                value,
            )
            if _js_ok:
                landed = _wait_for_value(driver, target_el, value, timeout=0.3)
                if landed:
                    return True, (
                        f"combobox: JS direct-set {value[:40]!r} (no menu appeared)"
                    )
            # Treated as plain text input with combobox ARIA
            landed = _wait_for_value(driver, target_el, value, timeout=0.4)
            if _value_matches(landed, value):
                return True, (
                    f"combobox: typed {value[:40]!r} (no menu "
                    f"appeared — kept as plain text)"
                )
            if role in ("combobox", "listbox"):
                log(f"  [dropdown] {pick_msg}; Enter-commit on role={role!r} control")
                _send_os_key("enter")
                landed = _wait_for_value(driver, target_el, value, timeout=0.4)
                if _value_matches(landed, value):
                    return True, (
                        f"combobox: typed {value[:40]!r}; Enter "
                        f"committed {landed[:40]!r}"
                    )
            return False, (
                f"combobox: typed {value[:40]!r} but {pick_msg} "
                f"and value shows {landed[:40]!r}"
            )
        if strict_os:
            return False, (
                f"OS combobox action found no matching option for {value!r}; "
                "use action=select"
            )
        # Menu rendered but nothing matched. Try JS direct-set as final
        # fallback — some comboboxes accept the typed value when the menu
        # is dismissed (click outside or Tab out).
        _js_ok = driver.execute_script(
            r"""
            var el = arguments[0], val = arguments[1];
            if (!el) return false;
            el.value = val;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            _send_os_key("escape")
            return true;
        """,
            target_el,
            value,
        )
        landed = _wait_for_value(driver, target_el, value, timeout=0.4)
        if _value_matches(landed, value):
            return True, (f"combobox: JS direct-set {value[:40]!r} (menu had no match)")
        return False, f"combobox: typed {value[:40]!r} but {pick_msg}"

    ok_focus, focus_msg = _focus_still_on_target(driver, target_el)
    if not ok_focus:
        return False, f"type aborted before keyboard input: {focus_msg}"
    eas._foreground_browser_global(driver)
    if not strict_os:
        _clear_element_value(driver, target_el)
    guard_installed = _install_input_guard(driver, target_el)
    try:
        _send_os_clear_field()
        eas._sendinput_type(value)
    except Exception as exc:
        return False, f"OS keyboard type raised: {exc}"
    finally:
        guard_blocked = _finish_input_guard(driver) if guard_installed else False
    if guard_blocked:
        return False, "type blocked because focus moved off pinned target"
    landed = _wait_for_value(driver, target_el, value)
    if not landed:
        return False, "type landed empty"
    if not _value_matches(landed, value):
        return False, f"type landed wrong value {landed!r}"
    return True, f"OS keyboard typed at ({vx},{vy}); landed={landed[:60]!r}"


def _execute_cdp_dropdown_select(driver, action: dict, log) -> tuple[bool, str]:
    """Select Gemini's exact dropdown option through Selenium/CDP JavaScript."""
    if action.get("_external_grounded"):
        target = _target_at(driver, int(action["x"]), int(action["y"]))
        return select_option(driver, target, str(action.get("text") or ""))
    value = str(
        action.get("text") or action.get("value") or action.get("option") or ""
    ).strip()
    if not value:
        return False, "dropdown select missing exact option text"
    try:
        vx, vy = int(action.get("x", -1)), int(action.get("y", -1))
    except Exception:
        return False, "dropdown select missing or invalid x,y"
    # Dropdown screenshots become stale as soon as a menu/section expands.
    # Prefer the labelled control over the raw coordinate: a wrong coordinate
    # can still land on a perfectly real section DIV and used to suppress the
    # semantic recovery completely (live ByteDance Work Authorization form).
    target = None
    semantic = _find_fill_target_by_desc(driver, action.get("target_desc", ""))
    if isinstance(semantic, dict) and semantic.get("el") is not None:
        try:
            semantic_score = int(semantic.get("score") or 0)
        except Exception:
            semantic_score = 0
        if semantic_score >= 3:
            target = semantic.get("el")
            log(
                "  [dropdown-cdp] using labelled control "
                f"(semantic score={semantic_score}) instead of screenshot coordinate"
            )
    if target is None:
        target = _target_at(driver, vx, vy)
        target = _resolve_fill_target(driver, target) if target is not None else None
    if target is None and isinstance(semantic, dict):
        target = semantic.get("el")
    if target is None:
        return False, f"dropdown target not found at ({vx},{vy})"
    try:
        result = (
            driver.execute_script(
                r"""
            var el = arguments[0], wanted = (arguments[1] || '').trim();
            function norm(s){ return (s || '').replace(/\s+/g,' ').trim().toLowerCase(); }
            var want = norm(wanted);
            if (el && el.tagName && el.tagName.toLowerCase() === 'select') {
              var matches = [];
              for (var i=0; i<el.options.length; i++) {
                var o=el.options[i], text=(o.text||'').trim(), val=(o.value||'').trim();
                var nt=norm(text), nv=norm(val), score=99;
                if (nt===want || nv===want) score=0;
                else if (nt.startsWith(want) || nv.startsWith(want)) score=1;
                else if (nt.indexOf(want)>=0 || (nt && want.indexOf(nt)>=0)) score=2;
                if (score<99) matches.push({i:i,text:text,value:val,score:score});
              }
              matches.sort(function(a,b){return a.score-b.score;});
              if (!matches.length ||
                  (matches.length>1 && matches[0].score===matches[1].score))
                return {ok:false,reason:'no unique native option match'};
              var pick=matches[0];
              el.selectedIndex=pick.i;
              el.dispatchEvent(new Event('input',{bubbles:true}));
              el.dispatchEvent(new Event('change',{bubbles:true}));
              var selected=el.options[el.selectedIndex];
              var landed=(selected && (selected.text||selected.value))||'';
              return {ok:norm(landed)===norm(pick.text||pick.value),
                      selected:landed,kind:'native'};
            }
            try { el.click(); }
            catch(e) { el.dispatchEvent(new MouseEvent('click',
              {bubbles:true,cancelable:true,view:window})); }
            return {ok:false,opened:true,kind:'custom'};
            """,
                target,
                value,
            )
            or {}
        )
    except Exception as exc:
        return False, f"CDP dropdown selection raised: {exc}"
    if result.get("ok"):
        selected = str(result.get("selected") or value)
        log(f"  [dropdown-cdp] selected {selected!r} and dispatched input/change")
        return True, f"CDP/JS selected {selected!r}"
    if not result.get("opened"):
        return False, str(result.get("reason") or "native dropdown selection failed")

    # Searchable custom comboboxes (ByteDance/Arco/Ant-style controls) often
    # virtualize thousands of options. Opening the popup is not enough: the
    # requested city may not exist in the rendered DOM until the control's
    # search input receives text. Focus that exact input and use trusted CDP
    # insertion, then select from its associated popup below.
    try:
        search_target = driver.execute_script(
            r"""
            var el=arguments[0];
            if(!el) return null;
            var tag=(el.tagName||'').toLowerCase();
            var type=(el.getAttribute && el.getAttribute('type')||'').toLowerCase();
            if(tag==='input' && (type==='search' ||
               el.getAttribute('role')==='combobox' ||
               /search/i.test(el.className||''))) return el;
            var root=el.closest && el.closest('[role=combobox], [class*="select" i]');
            return root && root.querySelector('input[type=search],input[role=combobox],input[class*="search" i]');
            """,
            target,
        )
        if search_target is not None:
            driver.execute_script(
                "arguments[0].focus(); if(arguments[0].select) arguments[0].select();",
                search_target,
            )
            driver.execute_cdp_cmd("Input.insertText", {"text": value})
            time.sleep(0.25)
    except Exception as exc:
        log(f"  [dropdown-cdp] searchable-filter step skipped: {exc}")

    deadline = time.time() + 2.5
    while time.time() < deadline:
        try:
            picked = (
                driver.execute_script(
                    r"""
                var el=arguments[0], wanted=(arguments[1]||'').trim();
                function norm(s){return (s||'').replace(/\s+/g,' ').trim().toLowerCase();}
                function vis(n){var r=n.getBoundingClientRect(),s=getComputedStyle(n);
                  return r.width>3&&r.height>3&&s.display!=='none'&&s.visibility!=='hidden';}
                var owner=el;
                while(owner && owner!==document.body &&
                      !(owner.getAttribute('role')==='combobox' ||
                        owner.hasAttribute('aria-controls') ||
                        owner.hasAttribute('aria-owns'))) owner=owner.parentElement;
                var popup=null, popupId='';
                if(owner) popupId=owner.getAttribute('aria-controls')||owner.getAttribute('aria-owns')||'';
                if(!popupId && el) popupId=el.getAttribute('aria-controls')||el.getAttribute('aria-owns')||'';
                if(popupId) popup=document.getElementById(popupId.split(/\s+/)[0]);
                var root=(popup && vis(popup)) ? popup : document;
                var want=norm(wanted), nodes=root.querySelectorAll(
                  '[role=option],[role=menuitem],li,[data-value],[class*="option" i]');
                var matches=[];
                var tr=(owner||el).getBoundingClientRect();
                for(var i=0;i<nodes.length;i++){
                  var n=nodes[i]; if(!vis(n)) continue;
                  var text=(n.innerText||n.textContent||n.getAttribute('data-value')||'').trim();
                  var nt=norm(text), score=99;
                  if(nt===want) score=0;
                  else if(nt.startsWith(want) || want.startsWith(nt)) score=1;
                  else if(nt.indexOf(want)>=0 || want.indexOf(nt)>=0) score=2;
                  if(score<99){
                    var r=n.getBoundingClientRect();
                    var dy=Math.abs((r.top+r.height/2)-(tr.top+tr.height/2));
                    matches.push({n:n,text:text,score:score,dy:dy});
                  }
                }
                matches.sort(function(a,b){return a.score-b.score || a.dy-b.dy;});
                if(!matches.length) return {ok:false,count:0};
                matches[0].n.click();
                return {ok:true,selected:matches[0].text};
                """,
                    target,
                    value,
                )
                or {}
            )
        except Exception as exc:
            return False, f"custom CDP dropdown selection raised: {exc}"
        if picked.get("ok"):
            selected = str(picked.get("selected") or value)
            log(f"  [dropdown-cdp] selected custom option {selected!r}")
            return True, f"CDP/JS selected custom option {selected!r}"
        time.sleep(0.10)
    return False, f"custom dropdown has no unique visible option matching {value!r}"


def _execute_scroll(driver, action: dict, log) -> tuple[bool, str]:
    if browser_scoped_only(driver):
        return execute_background_action(driver, {**action, "action": "scroll", "method": "cdp"}, {"background_only": True})
    direction = (action.get("scroll_direction") or "down").strip().lower()
    amount = int(action.get("scroll_amount") or 1200)
    target = (action.get("scroll_target") or "").strip().lower()
    if not target:
        try:
            if _find_modal_scroll_surface(driver).get("ok"):
                target = "modal"
        except Exception:
            target = ""
    if target == "modal":
        surf = _find_modal_scroll_surface(driver)
        if not surf.get("ok"):
            # No modal scroll surface — fall back to scrolling the PAGE instead
            # of hard-failing back to Gemini (user 2026-06-12: the modal-target
            # scroll failed twice in a row while a plain page scroll worked, so
            # the model wasted two turns rediscovering that). Demote to page.
            log(
                "  [scroll] no modal scroll surface found — falling back to page scroll"
            )
            target = "page"
        else:
            try:
                sx, sy = _calibrate_viewport_to_screen(
                    driver, int(surf.get("x") or 0), int(surf.get("y") or 0)
                )
                eas._foreground_browser_global(driver)
                try:
                    import pyautogui

                    pyautogui.FAILSAFE = False
                    pyautogui.moveTo(sx, sy, duration=0)
                except Exception:
                    pass
                start_top = float(surf.get("top") or 0)
                for _ in range(8):
                    _send_os_wheel(direction, int(min(1200, max(300, amount))))
                    time.sleep(0.045)
                    cur = _find_modal_scroll_surface(driver)
                    cur_top = float(cur.get("top") or 0) if cur.get("ok") else start_top
                    if abs(cur_top - start_top) > 2:
                        return (
                            True,
                            f"OS modal scroll {direction}: {start_top:.1f} -> {cur_top:.1f}",
                        )
                    _send_os_key("pageup" if direction == "up" else "pagedown")
                    time.sleep(0.055)
                    cur = _find_modal_scroll_surface(driver)
                    cur_top = float(cur.get("top") or 0) if cur.get("ok") else start_top
                    if abs(cur_top - start_top) > 2:
                        return (
                            True,
                            f"OS modal Page{'Up' if direction == 'up' else 'Down'}: {start_top:.1f} -> {cur_top:.1f}",
                        )
                return False, f"OS modal scroll did not move from {start_top:.1f}"
            except Exception as exc:
                return False, f"OS modal scroll raised: {exc}"

    plan = _dynamic_scroll_plan(driver, direction, amount)
    try:
        vw = int(driver.execute_script("return window.innerWidth;") or 800)
        vh = int(driver.execute_script("return window.innerHeight;") or 600)
        sx, sy = _calibrate_viewport_to_screen(driver, vw // 2, vh // 2)
        eas._foreground_browser_global(driver)
        try:
            import pyautogui

            pyautogui.FAILSAFE = False
            pyautogui.moveTo(sx, sy, duration=0)
        except Exception:
            pass
        start_y = _read_scroll_y(driver)
        target_y = float(plan.get("target", start_y))
        max_y = float(plan.get("maxY", 0) or 0)
        if abs(target_y - start_y) < 24:
            return True, (
                f"OS dynamic scroll {direction}: already aligned "
                f"at {start_y:.1f}, target={target_y:.1f}, "
                f"next={plan.get('reason', 'viewport chunk')!r}"
            )
        key = "pagedown" if direction != "up" else "pageup"
        last_y = start_y
        for attempt in range(8):
            cur_y = _read_scroll_y(driver)
            if direction == "up":
                if cur_y <= target_y + 24 or cur_y <= 0:
                    break
                remaining = max(120, cur_y - target_y)
            else:
                if cur_y >= target_y - 24 or (max_y and cur_y >= max_y - 4):
                    break
                remaining = max(120, target_y - cur_y)
            # Scroll only what REMAINS to the target — no 900px floor, no
            # 1.25x multiplier. Overshoot past the goal element forced a
            # wasted "scroll up" turn from Gemini (user 2026-06-11).
            _send_os_wheel(direction, int(min(1600, max(120, remaining))))
            time.sleep(0.045)
            new_y = _read_scroll_y(driver)
            if abs(new_y - cur_y) < 8:
                _send_os_key(key)
                time.sleep(0.055)
                new_y = _read_scroll_y(driver)
            last_y = new_y
            if direction == "up":
                if new_y <= target_y + 24 or new_y <= 0:
                    break
            else:
                if new_y >= target_y - 24 or (max_y and new_y >= max_y - 4):
                    break
    except Exception as exc:
        return False, f"OS scroll raised: {exc}"
    final_y = _read_scroll_y(driver)
    # Overshoot correction: if we sailed >300px past the target, wheel back
    # once so Gemini never has to spend a turn undoing our scroll.
    try:
        overshoot = (final_y - target_y) if direction != "up" else (target_y - final_y)
        if overshoot > 300:
            _send_os_wheel(
                "up" if direction != "up" else "down", int(min(1600, overshoot))
            )
            time.sleep(0.06)
            final_y = _read_scroll_y(driver)
    except Exception:
        pass
    if abs(final_y - start_y) < 2:
        return False, (
            f"OS scroll did not move page from {start_y:.1f}; target={target_y:.1f}"
        )
    return True, (
        f"OS dynamic scroll {direction}: {start_y:.1f} -> "
        f"{final_y:.1f}, target={target_y:.1f}, "
        f"next={plan.get('reason', 'viewport chunk')!r}"
    )


def _type_value_via_keys(driver, action: dict, log) -> tuple[bool, str]:
    """Last-resort text entry: focus the field at (x,y), clear it, then type the
    value character-by-character via Unicode SendInput (handles ANY character).
    Used as the final tier of the paste→type→key cascade (user 2026-06-13)."""
    if browser_scoped_only(driver):
        return execute_background_action(driver, {**action, "action": "type", "method": "cdp"}, {"background_only": True})
    value = str(action.get("text", "") or "")
    if not value:
        return False, "key-type with empty text"
    try:
        vx, vy = int(action.get("x", -1)), int(action.get("y", -1))
    except Exception:
        return False, "key-type missing or invalid x,y"
    target_el = _target_at(driver, vx, vy)
    if target_el is None:
        return False, f"key-type: no target element at ({vx},{vy})"
    target_el = _resolve_fill_target(driver, target_el) or target_el
    ok, focus_msg = _click_to_focus(driver, target_el, vx, vy, log, label="key-type")
    if not ok:
        return False, f"key-type focus failed: {focus_msg}"
    eas._foreground_browser_global(driver)
    try:
        # Select-all + delete so we replace, not append.
        import ctypes

        user32 = ctypes.windll.user32
        user32.keybd_event(0x11, 0, 0, 0)  # Ctrl down
        user32.keybd_event(0x41, 0, 0, 0)  # A
        user32.keybd_event(0x41, 0, 2, 0)
        user32.keybd_event(0x11, 0, 2, 0)  # Ctrl up
        time.sleep(0.03)
        user32.keybd_event(0x2E, 0, 0, 0)  # Delete
        user32.keybd_event(0x2E, 0, 2, 0)
        time.sleep(0.03)
    except Exception:
        pass
    try:
        eas._sendinput_type(value)
        time.sleep(0.08)
    except Exception as exc:
        return False, f"key-type SendInput raised: {exc}"
    # Verify the value landed.
    try:
        cur = (
            driver.execute_script(
                "var el=arguments[0];"
                "if(el&&el.isContentEditable)return el.innerText||'';"
                "return (el&&'value' in el)?(el.value||''):'';",
                target_el,
            )
            or ""
        )
    except Exception:
        cur = ""
    if cur and (value.lower()[:8] in cur.lower() or cur.strip()):
        return True, f"typed {value!r} via key (field now {cur[:40]!r})"
    return True, f"typed {value!r} via key (unverified)"


def _execute_browser_autofill(driver, action: dict, log) -> tuple[bool, str]:
    """Accept a visible Chrome/Google autofill suggestion, CDP then OS fallback."""
    if browser_scoped_only(driver):
        return False, "Native browser autofill is unavailable in headless mode; fill the fields with browser actions"
    desc = str(action.get("target_desc") or "").lower()
    forbidden = (
        "password",
        "payment",
        "credit card",
        "demographic",
        "race",
        "gender",
        "veteran",
        "disability",
        "authorization",
        "sponsorship",
        "essay",
        "cover letter",
    )
    if any(token in desc for token in forbidden):
        return False, "browser autofill refused for sensitive/non-contact field"
    try:
        vx, vy = int(action.get("x", -1)), int(action.get("y", -1))
    except Exception:
        return False, "browser autofill missing target coordinates/ref"
    target = _target_at(driver, vx, vy)
    target = _resolve_fill_target(driver, target) if target is not None else None
    if target is None:
        return False, f"browser autofill found no input at ({vx},{vy})"
    try:
        meta = (
            driver.execute_script(
                "var e=arguments[0]; return {type:(e.type||'').toLowerCase(),"
                "autocomplete:(e.autocomplete||'').toLowerCase(),"
                "value:('value' in e ? e.value : '')||''};",
                target,
            )
            or {}
        )
    except Exception:
        meta = {}
    if str(meta.get("type") or "").lower() == "password":
        return False, "browser autofill refused for password field"
    before = str(meta.get("value") or "")
    if before.strip():
        return (
            True,
            f"browser autofill skipped; field already populated ({before[:40]!r})",
        )

    def _read_value() -> str:
        try:
            return str(
                driver.execute_script(
                    "var e=arguments[0]; return ('value' in e ? e.value : '')||'';",
                    target,
                )
                or ""
            )
        except Exception:
            return ""

    def _cdp_key(key: str, code: str, vk: int) -> None:
        driver.execute_cdp_cmd(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
        )
        driver.execute_cdp_cmd(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
        )

    try:
        for event_type in ("mouseMoved", "mousePressed", "mouseReleased"):
            params = {
                "type": event_type,
                "x": vx,
                "y": vy,
                "button": "left" if event_type != "mouseMoved" else "none",
            }
            if event_type != "mouseMoved":
                params["clickCount"] = 1
            driver.execute_cdp_cmd("Input.dispatchMouseEvent", params)
        time.sleep(0.2)
        _cdp_key("ArrowDown", "ArrowDown", 40)
        _cdp_key("Enter", "Enter", 13)
        time.sleep(0.35)
        after = _read_value()
        if after.strip() and after != before:
            return True, f"accepted browser autofill via CDP ({after[:40]!r})"
    except Exception as exc:
        log(f"  [autofill] CDP suggestion selection failed: {exc}")

    try:
        eas._foreground_browser_global(driver)
        sx, sy = _calibrate_viewport_to_screen(driver, vx, vy)
        eas._sendinput_click(sx, sy)
        time.sleep(0.2)
        _send_os_key("down")
        _send_os_key("enter")
        time.sleep(0.35)
        after = _read_value()
        if after.strip() and after != before:
            return True, f"accepted browser autofill via OS fallback ({after[:40]!r})"
    except Exception as exc:
        return False, f"browser autofill CDP and OS fallback raised: {exc}"
    return False, "browser autofill suggestion did not populate the target field"


def _execute_key(driver, action: dict, log) -> tuple[bool, str]:
    """OS-level key press. Handles modifier combos (Control+A, Ctrl+C,
    Shift+Tab, Alt+F4, etc.), named keys (tab/enter/esc/arrows/home/end/
    page-up/down/function keys) AND single printable characters.
    """
    if browser_scoped_only(driver):
        return execute_browser_key(driver, action)
    key = (action.get("key") or "").strip()
    if not key:
        key = str(action.get("text") or "").strip()
    if not key:
        return False, "key action with empty key"
    low = key.lower()
    vk_map = {
        "tab": 0x09,
        "enter": 0x0D,
        "return": 0x0D,
        "esc": 0x1B,
        "escape": 0x1B,
        "space": 0x20,
        "spacebar": 0x20,
        "down": 0x28,
        "arrowdown": 0x28,
        "up": 0x26,
        "arrowup": 0x26,
        "left": 0x25,
        "arrowleft": 0x25,
        "right": 0x27,
        "arrowright": 0x27,
        "backspace": 0x08,
        "delete": 0x2E,
        "del": 0x2E,
        "insert": 0x2D,
        "home": 0x24,
        "end": 0x23,
        "pageup": 0x21,
        "pagedown": 0x22,
        "pgup": 0x21,
        "pgdn": 0x22,
    }
    for _i in range(1, 13):
        vk_map[f"f{_i}"] = 0x70 + (_i - 1)
    _MODIFIER_VK = {
        "control": 0x11,
        "ctrl": 0x11,
        "shift": 0x10,
        "alt": 0x12,
        "option": 0x12,
        "meta": 0x5B,
        "win": 0x5B,
        "command": 0x5B,
        "cmd": 0x5B,
    }
    eas._foreground_browser_global(driver)

    # Modifier combo: "Control+A", "Ctrl+Shift+Tab", "Alt+F4", etc.
    if "+" in key:
        parts = [p.strip() for p in key.split("+") if p.strip()]
        modifiers = []
        main_key = None
        for p in parts:
            p_low = p.lower()
            if p_low in _MODIFIER_VK:
                modifiers.append(_MODIFIER_VK[p_low])
            elif p_low in vk_map:
                main_key = vk_map[p_low]
            elif len(p) == 1:
                main_key = ord(p.upper())
            else:
                return False, f"key combo unknown part: {p!r} in {key!r}"
        if main_key is None:
            return False, f"key combo has no main key: {key!r}"
        try:
            import ctypes

            user32 = ctypes.windll.user32
            for mod_vk in modifiers:
                user32.keybd_event(mod_vk, 0, 0, 0)
            time.sleep(0.02)
            user32.keybd_event(main_key, 0, 0, 0)
            time.sleep(0.04)
            user32.keybd_event(main_key, 0, 2, 0)
            time.sleep(0.02)
            for mod_vk in reversed(modifiers):
                user32.keybd_event(mod_vk, 0, 2, 0)
            time.sleep(0.06)
        except Exception as exc:
            return False, f"key combo raised: {exc}"
        return True, f"pressed combo {key}"

    vk = vk_map.get(low)
    if vk is not None:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            user32.keybd_event(vk, 0, 0, 0)
            time.sleep(0.04)
            user32.keybd_event(vk, 0, 2, 0)
            time.sleep(0.06)
        except Exception as exc:
            return False, f"key press raised: {exc}"
        return True, f"pressed {low}"
    # Not a named key → treat as literal character(s) via Unicode SendInput.
    try:
        eas._sendinput_type(key)
        time.sleep(0.05)
    except Exception as exc:
        return False, f"key type raised: {exc}"
    return True, f"typed key chars {key!r}"


# ──────────────────────────────────────────────────────────────────────────
# File upload — CDP injection first, OS-driven native dialog as fallback.
# User 2026-06-11: OS-level driver had NO upload support at all — Gemini
# improvised a click with a raw Windows path in "text" (broke JSON parsing)
# and clicking upload buttons opened a native file picker nothing could see.
# ──────────────────────────────────────────────────────────────────────────


@requires_desktop
def _find_native_file_dialog() -> int:
    """Return the hwnd of a visible native Windows file dialog, else 0.
    Chrome's file picker is a #32770 dialog with a filename edit control."""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW("#32770", None)
        seen = set()
        while hwnd and hwnd not in seen:
            seen.add(hwnd)
            if user32.IsWindowVisible(hwnd):
                if (
                    user32.FindWindowExW(hwnd, 0, "ComboBoxEx32", None)
                    or user32.FindWindowExW(hwnd, 0, "Edit", None)
                    or user32.FindWindowExW(hwnd, 0, "DUIViewWndClassName", None)
                ):
                    return int(hwnd)
            hwnd = user32.FindWindowExW(0, hwnd, "#32770", None)
        return 0
    except Exception:
        return 0


@requires_desktop
def _dismiss_native_file_dialog(log=print) -> bool:
    """Close a stray native file dialog so the driver doesn't stall."""
    hwnd = _find_native_file_dialog()
    if not hwnd:
        return False
    try:
        import ctypes

        WM_CLOSE = 0x0010
        ctypes.windll.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        time.sleep(0.3)
        log("  [upload] dismissed a stray native file-picker dialog")
        return True
    except Exception:
        return False


@requires_desktop
def _drive_native_file_dialog(path: str, log=print, timeout_s: float = 4.0) -> bool:
    """Wait for the native file dialog, paste the absolute path, press Enter.
    Returns True once the dialog closed (= file accepted)."""
    deadline = time.time() + max(0.5, timeout_s)
    hwnd = 0
    while time.time() < deadline:
        hwnd = _find_native_file_dialog()
        if hwnd:
            break
        time.sleep(0.15)
    if not hwnd:
        return False
    try:
        import ctypes

        ctypes.windll.user32.SetForegroundWindow(hwnd)
    except Exception:
        pass
    time.sleep(0.3)
    try:
        log(f"  [upload] native dialog open — pasting path + Enter")
        eas._sendinput_paste(path)
        time.sleep(0.2)
        _send_os_key("enter")
    except Exception as exc:
        log(f"  [upload] driving native dialog raised: {exc}")
        return False
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not _find_native_file_dialog():
            return True
        time.sleep(0.15)
    _dismiss_native_file_dialog(log)
    return False


def _autoclick_preferred_autofill(driver, log=print) -> str:
    """Click the best visible application-autofill shortcut through JS.

    This runs before manual field filling. It prefers saved application/profile
    data and resume parsing, then lets the normal screenshot+AX turn verify and
    correct every resulting value. Upload controls themselves are left to the
    CDP file-input path.
    """
    try:
        label = str(
            driver.execute_script(
                r"""
                var priorities = [
                  'use my last application', 'use last application',
                  'autofill my application', 'autofill application',
                  'autofill with greenhouse', 'apply with linkedin',
                  'apply with indeed', 'autofill with resume',
                  'autofill from resume', 'parse resume'
                ];
                var nodes = Array.from(document.querySelectorAll(
                  'button,a,[role="button"],input[type="button"],input[type="submit"]'));
                function visible(el) {
                  if (!el || el.disabled || el.offsetParent === null) return false;
                  var r = el.getBoundingClientRect();
                  if (r.width < 20 || r.height < 14) return false;
                  var s = getComputedStyle(el);
                  return s.display !== 'none' && s.visibility !== 'hidden' &&
                         parseFloat(s.opacity || '1') > 0.1;
                }
                for (var p = 0; p < priorities.length; p++) {
                  for (var i = 0; i < nodes.length; i++) {
                    var el = nodes[i];
                    if (!visible(el)) continue;
                    var text = (el.innerText || el.value ||
                      el.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (!text || text.length > 100 || text.indexOf(priorities[p]) < 0)
                      continue;
                    // Never click a raw file input/label: document attachment is
                    // handled by DOM.setFileInputFiles without an OS dialog.
                    if (el.matches('input[type="file"]') ||
                        (el.tagName === 'LABEL' && el.htmlFor &&
                         document.getElementById(el.htmlFor) &&
                         document.getElementById(el.htmlFor).type === 'file')) continue;
                    el.scrollIntoView({block: 'center', inline: 'nearest'});
                    el.click();
                    return text.substring(0, 100);
                  }
                }
                return '';
                """
            )
            or ""
        ).strip()
    except Exception as exc:
        log(f"[autofill] preferred shortcut scan failed: {exc}")
        return ""
    if label:
        log(f"[autofill] CDP/JS clicked preferred shortcut: {label!r}")
    return label


def _prefill_upload_documents(
    driver, upload_paths: dict | None, log, easy_apply: bool = False
) -> list[str]:
    """Deterministically upload the tailored resume / cover / transcript to any
    matching file input BEFORE the Gemini loop (user 2026-06-13: "in the
    deterministic flow add uploading of resume, cover letter and transcript").

    Walks every file input via CDP, classifies each by its attributes, and
    attaches the matching tailored doc with DOM.setFileInputFiles — the same
    backend as the per-action upload, but applied to ALL inputs in one pass so
    documents are in place before Gemini ever runs. An unclassifiable lone
    input gets the resume. Already-populated inputs (basename already attached)
    are skipped. Returns the list of kinds uploaded.
    """
    paths = upload_paths or {}
    if not paths:
        return []
    try:
        import easy_apply_driver as _ead
    except Exception:
        return []
    try:
        node_ids = _ead._cdp_find_all_file_inputs(driver) or []
    except Exception:
        node_ids = []
    if not node_ids:
        return []
    uploaded: list[str] = []
    unknown: list[int] = []

    def _attach(nid: int, kind: str, path: str) -> bool:
        if not path or not os.path.isfile(path):
            return False
        if _verify_file_attached(driver, path):
            uploaded.append(kind)  # already attached somewhere — count as done
            return True
        try:
            driver.execute_cdp_cmd(
                "DOM.setFileInputFiles", {"files": [path], "nodeId": nid}
            )
            if easy_apply:
                try:
                    _ead._select_uploaded_doc_in_picker(
                        driver, path, kind, log, max_scroll_passes=4
                    )
                except Exception:
                    pass
            time.sleep(0.3)
            uploaded.append(kind)
            log(
                f"  [prefill-upload] attached {kind}: {os.path.basename(path)} "
                f"(nodeId={nid})"
            )
            return True
        except Exception as exc:
            log(f"  [prefill-upload] CDP set failed for {kind} ({exc})")
            return False

    # Pass 1: attach to inputs we can classify by their attributes.
    for nid in node_ids:
        try:
            kind = _ead._classify_file_input_kind(_ead._cdp_describe_attrs(driver, nid))
        except Exception:
            kind = ""
        if kind == "cover letter":
            _attach(nid, kind, paths.get("cover", ""))
        elif kind == "transcript":
            _attach(nid, kind, paths.get("transcript", ""))
        elif kind == "resume":
            _attach(nid, kind, paths.get("resume", "") or paths.get("combined", ""))
        else:
            unknown.append(nid)  # generic/dropzone input — handle in pass 2

    # Pass 2: Workday/Greenhouse dropzones expose a GENERIC hidden file input
    # whose attributes don't classify — attach the RESUME there if we have not
    # placed one yet (user 2026-06-13: "ensure deterministic upload works").
    if "resume" not in uploaded:
        _resume_path = paths.get("resume", "") or paths.get("combined", "")
        for nid in unknown:
            if _attach(nid, "resume", _resume_path):
                break

    return uploaded


def _resolve_upload_kind_path(action: dict, upload_paths: dict) -> tuple[str, str]:
    """Map Gemini's requested file kind to (classifier kind, local path)."""
    raw = " ".join(
        str(action.get(k) or "") for k in ("file", "text", "target_desc")
    ).lower()
    paths = upload_paths or {}
    if "cover" in raw:
        return "cover letter", paths.get("cover", "")
    if "trans" in raw or "academic" in raw or "sstr" in raw:
        return "transcript", paths.get("transcript", "")
    if "combin" in raw or "both" in raw:
        return "resume", paths.get("combined", "") or paths.get("resume", "")
    return "resume", paths.get("resume", "") or paths.get("combined", "")


def _verify_file_attached(driver, path: str) -> bool:
    base = os.path.basename(path or "")
    if not base:
        return False
    try:
        return bool(
            driver.execute_script(
                r"""
            var base = arguments[0];
            var inputs = document.querySelectorAll("input[type=file]");
            for (var i = 0; i < inputs.length; i++) {
                var f = inputs[i].files;
                for (var j = 0; f && j < f.length; j++) {
                    if ((f[j].name || '') === base) return true;
                }
            }
            var txt = (document.body && document.body.innerText) || '';
            return txt.indexOf(base) >= 0;
        """,
                base,
            )
        )
    except Exception:
        return False


_UPLOAD_TARGET_TOKENS = (
    "file",
    "upload",
    "select",
    "drop",
    "attach",
    "browse",
    "resume",
    "autofill",
    "choose",
    "picker",
    "cv",
)


def _upload_target_plausible(info: dict) -> tuple[bool, str]:
    """True if the element at an upload point looks like a file control.

    Tier 2 clicks the OS mouse at Gemini's point — clicking a locations
    paragraph can never attach a file. Gate it: actionable elements always
    pass; non-actionable ones pass only when their text names a file
    action ("Select file", "Drop file here"). Returns (ok, reason).
    """
    if not info:
        return False, "no element found at the upload point"
    if info.get("actionable"):
        return True, "actionable control"
    text = str(info.get("text") or "").lower()
    if text and any(tok in text for tok in _UPLOAD_TARGET_TOKENS):
        return True, f"text names a file action ({text[:40]!r})"
    return False, (
        f"{info.get('tag') or '?'} (not actionable) with "
        f"text {(text[:40] if text else '∅')!r} — not a file control"
    )


def _execute_upload(
    driver,
    action: dict,
    log,
    upload_paths: dict | None = None,
    easy_apply: bool = False,
) -> tuple[bool, str]:
    """Attach a tailored document. Tier 1: CDP DOM.setFileInputFiles on the
    classified file input (modal-scoped on Easy Apply, document-wide on
    external — same backend as the SOM/deterministic uploads). Tier 2: OS
    click on the upload control + drive the native Windows dialog."""
    if browser_scoped_only(driver):
        return execute_background_action(driver, {**action, "action": "upload"}, {"background_only": True, "upload_paths": upload_paths or {}})
    kind, path = _resolve_upload_kind_path(action, upload_paths or {})
    if not path or not os.path.isfile(path):
        return False, (
            f"upload {kind}: no tailored {kind} file is available for this run"
        )
    try:
        import easy_apply_driver as _ead
    except Exception as exc:
        return False, f"upload helpers unavailable: {exc}"

    strict_os = bool(action.get("_strict_os_actions"))
    chosen_nid = None
    if strict_os:
        node_ids = []
        log("  [upload] strict visual-primary mode — using OS file dialog first")
    else:
        try:
            node_ids = _ead._cdp_find_all_file_inputs(driver) or []
        except Exception:
            node_ids = []
    if node_ids:
        unknown: list[int] = []
        for nid in node_ids:
            try:
                k = _ead._classify_file_input_kind(
                    _ead._cdp_describe_attrs(driver, nid)
                )
            except Exception:
                k = ""
            if k == kind:
                chosen_nid = nid
                break
            if k not in ("resume", "cover letter", "transcript"):
                unknown.append(nid)
        if chosen_nid is None:
            if len(node_ids) == 1:
                chosen_nid = node_ids[0]
            elif unknown and kind == "resume":
                chosen_nid = unknown[0]
    if chosen_nid is not None:
        try:
            driver.execute_cdp_cmd(
                "DOM.setFileInputFiles", {"files": [path], "nodeId": chosen_nid}
            )
            log(
                f"  [upload] CDP-attached {kind}: {os.path.basename(path)} "
                f"(nodeId={chosen_nid})"
            )
            if easy_apply:
                # LinkedIn shows a resume-library picker after upload with
                # the OLD file still selected — select the new one.
                try:
                    _ead._select_uploaded_doc_in_picker(
                        driver, path, kind, log, max_scroll_passes=4
                    )
                except Exception:
                    pass
            time.sleep(0.4)
            if _verify_file_attached(driver, path):
                return True, (
                    f"uploaded {kind} via CDP "
                    f"({os.path.basename(path)}) — verified attached"
                )
            return True, (
                f"uploaded {kind} via CDP "
                f"({os.path.basename(path)}) — set on file input"
            )
        except Exception as exc:
            log(f"  [upload] CDP set failed ({exc}); trying OS-level dialog")

    # Tier 2 — no file input in the DOM (widget materialises it on click):
    # click the upload control with the OS mouse, then drive the native
    # Windows file dialog by pasting the absolute path + Enter.
    if action.get("x") is None or action.get("y") is None:
        return False, (
            f"upload {kind}: no file input found via CDP and no "
            f"x,y for the upload control was given"
        )
    try:
        _up_info = _element_at(driver, int(action["x"]), int(action["y"]))
    except Exception:
        _up_info = {}
    _up_ok, _up_reason = _upload_target_plausible(_up_info)
    if not _up_ok:
        log(f"  [upload] refusing Tier-2 click: {_up_reason}")
        return False, (
            f"upload {kind}: target at ({action['x']},{action['y']}) is not "
            f"an upload control ({_up_reason}) — re-target the "
            f"Autofill/Select-file/Drop-zone control"
        )
    click_action = dict(action)
    click_action["action"] = "click"
    ok, msg = _execute_click(driver, click_action, log)
    if not ok:
        _dismiss_native_file_dialog(log)
        return False, f"upload {kind}: click on upload control failed: {msg}"
    if _drive_native_file_dialog(path, log=log):
        time.sleep(0.5)
        if _verify_file_attached(driver, path):
            return True, f"uploaded {kind} via OS file dialog — verified attached"
        return True, f"uploaded {kind} via OS file dialog"
    _dismiss_native_file_dialog(log)
    return False, (
        f"upload {kind}: no native file dialog appeared after "
        f"clicking the upload control"
    )


def _execute_verify(
    driver, action: dict, log, ctx: dict | None = None
) -> tuple[bool, str]:
    """Retrieve email verification only through Gemini's connected @Gmail."""
    channel = (action.get("channel") or "").strip().lower()
    if channel not in ("email", "sms"):
        _d = (
            (action.get("target_desc") or "") + " " + (action.get("reasoning") or "")
        ).lower()
        channel = (
            "sms" if ("sms" in _d or "text message" in _d or "phone" in _d) else "email"
        )
    if channel == "sms":
        return (
            False,
            "SMS verification requires its own verified source; @Gmail cannot read SMS",
        )
    recovery = (ctx or {}).get("email_verification_recovery")
    if recovery is None:
        return (
            False,
            "@Gmail verification context unavailable; no IMAP fallback attempted",
        )
    ok = recovery.recover(driver)
    return ok, (
        "@Gmail verification step performed; observe the application before confirming"
        if ok
        else "No validated @Gmail verification available; do not guess a code or assume activation"
    )


def _list_open_tabs(driver) -> list[dict]:
    """Return [{index, title, url, active}] for every open browser tab.
    Numbering is 1-based to match Gemini's `tab` field. Tab order matches
    Selenium's `window_handles`, which corresponds to chronological open
    order — the newest tab is last.
    """
    out: list[dict] = []
    try:
        handles = list(driver.window_handles)
    except Exception:
        return out
    try:
        active = driver.current_window_handle
    except Exception:
        active = handles[0] if handles else ""

    # Fast path 1: single tab — read title/url in place, no switching.
    if len(handles) == 1:
        try:
            title = (driver.title or "")[:80]
        except Exception:
            title = ""
        try:
            url = (driver.current_url or "")[:140]
        except Exception:
            url = ""
        return [
            {
                "index": 1,
                "handle": handles[0],
                "title": title,
                "url": url,
                "active": True,
            }
        ]

    # Fast path 2: ONE CDP Target.getTargets call instead of Selenium
    # switching through every tab (which cost 100-300ms per tab per turn
    # and flickered the browser — user 2026-06-11: speed pass). Chrome
    # window handles are "CDwindow-<targetId>".
    try:
        targets = driver.execute_cdp_cmd("Target.getTargets", {}) or {}
        by_tid = {
            t.get("targetId"): t
            for t in targets.get("targetInfos", [])
            if t.get("type") == "page"
        }
        mapped: list[dict] = []
        for i, h in enumerate(handles, start=1):
            tid = h.split("-", 1)[1] if h.startswith("CDwindow-") else h
            t = by_tid.get(tid)
            if t is None:
                mapped = []
                break
            mapped.append(
                {
                    "index": i,
                    "handle": h,
                    "title": (t.get("title") or "")[:80],
                    "url": (t.get("url") or "")[:140],
                    "active": h == active,
                }
            )
        if mapped:
            return mapped
    except Exception:
        pass

    # Legacy fallback: switch through each tab.
    for i, h in enumerate(handles, start=1):
        title, url = "", ""
        try:
            driver.switch_to.window(h)
            try:
                title = (driver.title or "")[:80]
            except Exception:
                title = ""
            try:
                url = (driver.current_url or "")[:140]
            except Exception:
                url = ""
        except Exception:
            pass
        out.append(
            {"index": i, "handle": h, "title": title, "url": url, "active": h == active}
        )
    try:
        driver.switch_to.window(active)
    except Exception:
        pass
    return out


_REMAINING_FIELDS_JS = r"""
// Inventory of empty, visible form fields with their viewport-NORMALIZED
// (0..1000) center + type, so Gemini gets an explicit leftover-field list to
// act on after the deterministic prefill (user 2026-06-13) instead of only
// eyeballing the screenshot. Mirrors the SOM inventory's field model but stays
// compact and draws NO overlay.
(function(){
  var vw = window.innerWidth || 1, vh = window.innerHeight || 1;
  function labelFor(el){
    var t = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
    if (!t && el.id){
      var l = document.querySelector('label[for="'+CSS.escape(el.id)+'"]');
      if (l) t = l.innerText || '';
    }
    if (!t){ var p = el.closest('label'); if (p) t = p.innerText || ''; }
    if (!t){ var n = el.getAttribute('name') || ''; t = n; }
    return (t || '').replace(/\s+/g,' ').trim().slice(0, 60);
  }
  function kindOf(el){
    var tag = el.tagName.toLowerCase();
    if (tag === 'select') return 'dropdown';
    if (tag === 'textarea') return 'textarea';
    var ty = (el.getAttribute('type') || 'text').toLowerCase();
    if (ty === 'file') return 'upload';
    if (ty === 'radio') return 'radio';
    if (ty === 'checkbox') return 'checkbox';
    var role = (el.getAttribute('role') || '').toLowerCase();
    if (role === 'combobox' || el.getAttribute('aria-autocomplete')) return 'combobox';
    return ty;
  }
  function isEmpty(el){
    var k = kindOf(el);
    if (k === 'radio' || k === 'checkbox'){
      // group considered empty if NONE in its name-group is checked
      var nm = el.getAttribute('name');
      if (nm){
        var g = document.getElementsByName(nm);
        for (var i=0;i<g.length;i++){ if (g[i].checked) return false; }
        return true;
      }
      return !el.checked;
    }
    if (k === 'upload'){ return !(el.files && el.files.length); }
    return !((el.value || '').trim());
  }
  var sel = 'input,select,textarea,[contenteditable="true"],[role="combobox"]';
  var els = document.querySelectorAll(sel), out = [], seenGroups = {};
  for (var i=0;i<els.length;i++){
    var el = els[i];
    var ty = (el.getAttribute('type')||'').toLowerCase();
    if (ty === 'hidden' || el.disabled) continue;
    var r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    if (r.bottom < 0 || r.top > vh*3) continue;   // far off-screen
    var cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none') continue;
    if (!isEmpty(el)) continue;
    var k = kindOf(el);
    // collapse radio/checkbox groups to one entry
    if ((k === 'radio' || k === 'checkbox') && el.name){
      if (seenGroups[el.name]) continue; seenGroups[el.name] = 1;
    }
    var req = !!(el.required || el.getAttribute('aria-required') === 'true');
    out.push({
      label: labelFor(el) || ('('+k+')'),
      kind: k, required: req,
      x: Math.round(((r.left + r.width/2)/vw)*1000),
      y: Math.round(((r.top + r.height/2)/vh)*1000),
      onscreen: (r.top >= 0 && r.bottom <= vh),
      options: (function(){
        if (el.tagName.toLowerCase() === 'select'){
          var opts = [];
          for (var j=0; j<el.options.length; j++){
            var ot = (el.options[j].text||'').trim();
            var ov = (el.options[j].value||'').trim();
            if (!ot && !ov) continue;
            var otl = ot.toLowerCase();
            if (otl === 'select' || otl === 'please select' || otl === 'choose'
                || otl === 'select one' || otl === '-- select --'
                || otl === '- select -' || otl === '' || ov === '') continue;
            opts.push(ot || ov);
          }
          return opts.length > 0 ? opts : null;
        }
        // For combobox/ARIA dropdowns, scan the page for visible option
        // elements that may be part of this combobox (user 2026-06-27).
        if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete')){
          var cid = el.getAttribute('aria-controls');
          var container = cid ? document.getElementById(cid) : null;
          if (!container){
            var aw = el.getAttribute('aria-owns');
            container = aw ? document.getElementById(aw) : null;
          }
          if (!container){
            var sibs = document.querySelectorAll(
              '[role=listbox],[role=menu],[class*="dropdown" i]'
              + ',[class*="menu" i][class*="option" i]');
            for (var si=0; si<sibs.length; si++){
              if (sibs[si].offsetParent !== null ||
                  sibs[si].getBoundingClientRect().height > 0){
                container = sibs[si]; break;}
            }
          }
          if (container){
            var opts = [];
            var items = container.querySelectorAll(
              '[role=option],[role=menuitem],li');
            for (var j=0; j<items.length; j++){
              var ot = (items[j].textContent||'').trim();
              if (ot) opts.push(ot);
            }
            return opts.length > 0 ? opts : null;
          }
        }
        return null;
      })()
    });
    if (out.length >= 24) break;
  }
  return out;
})();
"""


_SOURCE_DROPDOWN_JS = r"""
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    if (r.width < 20 || r.height < 10) return false;
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    for (let p = el; p; p = p.parentElement) {
      const ps = getComputedStyle(p);
      if (ps.display === 'none' || ps.visibility === 'hidden') return false;
    }
    return true;
  };
  const labelOf = el => {
    try {
      if (el.labels && el.labels.length)
        return Array.from(el.labels).map(l => (l.innerText || l.textContent || '').trim()).join(' ');
      const lb = el.getAttribute('aria-labelledby');
      if (lb) {
        const n = document.getElementById(lb);
        if (n) return (n.innerText || n.textContent || '').trim();
      }
      return el.getAttribute('aria-label') || '';
    } catch (e) { return ''; }
  };
  const nodes = Array.from(document.querySelectorAll(
    'button,[role="combobox"],select,input[aria-haspopup],input[list]'));
  for (const el of nodes) {
    if (!vis(el)) continue;
    const text = [el.getAttribute('aria-label'), labelOf(el), el.id, el.name]
      .filter(Boolean).join(' ');
    if (!/how did you hear|hear about us|hear of us|how did you find/i.test(text)) continue;
    const shown = String(el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
    const placeholder = !shown ||
      /^(select one|select\.{0,3}|choose|please select|--.*--)$/i.test(shown);
    return {state: placeholder ? 'empty' : 'answered', el: el,
            label: text.replace(/\s+/g, ' ').trim().slice(0, 140),
            value: shown.slice(0, 80)};
  }
  return {state: 'none'};
"""


def _answer_source_dropdown_with_linkedin(driver, log=print, attempted=None) -> str:
    """Pick LinkedIn in a "How did you hear about us?" dropdown when offered.

    User rule (2026-11-08): choose LinkedIn only when it is a real option;
    otherwise close the list and let Gemini decide. Returns 'selected',
    'answered', 'absent', or '' when no source dropdown matched.
    """
    try:
        found = driver.execute_script(_SOURCE_DROPDOWN_JS) or {}
    except Exception:
        return ""
    state = str(found.get("state") or "")
    if state == "none":
        return ""
    if state == "answered":
        return "answered"
    label = str(found.get("label") or "source dropdown")
    if attempted is not None:
        if attempted.get(label, 0) >= 2:
            return "absent"
        attempted[label] = attempted.get(label, 0) + 1
    element = found.get("el")
    if element is None:
        return ""
    ok, message = select_option(driver, element, "LinkedIn")
    if ok:
        log(f"[source-dropdown] selected LinkedIn in {label!r}: {message}")
        return "selected"
    # No LinkedIn option: close the open list and leave the choice to Gemini.
    try:
        execute_browser_key(driver, {"key": "Escape"})
    except Exception:
        pass
    log(
        f"[source-dropdown] no LinkedIn option in {label!r}; leaving it for "
        f"Gemini ({str(message)[:160]})"
    )
    return "absent"


def _remaining_empty_fields_block(driver) -> str:
    """Compact list of empty form fields (label, kind, normalized x,y) so Gemini
    can target the leftovers precisely after deterministic prefill. Returns ''
    when there are none (e.g. a review/confirmation page)."""
    try:
        fields = driver.execute_script(_REMAINING_FIELDS_JS) or []
    except Exception:
        return ""
    if not fields:
        return ""
    rows = []
    for f in fields:
        req = "*" if f.get("required") else " "
        loc = "" if f.get("onscreen") else " [scroll to reach]"
        opts = f.get("options")
        opts_str = ""
        if opts:
            opts_str = f" options=[{', '.join(repr(o) for o in opts)}]"
        rows.append(
            f"  {req} ({f.get('x')},{f.get('y')}) [{f.get('kind')}] "
            f"{str(f.get('label', ''))!r}{opts_str}{loc}"
        )
    return (
        "EMPTY FIELDS still needing a value (x,y are NORMALIZED 0..1000 in "
        "the screenshot; '*' = required). For dropdowns, use action=\"select\" "
        "with the EXACT option text from the complete options list below; the "
        "local executor uses verified CDP/JavaScript only for dropdowns. Fill "
        "these — for one off-screen, scroll first then act:\n" + "\n".join(rows)
    )


def _format_open_tabs(tabs: list[dict]) -> str:
    """Render the tab list for the Gemini prompt."""
    if not tabs:
        return "Open tabs: (none)"
    rows = []
    for t in tabs:
        marker = "★" if t.get("active") else " "
        rows.append(f"  {marker} {t['index']}. {t['title']!r}  {t['url']}")
    return (
        "Open tabs ({n}); the ★ marks the tab shown in the screenshot. "
        "Use switch_tab N to change tabs, open_tab <url> to open one, or "
        "close_tab N to close one:\n{rows}"
    ).format(n=len(tabs), rows="\n".join(rows))


def _execute_switch_tab(driver, action: dict, log) -> tuple[bool, str]:
    if browser_scoped_only(driver):
        return execute_browser_navigation(driver, {**action, "action": "switch_tab"})
    try:
        idx = int(action.get("tab") or 0)
    except Exception:
        return False, "switch_tab needs a 1-based integer 'tab' field"
    try:
        handles = list(driver.window_handles)
    except Exception as exc:
        return False, f"could not read window_handles: {exc}"
    if idx < 1 or idx > len(handles):
        return False, f"switch_tab idx={idx} out of range (1..{len(handles)})"
    # OS-level tab switch: Ctrl+N (1-8). Chrome/Edge/Firefox all support
    # this for the first 8 tabs. For tabs >8, cycle with Ctrl+Tab.
    try:
        if idx <= 8:
            _send_os_hotkey("ctrl", str(idx))
        else:
            # Need to cycle from current tab. Read current index first.
            try:
                cur = driver.current_window_handle
                cur_idx = handles.index(cur) + 1
            except Exception:
                cur_idx = 1
            diff = idx - cur_idx
            if diff > 0:
                for _ in range(diff):
                    _send_os_hotkey("ctrl", "tab")
                    time.sleep(0.06)
            else:
                _send_os_hotkey("ctrl", "shift", "tab")  # one back, then cycle forward
                time.sleep(0.06)
                diff = idx - max(1, cur_idx - 1)
                for _ in range(diff):
                    _send_os_hotkey("ctrl", "tab")
                    time.sleep(0.06)
        time.sleep(0.2)
        # Ctrl+N changes Chrome's visible tab, but WebDriver can remain bound
        # to the previous window handle. Keep its browsing context aligned so
        # the next tab inventory, screenshot, and verifier inspect one page.
        driver.switch_to.window(handles[idx - 1])
    except Exception as exc:
        return False, f"OS tab switch failed: {exc}"
    try:
        log(
            f"  [tabs] OS-switched to tab {idx}: {driver.title!r} "
            f"{(driver.current_url or '')[:90]}"
        )
    except Exception:
        pass
    return True, f"OS-switched to tab {idx}"


def _execute_open_tab(driver, action: dict, log) -> tuple[bool, str]:
    if browser_scoped_only(driver):
        return execute_browser_navigation(driver, {**action, "action": "open_tab"})
    url = str(action.get("url") or "").strip()
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        return False, "open_tab needs an absolute http(s) 'url'"
    try:
        before = set(driver.window_handles)
        # OS-level: Ctrl+T opens new tab, then type URL + Enter
        _send_os_hotkey("ctrl", "t")
        deadline = time.monotonic() + 2.0
        new_handle = None
        while time.monotonic() < deadline:
            current = list(driver.window_handles)
            added = [handle for handle in current if handle not in before]
            if added:
                new_handle = added[-1]
                break
            time.sleep(0.05)
        if new_handle is None:
            return False, "OS open_tab did not create a detectable browser tab"
        driver.switch_to.window(new_handle)
        # Wait for the new blank tab to load
        _wait_for_page_load(
            driver, timeout_s=8.0, log=log, label="new tab (about:blank)"
        )
        # Type the URL in the address bar (already focused in new tab)
        eas._sendinput_type(url)
        time.sleep(0.08)
        _send_os_key("enter")
        _wait_for_page_load(
            driver, timeout_s=12.0, log=log, label=f"open tab → {url[:60]}"
        )
    except Exception as exc:
        return False, f"OS open_tab failed: {exc}"
    log(f"  [tabs] OS-opened new tab → {url[:90]}")
    return True, f"OS-opened new tab to {url[:90]}"


def _execute_close_tab(driver, action: dict, log) -> tuple[bool, str]:
    if browser_scoped_only(driver):
        return execute_browser_navigation(driver, {**action, "action": "close_tab"})
    try:
        handles = list(driver.window_handles)
    except Exception as exc:
        return False, f"could not read window_handles: {exc}"
    if not handles:
        return False, "no tabs to close"
    if len(handles) == 1:
        return False, "refusing to close the last remaining tab"
    tab_field = action.get("tab")
    close_target = tab_field is not None and str(tab_field).strip() != ""
    if close_target:
        try:
            idx = int(tab_field)
        except Exception:
            return False, "close_tab 'tab' must be an int (1-based)"
        if idx < 1 or idx > len(handles):
            return False, f"close_tab idx={idx} out of range (1..{len(handles)})"
        # Switch to target tab first (OS-level), then close
        prev_idx = 1
        try:
            cur = driver.current_window_handle
            prev_idx = handles.index(cur) + 1
        except Exception:
            pass
        sw_ok, _ = _execute_switch_tab(
            driver, {"action": "switch_tab", "tab": idx}, log
        )
        if not sw_ok:
            return False, "close_tab: could not switch to target tab"
        time.sleep(0.1)
    # OS-level Ctrl+W closes the current tab
    try:
        _send_os_hotkey("ctrl", "w")
        deadline = time.monotonic() + 2.0
        remaining = list(driver.window_handles)
        while time.monotonic() < deadline and len(remaining) >= len(handles):
            time.sleep(0.05)
            remaining = list(driver.window_handles)
        if len(remaining) >= len(handles):
            return False, "OS close_tab did not close a detectable browser tab"
        # Chrome selects an adjacent tab after Ctrl+W. Binding WebDriver to
        # the surviving tab at that position also brings UI and driver back
        # into a single, deterministic context.
        surviving_idx = min((idx - 1) if close_target else 0, len(remaining) - 1)
        driver.switch_to.window(remaining[surviving_idx])
    except Exception as exc:
        return False, f"OS close_tab failed: {exc}"
    log(f"  [tabs] OS-closed tab {idx if close_target else 'current'}")
    return True, f"OS-closed tab {idx if close_target else 'current'}"


def _execute_hand_action(
    driver, action: dict, log, ctx: dict | None = None
) -> tuple[bool, str]:
    """Dispatch wrapper: holds eas.OS_INPUT_ACTIVE for the whole action so
    the Gemini visibility monitor cannot steal keyboard focus mid keystroke
    (2026-06-11: stray Ctrl+A/Ctrl+V landed in the Gemini window)."""
    prev = getattr(eas, "OS_INPUT_ACTIVE", False)
    eas.OS_INPUT_ACTIVE = True
    try:
        secrets = [
            str(value)
            for value in ((ctx or {}).get("credential_values") or {}).values()
            if value
        ]
        if (ctx or {}).get("easy_apply") is False and _safe_external_action_text(
            action
        ) == "***":
            secrets.append(str(action.get("text") or ""))
        secrets = [secret for secret in secrets if secret]

        def _masked_log(*parts, **_kwargs):
            message = " ".join(str(part) for part in parts)
            for secret in secrets:
                message = message.replace(secret, "***")
            log(message)

        ok, message = _dispatch_hand_action(driver, action, _masked_log, ctx)
        for secret in secrets:
            message = str(message).replace(secret, "***")
        return ok, message
    finally:
        eas.OS_INPUT_ACTIVE = prev


def _dispatch_hand_action(
    driver, action: dict, log, ctx: dict | None = None
) -> tuple[bool, str]:
    action = _resolve_action_credential_tokens(
        dict(action), (ctx or {}).get("credential_values")
    )
    action["_strict_os_actions"] = bool((ctx or {}).get("strict_os_actions"))
    verb = action.get("action")
    if browser_scoped_only(driver) or (ctx or {}).get("background_only"):
        if verb not in ("verify", "verify_email"):
            action["method"] = "cdp"
            action["_strict_os_actions"] = False
            return execute_background_action(driver, action, {**(ctx or {}), "background_only": True})
    if verb in ("verify", "verify_email"):
        return _execute_verify(driver, action, log, ctx=ctx)
    if (
        (ctx or {}).get("external_observation_broker")
        and not (ctx or {}).get("easy_apply")
        and str(action.get("method") or "").lower() == "os"
    ):
        if (ctx or {}).get("background_only"):
            return (
                False,
                "Native OS input requires a headed job browser. Keep this job open; use browser input or request headed mode.",
            )
        if verb in ("click", "paste", "type"):
            verified, reason = execute_background_action(
                driver, action, ctx or {}, validate_only=True
            )
            if not verified:
                return False, reason
            action["_strict_os_actions"] = True
            log(
                "[external-input] Executing Gemini-requested native OS fallback on the verified live target."
            )
            return (
                _execute_click(driver, action, log)
                if verb == "click"
                else _execute_paste(driver, action, log)
            )
        if verb == "select":
            return (
                False,
                "For native OS dropdown recovery, return an OS click to open the exact control, then inspect its options before selecting.",
            )
    if verb == "dismiss" and (ctx or {}).get("external_observation_broker"):
        return execute_background_action(driver, action, ctx or {})
    if (ctx or {}).get("background_only"):
        return execute_background_action(driver, action, ctx or {})
    if (
        (ctx or {}).get("external_observation_broker")
        and not (ctx or {}).get("easy_apply")
        and not action.get("_strict_os_actions")
    ):
        if verb in ("key", "press"):
            return execute_browser_key(driver, action)
        if verb in (
            "switch_tab",
            "open_tab",
            "close_tab",
            "navigate",
            "url",
            "back",
            "forward",
            "reload",
        ):
            return execute_browser_navigation(driver, action)
        return execute_background_action(driver, action, ctx or {})
    if verb == "click":
        # HUMAN DWELL before a final Submit click (user 2026-06-12 spam fix):
        # instant submission right after auto-fill is a classic spam-filter
        # trigger (Ashby flagged it). When the click targets the final Submit/
        # Apply button on an EXTERNAL page, pause a short randomized human
        # beat first so the form isn't submitted milliseconds after filling.
        # Not for Next/Continue (multi-step nav) or Easy Apply (no spam wall).
        if not (ctx or {}).get("easy_apply"):
            _desc = (action.get("target_desc") or "").lower()
            if (
                ("submit" in _desc or "apply" in _desc or "send application" in _desc)
                and "next" not in _desc
                and "continue" not in _desc
            ):
                import random as _rnd

                _dwell = float(
                    os.environ.get("AUTO_APPLY_PRESUBMIT_DWELL_S", "0")
                ) or _rnd.uniform(2.5, 5.5)
                log(
                    f"[visual] pre-submit human dwell {_dwell:.1f}s "
                    f"(anti-spam) before clicking {_desc[:40]!r}"
                )
                time.sleep(_dwell)
        return _execute_click(driver, action, log)
    if verb == "paste":
        # Cascade (user 2026-06-13): paste → if it fails, type → if that fails,
        # type the value character-by-character via key (Unicode SendInput).
        ok, msg = _execute_paste(driver, action, log)
        if ok:
            return ok, msg
        if str(action.get("text") or ""):
            log(f"  [cascade] paste failed ({msg[:60]}) → trying type")
            ok2, msg2 = _execute_type(driver, action, log)
            if ok2:
                return ok2, f"paste→type: {msg2}"
            log(f"  [cascade] type failed ({msg2[:60]}) → trying key-by-key")
            ok3, msg3 = _type_value_via_keys(driver, action, log)
            if ok3:
                return ok3, f"paste→type→key: {msg3}"
            return False, f"paste/type/key all failed: {msg} | {msg2} | {msg3}"
        return ok, msg
    if verb == "type":
        # Cascade (user 2026-06-13): type → if it fails, key-by-key.
        ok, msg = _execute_type(driver, action, log)
        if ok:
            return ok, msg
        if str(action.get("text") or ""):
            log(f"  [cascade] type failed ({msg[:60]}) → trying key-by-key")
            ok2, msg2 = _type_value_via_keys(driver, action, log)
            if ok2:
                return ok2, f"type→key: {msg2}"
            return False, f"type/key both failed: {msg} | {msg2}"
        return ok, msg
    if verb == "select":
        ctx = ctx or {}
        mcp_driver = ctx.get("mcp_driver")
        if mcp_driver is not None:
            try:
                snapshot_text = mcp_driver.snapshot() or ""
            except Exception:
                snapshot_text = ""
            ok, msg, opened = _mcp_execute_dropdown_select(
                mcp_driver, action, snapshot_text, log=log
            )
            if opened:
                return False, f"{msg}; refresh MCP snapshot before continuing"
            return ok, msg
        return _execute_cdp_dropdown_select(driver, action, log)
    if verb == "scroll":
        return _execute_scroll(driver, action, log)
    if (
        verb in ("key", "press")
        and (ctx or {}).get("external_observation_broker")
        and not action.get("_strict_os_actions")
        and action.get("method") != "os"
    ):
        return execute_browser_key(driver, action)
    if verb == "key":
        return _execute_key(driver, action, log)
    if verb == "browser_autofill":
        return _execute_browser_autofill(driver, action, log)
    if verb == "press":
        alias = dict(action)
        alias["action"] = "key"
        alias["key"] = alias.get("key") or alias.get("text") or "Enter"
        return _execute_key(driver, alias, log)
    if verb == "dismiss":
        try:
            _send_os_key("Escape")
            time.sleep(0.2)
            return True, "OS-dismissed visible popup with Escape"
        except Exception as exc:
            return False, f"dismiss failed: {exc}"
    if verb == "upload":
        ctx = ctx or {}
        return _execute_upload(
            driver,
            action,
            log,
            upload_paths=ctx.get("upload_paths"),
            easy_apply=bool(ctx.get("easy_apply")),
        )
    if verb == "verify":
        return _execute_verify(driver, action, log, ctx=ctx)
    if (ctx or {}).get("external_observation_broker") and not action.get(
        "_strict_os_actions"
    ):
        if verb in (
            "switch_tab",
            "open_tab",
            "close_tab",
            "reload",
            "back",
            "forward",
            "navigate",
            "url",
        ):
            return execute_browser_navigation(driver, action)
        if verb == "dismiss":
            return execute_browser_key(driver, {"key": "Escape"})
    if verb == "switch_tab":
        return _execute_switch_tab(driver, action, log)
    if verb == "open_tab":
        return _execute_open_tab(driver, action, log)
    if verb == "close_tab":
        return _execute_close_tab(driver, action, log)
    if verb == "reload":
        try:
            _send_os_key("F5")
            time.sleep(0.15)
            _send_os_hotkey("ctrl", "r")  # fallback for F5 on some browsers
            _wait_for_page_load(driver, timeout_s=12.0, log=log, label="reload")
            return True, "OS-reloaded"
        except Exception as exc:
            return False, f"reload failed: {exc}"
    if verb == "back":
        try:
            _send_os_hotkey("alt", "left")
            _wait_for_page_load(driver, timeout_s=12.0, log=log, label="back")
            return True, "OS-back"
        except Exception as exc:
            return False, f"back failed: {exc}"
    if verb == "forward":
        try:
            _send_os_hotkey("alt", "right")
            _wait_for_page_load(driver, timeout_s=12.0, log=log, label="forward")
            return True, "OS-forward"
        except Exception as exc:
            return False, f"forward failed: {exc}"
    if verb in ("navigate", "url"):
        # Type/paste a URL in the address bar, then Enter (Ctrl+L focuses it)
        url = str(action.get("url") or action.get("text") or "").strip()
        if not url or not (url.startswith("http://") or url.startswith("https://")):
            return False, f"{verb} needs an absolute http(s) 'url' or 'text'"
        try:
            _send_os_key("F4")  # opens address bar on some browsers
            time.sleep(0.05)
            _send_os_hotkey("ctrl", "l")  # standard address bar focus
            time.sleep(0.1)
            eas._sendinput_type(url)
            time.sleep(0.08)
            _send_os_key("enter")
            _wait_for_page_load(
                driver, timeout_s=12.0, log=log, label=f"navigate to {url[:60]}"
            )
            return True, f"navigated to {url[:90]}"
        except Exception as exc:
            return False, f"{verb} failed: {exc}"
    return False, f"unknown verb: {verb!r}"


def _must_refresh_after_action(action: dict, ok: bool) -> bool:
    """Whether this action makes later same-screenshot coords unsafe."""
    verb = action.get("action")
    if verb == "click":
        info = action.get("_preflight_info") or {}
        role = (info.get("role") or "").lower()
        input_type = (info.get("input_type") or "").lower()
        target = (action.get("target_desc") or "").lower()
        if role in ("checkbox", "radio", "switch") or input_type in (
            "checkbox",
            "radio",
        ):
            return False
        if any(
            word in target
            for word in (
                "checkbox",
                "radio",
                "toggle",
                "cookie",
                "consent",
                "agreement",
                "accept all",
                "decline all",
                "close popup",
                "dismiss popup",
                "close banner",
            )
        ):
            return False
    if not ok:
        return True
    return verb in (
        "click",
        "scroll",
        "key",
        "press",
        "dismiss",
        "upload",
        "browser_autofill",
        "verify",
        "switch_tab",
        "open_tab",
        "close_tab",
        "reload",
        "back",
        "forward",
        "navigate",
        "url",
    )


def _continues_atomic_dropdown_key_sequence(
    actions: list[dict], action_index: int
) -> bool:
    """Keep an opened dropdown and its navigation keys in one action batch.

    ``action_index`` is the loop's one-based index for the action that just
    ran.  Opening a custom dropdown changes the visual fingerprint by design;
    recapturing at that point used to discard the queued ArrowDown/Enter keys.
    """
    if action_index < 1 or action_index >= len(actions):
        return False
    current = actions[action_index - 1]
    following = actions[action_index]
    current_verb = str(current.get("action") or "").strip().lower()
    next_verb = str(following.get("action") or "").strip().lower()
    if next_verb not in ("key", "press"):
        return False
    next_key = str(following.get("key") or following.get("text") or "").lower()
    allowed = {
        "arrowdown",
        "down",
        "arrowup",
        "up",
        "home",
        "end",
        "enter",
        "return",
        "escape",
        "esc",
        "tab",
    }
    if next_key not in allowed or current_verb not in ("click", "key", "press"):
        return False
    if current_verb == "click":
        desc = str(current.get("target_desc") or "").lower()
        return any(
            word in desc for word in ("dropdown", "select", "combobox", "authorization")
        )
    return True


def _promote_observed_navigation(
    ok: bool, msg: str, nav_kind: str
) -> tuple[bool, str, bool]:
    """Treat an observed navigation/tab spawn as authoritative click success."""
    if ok or nav_kind == "none":
        return ok, msg, False
    detail = "new tab" if nav_kind == "new_tab" else "page navigation"
    return True, f"{msg}; verifier correction: observed {detail}", True


def _local_verification_summary(action: dict, ok: bool, msg: str) -> str:
    """Short verifier text for the ordered current-screenshot action loop."""
    verb = action.get("action")
    target = (action.get("target_desc") or "").strip()
    where = f" on {target!r}" if target else ""
    if ok:
        return f"verified {verb}{where} succeeded; starting next action"
    return f"verified {verb}{where} failed; stopping current-screenshot actions: {msg}"


# ──────────────────────────────────────────────────────────────────────────
# DONE / STUCK detection
# ──────────────────────────────────────────────────────────────────────────

_DONE_PHRASES = (
    "application submitted",
    "assessment submitted",
    "thanks for applying",
    "thank you for applying",
    "your application has been received",
    "we've received your application",
    "your application is complete",
    "submission successful",
    "application complete",
    "successfully applied",
    "review queue",
    "application received",
    # Live miss 2026-06-11 (Applied Intuition / Ashby): the page said
    # "Your application was successfully submitted." — no literal above
    # matched and a TRUE Gemini DONE was rejected. Wording variants:
    "successfully submitted",
    "application was submitted",
    "application has been submitted",
    "we have received your application",
    "thank you for your application",
    "thanks for your application",
    "your application was sent",
    "application sent successfully",
    "nothing more you need to do right now",
)


# A submission can be REJECTED after the Submit click — the page shows a
# confirmation-shaped layout but with a spam/error banner (live 2026-06-12,
# Ashby Allen Control Systems: "Your application submission was flagged as
# possible spam"). These must NEVER be read as DONE — the job goes to the
# pending queue and the host is recorded for stealth next time.
_SUBMISSION_REJECTED_PHRASES = (
    "flagged as possible spam",
    "flagged as spam",
    "possible spam",
    "we couldn't submit your application",
    "we could not submit",
    "couldn't submit your application",
    "unable to submit your application",
    "submission failed",
    "submission was not successful",
    "please submit your application again",
    "try submitting again",
)

_PAGE_ERROR_PHRASES = (
    "something went wrong",
    "an error occurred",
    "an error has occurred",
    "internal server error",
    "500 error",
    "server error",
    "unexpected error",
    "something went wrong. please try again",
    "we're having trouble",
    "we encountered an error",
    "oops, something went wrong",
    "oops something went wrong",
    "page error",
    "sorry, something went wrong",
    "we are unable to process your request",
    "there was a problem",
    "there was an error",
    "an unspecified error",
    "application error",
)


def _submission_rejected(driver) -> bool:
    """True when the page shows a post-submit rejection/spam banner."""
    try:
        text = (
            driver.execute_script(
                "return (document.body && document.body.innerText) || '';"
            )
            or ""
        ).lower()
    except Exception:
        return False
    return any(p in text for p in _SUBMISSION_REJECTED_PHRASES)


def _page_has_error(driver) -> str:
    """Check page body for error phrases. Returns the matched phrase or ''."""
    try:
        text = (
            driver.execute_script(
                "return (document.body && document.body.innerText) || '';"
            )
            or ""
        ).lower()
    except Exception:
        return ""
    for p in _PAGE_ERROR_PHRASES:
        if p in text:
            return p
    return ""


# The EXTERNAL apply page can say the posting is gone — expired / filled / taken
# down (live 2026-06-12 BMW careers: "this job is not available"). There is
# nothing to apply to; Gemini was bouncing back to the LinkedIn tab hunting for
# another method that doesn't exist. Detect it and end the job: save to the
# failed/pending queue and dismiss it on the LinkedIn portal.
_JOB_UNAVAILABLE_PHRASES = (
    "job is not available",
    "this job is not available",
    "job is no longer available",
    "no longer available",
    "position is no longer available",
    "posting is no longer available",
    "this position has been filled",
    "position has been filled",
    "this job has been filled",
    "job has been filled",
    "no longer accepting applications",
    "not accepting applications",
    "applications are closed",
    "this posting has expired",
    "posting has expired",
    "job posting has expired",
    "this job has expired",
    "the job you are looking for",
    "job not found",
    "position not found",
    "page not found",
    "job has been removed",
    "posting has been removed",
    "this requisition is closed",
    "requisition is closed",
    "we're sorry, this job is no longer",
    "sorry, this job",
)


def _job_unavailable(driver) -> bool:
    """True when the EXTERNAL apply page says the posting is gone/expired/filled.

    Guarded against false positives: only fires when a strong "job gone" phrase
    is present AND the page is NOT a real application form (no email/password/
    file inputs and no Submit/Apply control), so a normal form that merely
    mentions e.g. "applications are closed for X" in body copy isn't dropped.
    """
    try:
        text = (
            driver.execute_script(
                "return (document.body && document.body.innerText) || '';"
            )
            or ""
        ).lower()
    except Exception:
        return False
    if not any(p in text for p in _JOB_UNAVAILABLE_PHRASES):
        return False
    # Don't drop a page that actually has an application form on it.
    try:
        has_form = bool(
            driver.execute_script(
                "return !!document.querySelector("
                "  'input[type=email],input[type=password],input[type=file],"
                "   textarea,select');"
            )
        )
    except Exception:
        has_form = False
    return not has_form


def _record_spam_host(driver, log=print) -> None:
    """Persist the current host to the strict_bot store so the NEXT application
    to this host uses OS-level (stealth) input first. A spam-rejected
    submission is the strongest possible evidence the host runs behavioral bot
    detection — exactly what the strict_bot store gates the cascade on."""
    try:
        import apply_health as _ah

        host = _ah._host_of(driver.current_url or "")
        if host:
            _ah.strict_bot.add(host, reason="submission flagged as spam")
            log(
                f"[visual] recorded {host} in strict_bot store "
                f"(spam rejection) — future applies use OS-level stealth"
            )
    except Exception as exc:
        log(f"[visual] could not record spam host: {exc}")


def _try_captcha_solver(
    driver,
    log=print,
    captcha_type=None,
    hint_text=None,
    rounds=None,
    fast=False,
    force=False,
) -> bool:
    """Detect a CAPTCHA on the current page and try to solve it locally.

    User 2026-06-12: "if captcha, Gemini should send CAPTCHA, not STUCK, and
    local code should activate the captcha solver." A captcha must NOT silently
    pend the job — it should trigger captcha_solver.try_solve_captcha (audio /
    image-tap / text challenges) first. Returns True only when a captcha was
    present AND is now solved, so the caller can re-screenshot and continue.

    User 2026-09-16: Gemini also reports captcha_type, routed to the matching
    solver file (GeeTest / Turnstile / hCaptcha / image / audio / text).

    force=True is for an explicit planner CAPTCHA signal: the strict DOM
    probe can miss a widget rendered in a closed shadow root or a
    cross-origin Turnstile interstitial, so the typed solver still runs
    (Pinterest 2026-11-09).
    """
    if os.environ.get("AUTO_APPLY_NIGHT") == "1":
        return False
    try:
        import captcha_solver as _cs
    except Exception as exc:
        log(f"[visual] captcha_solver unavailable ({exc!r}) — cannot solve")
        return False
    try:
        # Strict, visible-widget detection only. page_has_captcha substring-
        # matches "captcha" across the page source, and Greenhouse bundles
        # recaptcha/enterprise in its scripts, so the broad detector reported a
        # captcha on every Greenhouse form and burned a 37s sweep per
        # application (live 2026-11-04).
        present = _cs._visible_captcha_present(driver)
    except Exception:
        present = False
    if not present:
        if not force:
            log("[visual] no visible captcha widget present to solve")
            return False
        log(
            "[visual] DOM probe found no captcha widget, but the planner "
            "reported one — attempting the typed solver anyway"
        )
    try:
        if rounds is None:
            rounds = int(os.environ.get("AUTO_APPLY_CAPTCHA_ROUNDS", "3"))
        rounds = max(1, int(rounds))
    except Exception:
        rounds = 3
    ctype = None
    try:
        norm = getattr(_cs, "normalize_captcha_type", None)
        ctype = norm(captcha_type) if norm else (captcha_type or None)
    except Exception:
        ctype = captcha_type
    if not ctype:
        try:
            detect = getattr(_cs, "detect_captcha_type", None)
            ctype = detect(driver) if detect else None
        except Exception:
            ctype = None
    if hint_text:
        log(f"[visual] captcha instruction: {str(hint_text)[:160]!r}")
    log(
        f"[visual] CAPTCHA detected (type={ctype or 'unknown'}) — activating "
        f"matching solver (up to {rounds} round(s))…"
    )
    try:
        typed = getattr(_cs, "solve_captcha_by_type", None)
        _polls = 2 if fast else 5
        if typed is not None and ctype:
            solved = bool(
                typed(
                    driver,
                    ctype,
                    max_rounds=rounds,
                    poll_attempts=_polls,
                    fast=fast,
                )
            )
        else:
            solved = bool(
                _cs.try_solve_captcha(
                    driver, max_rounds=rounds, poll_attempts=_polls, fast=fast
                )
            )
    except Exception as exc:
        log(f"[visual] captcha solver raised ({exc!r})")
        solved = False
    if solved:
        log("[visual] CAPTCHA solved by local solver — resuming the apply")
    else:
        log("[visual] CAPTCHA solver could not clear it this pass")
    return solved


MAX_STALL_EVENTS = 20

# A stuck verdict that only the human can clear must not be replayed by the
# parent's recovery loop. Re-running the same wall three times burned minutes
# per posting on Tencent's undeliverable reset mail (2026-11-12).
_TERMINAL_STUCK_PHRASES = (
    "needs human recovery",
    "needs a human review",
    "needs human review",
)


def stuck_is_terminal(reason: str) -> bool:
    """True when a parked job needs the human, so retrying cannot help."""
    text = str(reason or "").strip().lower()
    return any(phrase in text for phrase in _TERMINAL_STUCK_PHRASES)


def _stall_limit(required_missing) -> int:
    """How many stalled observations to tolerate before parking the job.

    When nothing is left to fill locally the page is a wall (login or
    autofill loop), so stop far sooner than the generic limit. Tencent's
    Workday ``autofillWithResume`` loop burned 20+ slow Gemini-browser turns
    per batch before parking (2026-11-11).
    """
    if required_missing:
        return MAX_STALL_EVENTS
    return min(MAX_STALL_EVENTS, 8)


def _form_stall_review_reason(missing):
    return "No committed form progress; needs human review for: " + ", ".join(missing)


def _looks_like_done(driver) -> bool:
    from application_outcomes import visible_submission_validation_error

    # A spam/error rejection banner takes precedence over any confirmation
    # wording on the same page — never call a rejected submission DONE.
    if _submission_rejected(driver):
        return False
    try:
        text = (
            driver.execute_script(
                "return (document.body && document.body.innerText) || '';"
            )
            or ""
        ).lower()
    except Exception:
        return False
    if any(p in text for p in _DONE_PHRASES):
        return not visible_submission_validation_error(driver)
    # Workday's post-submit page says only "View My Applications" (no
    # confirmation sentence), so a true DONE was rejected and the Nissan
    # application looped 15+ turns on a page it had already submitted
    # (2026-11-10). The same link sits in the signed-in account menu, so accept
    # it only when no Submit control is visible.
    if "view my applications" in text:
        try:
            has_submit = bool(
                driver.execute_script(
                    "return Array.from(document.querySelectorAll("
                    "'button,[role=\"button\"],input[type=submit]')).some("
                    "e=>e.getClientRects().length&&/^(submit|submit application)$/i"
                    ".test(String(e.innerText||e.value||'').trim()));"
                )
            )
        except Exception:
            has_submit = True
        if not has_submit:
            return not visible_submission_validation_error(driver)
    # Pool with the SOM driver's broader confirmation corpus (TELUS "review
    # queue" wording etc.) so the two tiers accept the same DONE pages.
    try:
        return bool(eas.looks_like_done(driver)) and not visible_submission_validation_error(driver)
    except Exception:
        return False


def _scroll_application_section_into_view(driver, log) -> bool:
    """Position the first unfinished form section without sweeping the page."""
    try:
        result = driver.execute_script(r"""
            const fields = Array.from(document.querySelectorAll(
              'input:not([type="hidden"]):not([type="file"]):not([type="submit"]):not([type="button"]),textarea,select'));
            const field = fields.find(el => {
              const r = el.getBoundingClientRect(), s = getComputedStyle(el);
              return !el.disabled && !el.readOnly && !el.closest('nav,header,[role="search"]') &&
                r.width > 20 && r.height > 8 && s.display !== 'none' &&
                s.visibility !== 'hidden' &&
                ((el.type === 'checkbox' || el.type === 'radio') ? !el.checked : !el.value);
            });
            if (!field) return false;
            const r = field.getBoundingClientRect();
            if (r.top < 40 || r.bottom > innerHeight - 40)
              field.scrollIntoView({block:'center',behavior:'instant'});
            return true;
        """)
        if result:
            log("[visual] current application section positioned for one screenshot")
        return bool(result)
    except Exception:
        return False


def _scroll_apply_cta_into_view(driver, log) -> bool:
    """Turn-1 fast path: if an Apply-style CTA exists below the fold on a
    job-description page, scroll it into view BEFORE the first screenshot.
    Live run 2026-06-11 burned 3 Gemini turns (~75s) scroll-hunting for
    Delta's 'Apply now' link. No-op when the CTA is already visible or the
    page has no Apply CTA (e.g. an application form)."""
    try:
        res = driver.execute_script(r"""
            // Application-form pages NEVER get the CTA pre-scroll: live run
            // 2026-06-11 (Breezy) matched the form-bottom "Submit Application"
            // button and started Gemini at scrollY=1948 with every field
            // above the fold. >=3 visible form fields = form page, bail.
            var fieldEls = document.querySelectorAll(
                "input:not([type=hidden]), select, textarea");
            var nvis = 0;
            for (var f = 0; f < fieldEls.length && nvis < 3; f++) {
                var fr = fieldEls[f].getBoundingClientRect();
                if (fr.width > 20 && fr.height > 8) nvis++;
            }
            if (nvis >= 3) return {form_page: true};
            var pats = /^(apply now|apply|start application|begin application|apply for this (job|position|role)|i'?m interested|easy apply|apply today)$/i;
            var els = document.querySelectorAll(
                "a,button,[role=button],input[type=submit]");
            var vh = window.innerHeight || 800;
            var best = null;
            for (var i = 0; i < els.length; i++) {
                var el = els[i];
                var t = ((el.innerText || el.value || '') + '')
                    .replace(/\s+/g, ' ').trim();
                if (!t || t.length > 40 || !pats.test(t)) continue;
                var r = el.getBoundingClientRect();
                if (r.width < 40 || r.height < 14) continue;
                var s = getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden')
                    continue;
                if (r.top >= 0 && r.bottom <= vh) return {visible: true};
                if (!best) best = el;
            }
            if (!best) return null;
            best.scrollIntoView({block: 'center', behavior: 'instant'});
            return {scrolled: true,
                    text: ((best.innerText || best.value || '') + '')
                          .trim().slice(0, 40)};
        """)
        if res and res.get("scrolled"):
            log(
                f"[visual] turn 1 — scrolled Apply CTA {res.get('text', '')!r} "
                f"into view before first screenshot"
            )
            return True
    except Exception:
        pass
    return False


# ──────────────────────────────────────────────────────────────────────────
# Embedded ATS application iframe → navigate to it as a top-level page
# ──────────────────────────────────────────────────────────────────────────
# Many companies (Skydio, etc.) embed their ATS application form in a
# CROSS-ORIGIN iframe (e.g. www.skydio.com embeds jobs.ashbyhq.com/.../application
# via <iframe id="ashby_embed_iframe">). The browser forbids the parent page
# from reading inside a cross-origin frame, so `document.elementFromPoint(x,y)`
# returns the <iframe> element itself — never the <input> inside it. Our OS
# click/paste/type pre-flight then sees "IFRAME, not a text field" and ABORTS
# before any real mouse/keyboard input fires (user 2026-06-15: "OS actions
# depend on mouse/keyboard, why do they fail?"). The fix: detect the embedded
# ATS application iframe and navigate the whole tab to its `src`, so the form
# becomes a same-origin TOP-LEVEL document and every existing hit-test /
# fill / CDP-upload path works normally.

# host -> whether to drop the query string when navigating to the standalone
# form. Ashby's embed (?embed=js) only renders framed; its standalone
# /application path is what we want. Greenhouse/Lever/Workable carry a required
# token in the query, so we keep it.
_EMBED_ATS_HOSTS = {
    "jobs.ashbyhq.com": True,  # strip ?embed=js&... → standalone /application
    "boards.greenhouse.io": False,
    "job-boards.greenhouse.io": False,
    "boards.eu.greenhouse.io": False,
    "jobs.lever.co": False,
    "apply.workable.com": False,
    "app.dover.com": False,
    "app.careerpuck.com": False,
}


def _maybe_enter_embedded_ats_iframe(driver, log=print) -> bool:
    """If the current page embeds an ATS application form in a cross-origin
    iframe, navigate the tab straight to that iframe's URL so the form is a
    top-level same-origin document. Returns True if it navigated."""
    try:
        frames = (
            driver.execute_script(r"""
            var out = [];
            var ifr = document.querySelectorAll('iframe');
            for (var i = 0; i < ifr.length; i++) {
                var f = ifr[i];
                var src = f.src || f.getAttribute('src') || '';
                if (!src || src.indexOf('http') !== 0) continue;
                var r = f.getBoundingClientRect();
                out.push({
                    src: src,
                    id: (f.id || ''),
                    w: Math.round(r.width),
                    h: Math.round(r.height)
                });
            }
            return out;
        """)
            or []
        )
    except Exception:
        return False
    if not frames:
        return False

    try:
        from urllib.parse import urlsplit, urlunsplit

        top_host = (urlsplit(driver.current_url or "").hostname or "").lower()
    except Exception:
        return False

    best = None
    for fr in frames:
        src = (fr.get("src") or "").strip()
        try:
            parts = urlsplit(src)
        except Exception:
            continue
        host = (parts.hostname or "").lower()
        if not host or host == top_host:
            continue  # same-origin frames don't have the cross-origin barrier
        known = host in _EMBED_ATS_HOSTS
        # Generic fallback: a large cross-origin iframe whose URL looks like an
        # application form (covers ATS hosts not in the map above).
        looks_app = any(
            k in src.lower()
            for k in ("/application", "apply", "job_app", "/jobs/", "embed")
        )
        area = (fr.get("w") or 0) * (fr.get("h") or 0)
        if not (known or (looks_app and area >= 200 * 200)):
            continue
        score = area + (1_000_000 if known else 0)
        if best is None or score > best[0]:
            best = (score, src, host, known)

    if not best:
        return False

    _score, src, host, known = best
    target = src
    if _EMBED_ATS_HOSTS.get(host):  # strip query → standalone form (Ashby)
        try:
            p = urlsplit(src)
            target = urlunsplit((p.scheme, p.netloc, p.path, "", ""))
        except Exception:
            target = src

    log(
        f"[visual] embedded ATS form detected in cross-origin iframe "
        f"(host={host}); navigating tab to standalone form: {target}"
    )
    try:
        from external_job_navigation import load_job_page

        load_job_page(driver, target, timeout=20, log=log)
    except Exception as exc:
        log(f"[visual] iframe-navigate failed ({exc}); staying on embed page")
        return False
    try:
        _wait_for_page_load(driver, timeout_s=15.0, log=log, label="embedded ATS form")
    except Exception:
        pass
    return True


# ──────────────────────────────────────────────────────────────────────────
# Main loop
# ──────────────────────────────────────────────────────────────────────────


def _persistent_tailored_resume_anchor(profile_facts: str) -> str:
    """Return the job-specific resume facts that every Gemini turn must see.

    Light prompts cannot rely on chat history: browser recovery may recreate or
    reload the Gemini conversation between turns.  Keep the most useful resume
    text plus the structured form entries in every request so work-experience
    corrections remain grounded after recovery.
    """
    facts = str(profile_facts or "")
    resume_marker = "MY TAILORED RESUME FOR THIS JOB"
    structured_marker = "STRUCTURED RESUME ENTRIES"
    cover_marker = "MY TAILORED COVER LETTER FOR THIS JOB"
    resume_at = facts.find(resume_marker)
    structured_at = facts.find(structured_marker)
    cover_at = facts.find(cover_marker)
    chunks: list[str] = []
    if resume_at >= 0:
        resume_end = structured_at if structured_at > resume_at else cover_at
        if resume_end < 0:
            resume_end = len(facts)
        chunks.append(facts[resume_at:resume_end].strip()[:7000])
    if structured_at >= 0:
        structured_end = cover_at if cover_at > structured_at else len(facts)
        chunks.append(facts[structured_at:structured_end].strip()[:9000])
    if not chunks:
        fallback_marker = "MY RESUME (use for answering experience/skill questions):"
        fallback_at = facts.find(fallback_marker)
        if fallback_at >= 0:
            chunks.append(facts[fallback_at : fallback_at + 7000].strip())
    if not chunks:
        return ""
    return (
        "AUTHORITATIVE TAILORED RESUME FACTS FOR THIS TURN:\n"
        "Use these exact entries for every work-experience, education, project, "
        "and skills field. Replace or remove incorrect autofill; do not preserve "
        "a conflicting prefilled value.\n" + "\n\n".join(chunks)
    )


def _persistent_application_context(profile_facts: str, job_context: dict) -> str:
    """Build facts that must survive every Easy Apply/external Gemini turn."""

    def _compact_lines(value: str) -> str:
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in value.splitlines()]
        return "\n".join(line for line in lines if line)

    facts = str(profile_facts or "")
    blocks: list[str] = []
    description = str((job_context or {}).get("description") or "").strip()
    if description:
        blocks.append(
            "AUTHORITATIVE JOB DESCRIPTION FOR THIS APPLICATION:\n"
            + _compact_lines(description[:8000])
        )

    raw_marker = "RAW applicant.json DATA"
    resume_marker = "MY TAILORED RESUME FOR THIS JOB"
    raw_at = facts.find(raw_marker)
    if raw_at >= 0:
        raw_end = facts.find(resume_marker, raw_at)
        if raw_end < 0:
            raw_end = len(facts)
        raw_block = facts[raw_at:raw_end].strip()[:22000]
        # applicant.json is commonly pretty-printed. Minifying it preserves
        # every key/value while cutting browser clipboard and model input size
        # substantially on every visual turn.
        brace_at = raw_block.find("{")
        if brace_at >= 0:
            try:
                parsed, _ = json.JSONDecoder().raw_decode(raw_block[brace_at:])
                raw_block = json.dumps(
                    parsed, ensure_ascii=False, separators=(",", ":")
                )
            except Exception:
                raw_block = _compact_lines(raw_block)
        else:
            raw_block = _compact_lines(raw_block)
        blocks.append("AUTHORITATIVE APPLICANT.JSON FACTS FOR THIS TURN:\n" + raw_block)
    elif facts:
        # Older callers may provide flattened facts without the RAW marker.
        # Keep those facts present rather than assuming Gemini chat memory.
        blocks.append("AUTHORITATIVE APPLICANT FACTS FOR THIS TURN:\n" + facts[:12000])

    resume_anchor = _persistent_tailored_resume_anchor(facts)
    if resume_anchor:
        blocks.append(resume_anchor)
    # The job-finding criteria and the standing application answers must reach
    # every model turn: the model is the last step before Submit, so a rule it
    # never sees cannot be enforced anywhere else.
    try:
        from job_criteria import prompt_block as _criteria_block

        blocks.append(_criteria_block())
    except Exception:  # noqa: BLE001 - criteria text is advisory, never fatal
        pass
    return "\n\n".join(blocks)


_DEAD_SESSION_TOKENS = (
    "invalid session id",
    "no such session",
    "sessionnotcreated",
    "chrome not reachable",
    "cannot connect to chrome",
    "target window already closed",
    "chrome has crashed",
    "browser has closed the connection",
    "disconnected from the browser",
    "browser session dead",
)


def _dead_session_error(exc) -> bool:
    text = str(exc).lower()
    return any(token in text for token in _DEAD_SESSION_TOKENS)


def _switch_to_signin(driver, log=print) -> bool:
    """Leave a refused Create Account view for the saved-account Sign In view.

    Live run 2026-11-05 (Crowe Workday): the account guard refused the
    Create Account click, but nothing switched the page, so Gemini re-planned
    the same refused click for 13 turns. Workday exposes a deterministic
    `signInLink` control for "Already have an account? Sign In".
    """
    clicked = driver.execute_script(
        r"""
      var vis = e => e.getClientRects().length && !e.disabled;
      var pick = document.querySelector('[data-automation-id="signInLink"]');
      if (!pick || !vis(pick)) {
        var cands = Array.from(document.querySelectorAll('button,a,[role=button]')).filter(vis);
        pick = cands.find(e => /already have an account/i.test((e.innerText||'').trim()))
            || cands.find(e => /^(sign in|log in|login)$/i.test((e.innerText||'').trim()));
      }
      if (!pick) return '';
      pick.click();
      return (pick.innerText||'').replace(/\s+/g,' ').trim().slice(0,80) || 'Sign In';
    """
    )
    if not clicked:
        return False
    log(f"[external-auth] Create Account refused; switched to {clicked!r}.")
    return True


def _archive_submission_receipt(driver, receipt, job_context, log):
    evidence_dir = (
        Path(__file__).parent
        / "others"
        / "application_submissions"
        / str(time.time_ns())
    )
    evidence_dir.mkdir(parents=True, exist_ok=True)
    evidence = evidence_dir / "submission_result.json"
    saved = dict(
        receipt,
        job={
            key: job_context.get(key, "")
            for key in ("title", "company", "url", "source")
        },
    )
    evidence.write_text(json.dumps(saved, indent=2), encoding="utf-8")
    if receipt.get("confirmed") is True:
        callback = job_context.get("submission_callback")
        if callable(callback):
            callback(dict(receipt, evidence_path=str(evidence)))
    try:
        (evidence_dir / "confirmation.png").write_bytes(driver.get_screenshot_as_png())
    except Exception as exc:
        log(f"[receipt] Result saved; confirmation screenshot unavailable: {exc}")
    return evidence_dir


def run_visual_apply(
    driver,
    gemini_ask,
    cur_url: str,
    profile_facts: str,
    job_context: dict | None = None,
    max_turns: int = 25,
    easy_apply: bool = False,
    set_model_mode=None,
    log=print,
    applicant=None,
    reset_gemini=None,
    strict_os_actions: bool = False,
    return_on_action_failure: bool = False,
) -> str:
    """Drive an external-apply page using pure vision.

    set_model_mode: optional callable(mode:str) that switches Gemini's
        thinking level BEFORE the screenshot is captured, so the image sent
        reflects the page at send-time (the mode switch is slow Selenium UI
        clicks on the Gemini browser). No-op switch when already in `mode`.

    Returns:
        "done"     — Gemini confirmed DONE and confirmation page is visible
        "advanced" — Easy Apply mode only: modal step changed; caller should
                     return to deterministic handling
        "stuck"    — Gemini emitted STUCK or hit max_turns
        "action_failed" — strict visual-primary action failed verification;
                         caller should hand off the current page to MCP
        "fail"     — unhandled error

    Parameters mirror `run_external_apply_som` so the apply_to_job call site
    can swap one for the other behind an env flag.
    """
    _capture_label = "full-page" if easy_apply else "current-form"
    run_visual_apply.last_review_reason = ""
    log(
        f"[visual-hybrid] starting {_capture_label} screenshot + AX/CDP apply on {cur_url}"
    )
    job_context = job_context or {}
    if job_context.get("background_only"):
        driver._auto_apply_headless = True
    from external_api_planner import external_planner

    gemini_ask, _api_planner = external_planner(
        gemini_ask, easy_apply=easy_apply, log=log, prefer_browser=not easy_apply
    )
    _keep_current_job = bool(
        not easy_apply and job_context.get("keep_current_job_on_stall")
    )
    from application_outcomes import is_restricted

    if not easy_apply and is_restricted(job_context.get("company", "")):
        log(
            "[external-agent] Employer retry restriction is active; no new application request sent"
        )
        return "employer_cooldown"
    from education_consistency import source_education_records, education_issues

    _education_records = (
        source_education_records(profile_facts) if not easy_apply else []
    )
    _education_contract = (
        (
            "\nAUTHORITATIVE EDUCATION TUPLES: "
            + json.dumps(_education_records)
            + "\nKeep each school, degree and all dates together. If only one education row is present, enter the first (highest/current) record. Never combine fields from different records.\n"
        )
        if _education_records
        else ""
    )
    # The same per-turn grounding is used for LinkedIn Easy Apply and external
    # ATS forms.  A Gemini reload/new chat must never separate a screenshot
    # from its JD, applicant.json, or job-specific tailored resume.
    _persistent_facts = _persistent_application_context(profile_facts, job_context)
    if not easy_apply:
        _direct_form_contract = (
            "\nEXTERNAL APPLICATION PRIORITY: prefer resume-parsing autofill that stays on the application. "
            "If a direct form is available, skip optional third-party account-based autofill/sign-in and fill it directly. "
            "Never invent an email verification code: request verify_email when authentication is required.\n"
        )
        _persistent_facts += _direct_form_contract
        profile_facts += _direct_form_contract
        if job_context.get("source") == "gemini_web_discovery":
            _discovery_fact = (
                "\nDISCOVERY SOURCE: Gemini live web search found this direct employer posting. "
                "For how-did-you-hear questions select Search engine or Other, as offered; "
                "use Gemini web search if details are requested. Do not claim LinkedIn, an employee referral or a recruiter.\n"
            )
            _persistent_facts += _discovery_fact
            profile_facts += _discovery_fact
    _persistent_facts += _education_contract
    profile_facts += _education_contract
    _hand_ctx = {
        "education_records": _education_records,
        "upload_paths": {
            "resume": str(job_context.get("tailored_resume_path", "") or ""),
            "cover": str(job_context.get("tailored_cover_path", "") or ""),
            "combined": str(job_context.get("combined_pdf_path", "") or ""),
            "transcript": str(job_context.get("transcript_path", "") or ""),
        },
        "easy_apply": easy_apply,
        "background_only": bool(job_context.get("background_only")) or browser_scoped_only(driver),
        "strict_os_actions": strict_os_actions,
        "mcp_driver": job_context.get("mcp_driver")
        if isinstance(job_context, dict)
        else None,
        # verify verb: Gemini's connected @Gmail reads the verification email and
        # asks Gemini (text-only) what to do with its content.
        "gemini_ask": gemini_ask,
        "credential_values": _credential_values_for_applicant(applicant, cur_url),
    }
    # Input order: verified CDP/JavaScript is primary for ordinary external
    # actions, with OS mouse/keyboard as the fallback. Dropdown action=select
    # always uses _execute_cdp_dropdown_select directly.
    global _CDP_INPUT_PRIMARY
    _env_cdp = os.environ.get("AUTO_APPLY_CDP_INPUT_PRIMARY", "").strip()
    _cdp_env_forced = _env_cdp in ("0", "1")
    if browser_scoped_only(driver) or job_context.get("background_only"):
        strict_os_actions = False
        _hand_ctx["strict_os_actions"] = False
        _CDP_INPUT_PRIMARY = True
        _cdp_env_forced = True
        log("[visual] Headless mode: browser-scoped input only; desktop fallbacks disabled.")
    elif strict_os_actions:
        _CDP_INPUT_PRIMARY = False
        _cdp_env_forced = True
        log(
            "[visual] strict visual-primary mode: one current-viewport image; "
            "OS mouse/keyboard only; failed actions retry from a fresh image"
        )
    elif _cdp_env_forced:
        _CDP_INPUT_PRIMARY = _env_cdp == "1"
    elif not easy_apply:
        _CDP_INPUT_PRIMARY = True
        log(
            "[visual-cdp] external input policy: stable AX refs + verified live DOM nodes; "
            "browser-scoped input in headed and headless modes"
        )
    else:
        _CDP_INPUT_PRIMARY = bool(easy_apply)
    _cascade_decided_urls: set = set()
    history: list[dict] = []
    last_target_desc = ""
    consecutive_repeat = 0
    consecutive_failed_actions = 0
    last_url = cur_url or ""
    last_screenshot_hash = ""
    consecutive_same_screenshot = 0
    # Zoom-out bookkeeping (user 2026-06-12: "ONE zoom-out per external page,
    # not every turn — re-zooming again and again is churn and can shift the
    # OS-level click targets"). Keyed by page URL: each distinct external page
    # is zoomed ONCE (dynamic to that page's content), then kept for all of
    # that page's turns. A multi-page job (e.g. Workday autofill → Create
    # Account → form) zooms each new page once — a single per-job flag would
    # miss later pages because browser navigation resets CSS zoom.
    _zoomed_urls: set = set()
    # Deterministic prefill bookkeeping (2026-06-12 audit, user-approved):
    # fill profile-derivable fields locally ONCE per page URL before the
    # first screenshot of that page, so Gemini only plans the leftovers.
    prefilled_urls: set = set()
    # Deterministic-phase (zoom + prefill + upload) re-trigger key. Workday /
    # Greenhouse SPA forms keep the SAME URL across steps, so URL-only gating
    # ran the deterministic phase once (on the skeleton turn-1) and never again
    # after the page loaded or advanced a step. We now key it on a FORM
    # SIGNATURE (url + heading + field count) so it re-runs on every new
    # step/page and once the real fields finish rendering (user 2026-06-13).
    _last_det_sig = ""
    # The capture sweep starts from the TOP of the page/modal every turn
    # (user 2026-06-12: "scroll up to the top before starting the ss loop"),
    # EXCEPT right after Gemini's own deliberate scroll action (a >4-segment
    # page continuation must capture below, not re-shoot the top).
    last_ok_verb = ""
    consecutive_empty_replies = 0
    # Gemini UI/parse failures (reply present but no usable JSON — e.g. the live
    # 2026-06-18 "Gemini said\nPASS" with no action JSON). These are a Gemini
    # CHAT-UI problem, NOT a page captcha and NOT a real STUCK. We reload the
    # Gemini chat and re-ask, up to 3 attempts, instead of firing the captcha
    # solver (user: "captcha should not be there in easy apply ... it was a
    # problem of gemini not for web action ... add reload and send again, total
    # 3 attempts").
    consecutive_parse_failures = 0
    # Pages / Easy-Apply modal steps we have already scroll-topped. We scroll
    # to the top ONLY for the FIRST screenshot of each page / modal step (user
    # 2026-06-13: "only scroll up for the first ss of the web page; after that
    # only scroll up when Gemini says"). A new external URL or a new modal step
    # signature is a new key and earns ONE scroll-top; everything else holds the
    # current scroll so we never fight Gemini's own scrolling.
    _scrolled_top_keys: set = set()

    # Full-page (multi-segment) capture runs by default for speed, but AUTO-
    # DEGRADES to one-screenshot-per-prompt the moment its scroll-restore proves
    # unreliable on this page (user 2026-06-18: "I'd prefer multiple screenshots
    # ... but if it fails and is not reliable then I'm ok with one ss per prompt
    # — slow but works"). `_fullpage_runtime` starts from the env flag and is
    # turned OFF (per-run) when a segment scroll-back fails to land OR a
    # multi-image prompt comes back empty, so a hostile page (Workday scroll-
    # jacking, or Gemini choking on too many images) transparently switches to
    # the reliable single-screenshot-per-prompt loop instead of stalling/
    # skipping the job. Mode-aware: external uses _FULLPAGE_ENABLED, Easy Apply
    # uses _EA_FULLPAGE_ENABLED (user 2026-06-18 "do for easy apply as well").
    _fullpage_runtime = {
        "on": bool(easy_apply and _EA_FULLPAGE_ENABLED)
    }
    _controller = None if easy_apply else ExternalAgentController()
    _progress_monitor = None if easy_apply else FormProgressMonitor()
    _hand_ctx["external_observation_broker"] = _controller is not None
    _external_document_attempts = set()
    from external_deterministic import first_pass, source_facts, unconfirmed_visa_eligibility

    _deterministic_attempts = set()
    _deterministic_feedback = []
    _applicant_data = getattr(applicant, "data", {})
    _deterministic_facts = (
        source_facts(
            _applicant_data if isinstance(_applicant_data, dict) else {},
            _hand_ctx["upload_paths"].get("resume", ""),
            _hand_ctx["upload_paths"].get("cover", ""),
        )
        if not easy_apply
        else {}
    )
    _missing_field_recoveries = set()
    _error_repair_attempts = 0
    _blocked_dropdown = None
    _relocation_preference = (
        getattr(applicant, "answers", lambda: {})().get("willing_to_relocate")
        if applicant is not None
        else None
    )
    if _relocation_preference is None and applicant is not None:
        _relocation_preference = getattr(applicant, "preferences", lambda: {})().get(
            "relocation"
        )
    _email_recovery = None
    _local_signup_started = False
    from email_verification_recovery import EmailVerificationRecovery

    _email_recovery = job_context.get(
        "email_verification_recovery"
    ) or EmailVerificationRecovery(
        job_context.get("company", ""),
        job_context.get("url") or cur_url,
        (_hand_ctx.get("credential_values") or {}).get("{{LOGIN_EMAIL}}", ""),
        log=log,
        gemini_ask=gemini_ask,
    )
    _hand_ctx["email_verification_recovery"] = _email_recovery
    if _controller is not None:
        _fullpage_runtime["on"] = False
        log(
            "[external-agent] observation broker enabled: current viewport, bounded plans, no script actions"
        )

    # Account-created tracking (user 2026-06-27): once Gemini creates an
    # account on an external site, subsequent turns get a feedback line
    # telling it to sign in instead of sign up.
    _account_created = False
    # Deterministic auth policy. Saved credentials always get one login
    # attempt; rejection routes to Forgot Password. With no saved credential,
    # create an account; an already-existing-account response also routes to
    # Forgot Password. Gemini receives this state every turn but cannot choose
    # the opposite branch.
    _auth_saved = _has_saved_site_credential(cur_url)
    _auth_create_attempted = bool(_auth_saved)
    # A saved credential does NOT prove the employer account still exists.
    # When the reset request itself is refused with a "no account" error, this
    # flag lets the controller fall back to account creation with the fresh
    # password instead of parking a recoverable application.
    _auth_force_create = False
    _auth_force_reset = False
    _auth_reset_in_progress = False
    _auth_reset_form_seen = False
    _auth_reset_saved = False
    _auth_reset_password = ""
    _auth_reset_link_opened = False
    _auth_reset_link_checked_at = 0.0
    _auth_reset_links_seen: set[str] = set()
    # Workday mounts inactive auth panels under the active one. If a panel is
    # still misdetected as a recovery form, returning to sign-in must be
    # bounded: otherwise the guard clicks Sign In every turn forever
    # (Tencent 2026-11-09: turns 566-1423).
    _auth_signin_return_attempts = 0
    _auth_signin_return_url = ""
    # Workday create-account pages hide the native checkbox at opacity:0 and
    # cover the submit button with a click_filter overlay, so coordinate
    # clicks are refused. Submit deterministically, but cap the attempts so a
    # rejected form cannot loop forever (live 2026-11-05, Crowe).
    _auth_create_submits = 0
    _AUTH_CREATE_SUBMIT_CAP = 2
    _auth_signup_policy_retry_used = False
    _auth_base_signup_password = (_hand_ctx.get("credential_values") or {}).get(
        "{{NEW_ACCOUNT_PASSWORD}}", ""
    )
    # Per-phase recovery submits. Workday keeps the Forgot Password form on
    # screen after accepting the email, so resubmitting it every turn gets
    # rate-limited and then refused (live 2026-11-06, Crowe). Send the email
    # request once, then wait for the Gmail link.
    _auth_recovery_submits = {"email": 0, "new_password": 0}
    _auth_reset_transient_at = 0.0
    _auth_reset_last_request_at = 0.0
    _auth_reset_requests_total = 0
    # Workday answers a rate-limited reset request with "Failed to initiate
    # password reset". That is transient, but the 120s cooldown used to re-arm
    # the submit forever: Tencent 2026-11-08 sent 5 requests with no mail and
    # never stopped. Cap both performed requests and re-arm rounds, then park
    # the job for human account recovery instead of looping.
    _AUTH_RESET_REQUEST_CAP = 3
    _auth_reset_retry_rounds = 0

    # Error-recovery tracking: if Gemini's reply or the page itself shows a
    # "something went wrong" error, reload the page and re-ask. Counted per
    # job so repeated errors eventually give up.
    _error_reload_count = 0
    MAX_ERROR_RELOADS = 3
    # A verification code the bot cannot read (no connected Gmail, or SMS)
    # never becomes available, so retrying the same screen burns turns until
    # max_turns. Live run 2026-11-02: PathAI looped on verify_email. Give up
    # after two attempts and report STUCK so the job is queued for triage.
    _verify_email_failures = 0
    MAX_VERIFY_EMAIL_FAILURES = 2
    # Proactive CAPTCHA sweep: a visible challenge blocks every field action,
    # and Gemini does not always emit the `captcha` verb. Try the local solver
    # before spending a planning turn on a form it cannot fill.
    _proactive_captcha_attempts = 0
    # One proactive pass is enough: a second identical attempt cannot flip a
    # checkbox the first one failed to flip, and each pass costs minutes.
    MAX_PROACTIVE_CAPTCHA_ATTEMPTS = 1
    # "How did you hear about us?" answers: LinkedIn only when the employer
    # actually offers it, capped so a missing option cannot loop (user 2026-11-08).
    _source_dropdown_attempts: dict = {}
    # keep_current_job_on_stall makes the turn loop infinite by design, so one
    # form that never commits progress (live run 2026-11-03: Nuro sat at
    # filled=1 required-missing=0 for 52 turns / 8+ minutes) would never end.
    _stall_events = 0
    _browser_target_failures = 0
    _browser_target_api_used = False
    _browser_first = not easy_apply and getattr(gemini_ask, "browser_first", False) is True
    _accessibility_first = _browser_first and callable(getattr(gemini_ask, "plan_from_accessibility", None))
    _browser_protocol_failures = 0
    _external_result_ready_at = None
    _failed_field_plans = {}
    _api_field_attempts = {}
    _api_field_feedback = {}
    _rejected_field = None
    _positioned_fields = set()

    def remember_field_rejection(url, field, reason):
        nonlocal _rejected_field
        if not field:
            return
        if (
            _rejected_field
            and _rejected_field["url"] == url
            and matches_focused_field(_rejected_field["field"], field["label"], field.get("id"))
        ):
            _rejected_field["reason"] = reason
        else:
            _rejected_field = {"url": url, "field": field, "reason": reason, "retried": False}

    def remember_action_rejection(url, focus, state, action, reason):
        if focus is None:
            wanted = _external_target_label(action.get("target_desc", ""))
            matches = [
                row for row in state.get("fields", [])
                if wanted and _external_target_label(row.get("label", "")) == wanted
            ]
            if len(matches) == 1:
                focus = {**matches[0], "unique_label": True}
        detail = " ".join(reason.split())[:300]
        remember_field_rejection(url, focus, detail)
        _controller.record_tool_result("rejected", detail)

    _form_prompt_sent = False
    import itertools

    night_deadline = time.monotonic() + 600 if os.environ.get("AUTO_APPLY_NIGHT") == "1" else None
    _turns = itertools.count(1) if _keep_current_job else range(1, max_turns + 1)
    for turn in _turns:
        log(f"[visual] === turn {turn} ===")
        if not easy_apply:
            from external_application_replay import observed_submission_receipt

            _existing_receipt = observed_submission_receipt(
                driver, job_context.get("url") or cur_url
            )
            if _existing_receipt:
                _archive_submission_receipt(driver, _existing_receipt, job_context, log)
                log(
                    "[receipt] Employer already confirms this application; skipping form actions."
                )
                return "done"
        if night_deadline is not None and time.monotonic() >= night_deadline:
            log("[external-recovery] Application reached the overnight time limit; saving it for review.")
            return "stuck"

        # 1. EYE — capture viewport screenshot
        if not job_context.get("background_only"):
            eas._foreground_browser_global(driver)
        try:
            _hand_ctx["credential_values"] = _credential_values_for_applicant(
                applicant, driver.current_url or cur_url
            )
            if _auth_reset_password:
                _hand_ctx["credential_values"]["{{NEW_ACCOUNT_PASSWORD}}"] = (
                    _auth_reset_password
                )
        except Exception:
            pass
        if turn == 1:
            # Handoff settle: the deterministic flow (easy apply) or the
            # caller's navigation (external) may have just mutated the page;
            # wait until it is quiet so the FIRST screenshot is stable too.
            # FAST cap (user 2026-06-13: keep the loop fast) — this is a local
            # handoff mutation that settles quickly, and the every-turn pre-shot
            # settle below (after readyState=complete) is the authoritative
            # freshness gate, so the full page-change cap here was redundant.
            _settle_after_action(driver, _FAST_ACTION_SETTLE_SECONDS)
        if easy_apply and turn == 1:
            _scroll_easy_apply_modal_to_top(driver)
        elif turn == 1 and not strict_os_actions:
            # If the application form is embedded in a CROSS-ORIGIN iframe
            # (Skydio→Ashby, etc.), navigate the tab straight to that form so
            # it becomes a same-origin TOP-LEVEL page. Otherwise the parent
            # page can't see inside the frame, every elementFromPoint hit-test
            # returns the <iframe>, and OS click/paste/type abort before any
            # real input fires (user 2026-06-15). Once top-level, OS-level
            # input works normally on the external site.
            try:
                if _maybe_enter_embedded_ats_iframe(driver, log):
                    last_url = driver.current_url or last_url
                    _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
                else:
                    from external_job_navigation import known_application_url, load_job_page

                    route = known_application_url(cur_url)
                    if (route and route == known_application_url(driver.current_url)
                        and not _job_unavailable(driver) and not _cloudflare_interstitial(driver)):
                        load_job_page(driver, route, timeout=20, log=log)
                        last_url = driver.current_url or last_url
                        log("[navigation] Opened the ATS application route for the same posting.")
                        _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
            except Exception:
                pass
            # User 2026-06-11: "always scroll up before starting OS level or
            # any action that requires Gemini" — the run begins at the page
            # TOP so the first screenshot shows the form from the start
            # (pre-form CTA hops can leave the page scrolled anywhere).
            try:
                driver.execute_script(
                    "window.scrollTo({top: 0, left: 0, behavior: 'instant'});"
                )
                log("[visual] turn 1 — scrolled page to top before first screenshot")
            except Exception:
                pass
            # Auto-dismiss cookie/consent banners before Gemini sees the page
            # (user 2026-06-27: "add deterministic click accept to accept
            # cookies popup"). Runs once per page URL.
            try:
                _auto_accept_cookie_banners(driver, log=log)
            except Exception:
                pass
            # Job-description pages only (no visible form): surface the
            # Apply CTA in the FIRST screenshot instead of letting Gemini
            # scroll-hunt for it. SKIP in full-page mode — the segment sweep
            # captures the whole page anyway, so the pre-scroll only added a
            # wasted down+up scroll before the sweep (user 2026-06-12:
            # "first change thinking mode if needed, then zoom out, then ss").
            if easy_apply or not _FULLPAGE_ENABLED:
                _scroll_apply_cta_into_view(driver, log)

        # NOTE: the screenshot is captured LATER, right before the Gemini ask
        # (after the thinking-mode switch), so the image is fresh at send
        # time rather than stale by the seconds the mode switch takes.
        png_b64 = ""

        # Post-submit spam/error rejection takes precedence over everything.
        if (not easy_apply) and _submission_rejected(driver):
            log(
                "[visual] submission REJECTED (spam/error banner) — recording "
                "host for stealth and returning rejected"
            )
            _record_spam_host(driver, log)
            return "submission_rejected"
        # The external posting is gone (expired / filled / taken down) — there
        # is nothing to apply to (user 2026-06-12, BMW "job is not available").
        # End now: caller saves to failed jobs and dismisses it on LinkedIn,
        # instead of Gemini bouncing back to the LinkedIn tab forever.
        if (not easy_apply) and _job_unavailable(driver):
            log(
                "[visual] external posting is UNAVAILABLE (expired/filled/"
                "removed) — returning job_unavailable for failed-jobs handling"
            )
            return "job_unavailable"
        # Fast confirmation check before bothering Gemini.
        if _looks_like_done(driver):
            log("[visual] confirmation page detected before Gemini turn — DONE")
            return "done"

        # Proactive CAPTCHA sweep (user 2026-11-03: use the local captcha code
        # when a challenge appears). A visible widget blocks every field
        # action, and Gemini does not always report the `captcha` verb, so
        # detect and solve it here before planning the form.
        if _proactive_captcha_attempts < MAX_PROACTIVE_CAPTCHA_ATTEMPTS:
            try:
                import captcha_solver as _cs_probe

                _cap_present = bool(_cs_probe._visible_captcha_present(driver))
            except Exception:
                _cap_present = False
            if _cap_present and not easy_apply and browser_scoped_only(driver):
                run_visual_apply.last_review_reason = "Employer CAPTCHA requires manual verification."
                log("[visual] Employer CAPTCHA requires manual verification; parking the application.")
                return "captcha_required"
            if _cap_present:
                _proactive_captcha_attempts += 1
                log(
                    "[visual] visible CAPTCHA on the page — running the local "
                    "solver before planning"
                )
                if _try_captcha_solver(driver, log, rounds=1, fast=True):
                    log("[visual] captcha cleared — re-observing the page")
                    _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
                    continue
                log(
                    "[visual] local captcha solver did not clear it; continuing "
                    "to Gemini"
                )

        # Deterministic source answer: LinkedIn when the employer offers it;
        # otherwise the closed dropdown is left untouched for Gemini.
        if not easy_apply and not job_context.get("dry_run"):
            try:
                _answer_source_dropdown_with_linkedin(
                    driver, log=log, attempted=_source_dropdown_attempts
                )
            except Exception as _src_exc:
                log(f"[source-dropdown] helper skipped: {_src_exc}")

        easy_step_before = ""
        if easy_apply:
            easy_step_before = _easy_apply_step_signature(driver)
            if easy_step_before:
                log(f"[visual] easy-apply step before: {easy_step_before[:180]}")

        # 2. BRAIN — Gemini decides next action
        feedback_lines: list[str] = []
        if _auth_force_reset or _auth_reset_in_progress:
            feedback_lines.append(
                "AUTH STATE (controller-enforced): PASSWORD RESET REQUIRED. "
                "Use Forgot Password / reset flow and {{NEW_ACCOUNT_PASSWORD}}. "
                "Do not click Create account and do not retry the old password."
            )
        elif _auth_force_create:
            feedback_lines.append(
                "AUTH STATE (controller-enforced): NO ACCOUNT FOUND for "
                "{{LOGIN_EMAIL}} (the password reset was refused). Create the "
                "account now with {{LOGIN_EMAIL}} and {{NEW_ACCOUNT_PASSWORD}}. "
                "Do not use Forgot Password again and do not reuse the old password."
            )
        elif _auth_saved:
            feedback_lines.append(
                "AUTH STATE (controller-enforced): SAVED SITE CREDENTIAL FOUND. "
                "Sign in with {{LOGIN_EMAIL}} and {{SITE_PASSWORD}}. If rejected, "
                "use Forgot Password. Never click Create account."
            )
        else:
            feedback_lines.append(
                "AUTH STATE (controller-enforced): NO SAVED SITE CREDENTIAL. "
                "Create an account with {{LOGIN_EMAIL}} and "
                "{{NEW_ACCOUNT_PASSWORD}}. If the account/email already exists, "
                "return to sign in and use Forgot Password."
            )
        if history:
            recent = history[-5:]
            feedback_lines.append("Your recent actions (most recent last):")
            for h in recent:
                feedback_lines.append(
                    f"  • turn {h['turn']}: {h['action']} target={h.get('target_desc', '?')!r} "
                    f"result={h.get('result', '?')[:80]}"
                )
            if not easy_apply and any(h.get("ok") is False for h in recent):
                feedback_lines.append("HEADLESS RECOVERY: Re-observe the page and correct the browser/CDP target; desktop input is disabled. Use method=cdp only." if browser_scoped_only(driver) or job_context.get("background_only") else ('INPUT RECOVERY: If browser/CDP input failed, use method="os" on the '
                    "same verified field from this fresh screenshot in headed mode. Do not skip the job. "
                    "Keep source-backed school, credential and required-field checks. For a dropdown, "
                    "open it with an OS click and inspect its actual choices. OS desktop input is "
                    "unavailable in headless mode; request headed mode if browser recovery cannot work."))
        if consecutive_repeat >= 2:
            feedback_lines.append("HEADLESS RECOVERY: Re-observe the page and correct the browser/CDP target; desktop input is disabled. Use method=cdp only." if browser_scoped_only(driver) or job_context.get("background_only") else (f"WARNING: you repeated the same action {consecutive_repeat} "
                f"times with no page change. Pick a DIFFERENT action this turn. "
                f"If the failure names CDP, retry the same target with "
                f'"method":"os" (coordinates, no ref); if it names OS/SendInput, '
                f'retry with "method":"cdp" (ref + coordinates).'))
        if consecutive_repeat >= 3 and not _keep_current_job:
            # Escalate to STUCK (user 2026-06-13: "if it can't perform the same
            # action, Gemini should say STUCK — it didn't earlier when it kept
            # failing to select a dropdown"). The standing rule is that only
            # Gemini's explicit STUCK verb ends a run, so we must TELL it to
            # emit STUCK rather than silently looping.
            feedback_lines.append(
                f"STOP: this exact action has now FAILED {consecutive_repeat} "
                f"times — it is not working. Either (a) try a genuinely "
                f"different approach (different field, scroll to it first, a "
                f"different action type), or (b) if you cannot make progress, "
                f'return exactly {{"actions":[{{"action":"stuck",'
                f'"reasoning":"<why this field/action cannot be '
                f'completed>"}}]}}. Do NOT repeat the same failing action '
                f"again."
            )
        if _account_created:
            feedback_lines.append(
                "NOTE: An account was already created earlier. If the page "
                "shows a sign-up / register / create-account screen, use "
                "'Sign in' or 'Log in' (the account already exists). Do "
                "NOT try to create a new account. Look for a 'Sign in' "
                "link/button and click it, or use 'Continue with Google' "
                "if available."
            )
        if _error_reload_count > 0:
            feedback_lines.append(
                f"NOTE: The previous page showed an error and was reloaded "
                f"({_error_reload_count}/{MAX_ERROR_RELOADS} reloads used). "
                f"Try a slightly different approach this turn."
            )

        try:
            _vw = driver.execute_script("return window.innerWidth;") or 0
            _vh = driver.execute_script("return window.innerHeight;") or 0
        except Exception:
            _vw, _vh = 0, 0
        _job_extra: list[str] = []
        _desc = str(job_context.get("description", "") or "").strip()
        if _desc:
            _job_extra.append("JOB DESCRIPTION / POSTING TEXT:\n" + _desc[:4000])
        _page_text = str(job_context.get("current_page_text", "") or "").strip()
        if _page_text:
            _job_extra.append(
                "CURRENT APPLICATION PAGE TEXT (secondary to screenshot for coordinates):\n"
                + _page_text[:2500]
            )
        _resume_path = str(job_context.get("tailored_resume_path", "") or "").strip()
        _cover_path = str(job_context.get("tailored_cover_path", "") or "").strip()
        _combined_path = str(job_context.get("combined_pdf_path", "") or "").strip()
        if easy_apply and (_resume_path or _cover_path or _combined_path):
            _job_extra.append(
                "TAILORED DOCUMENT FILES FOR THIS JOB:\n"
                f"  Tailored resume PDF: {_resume_path or 'N/A'}\n"
                f"  Tailored cover PDF: {_cover_path or 'N/A'}\n"
                f"  Combined PDF: {_combined_path or 'N/A'}"
            )
        elif not easy_apply:
            document_kinds = [kind for kind, path in _hand_ctx["upload_paths"].items() if path]
            _job_extra.append(
                "LOCAL DOCUMENTS AVAILABLE: " + (", ".join(document_kinds) or "none")
                + '. For an upload action put only the document kind in "file". '
                "The browser resolves the saved PDF locally."
            )
        if easy_apply:
            _job_extra.append(
                "LINKEDIN EASY APPLY RAW-SCREENSHOT MODE:\n"
                "  - You are the only fallback after deterministic local fill.\n"
                "  - Use visual x/y with OS input; dropdown select uses CDP/JS.\n"
                "  - Applicant facts below include raw applicant.json plus the "
                "RCM-tailored resume and cover letter text for this exact job.\n"
                "  - For Additional/Screening questions, answer from applicant.json "
                "first and the tailored resume/cover letter second.\n"
                "  - When Next/Review advances the modal, local code will switch "
                "back to deterministic automatically."
            )

        # Snapshot every open tab so Gemini can spot extras + drive
        # switch_tab / close_tab. The screenshot only shows the active tab,
        # so without this list Gemini cannot reason about tabs at all.
        try:
            _open_tabs = _list_open_tabs(driver)
        except Exception:
            _open_tabs = []
        _tabs_block = _format_open_tabs(_open_tabs)
        # Explicit leftover empty-field list (label + kind + normalized x,y) so
        # Gemini targets the fields the deterministic prefill could not handle
        # without having to re-discover them from the screenshot (user
        # 2026-06-13: hybrid deterministic-fill → leftover fields → Gemini).
        _empty_fields_block = (
            _remaining_empty_fields_block(driver)
            if easy_apply or _fullpage_runtime["on"]
            else ""
        )
        _strict_prompt = (
            "\nSTRICT EXECUTION MODE: use the visible screenshot and return actions "
            "top-to-bottom in exact execution order. Do not request or assume "
            "MCP or Playwright. Normal controls use real OS mouse/keyboard; "
            "dropdown action=select is the sole verified CDP/JavaScript exception. "
            "If an action "
            "fails, use the fresh screenshot and try a different visible OS "
            "interaction. Return STUCK only when the page is genuinely blocked.\n"
            if strict_os_actions
            else ""
        )

        # Light prompts: send the oversized full contract once. Every later
        # turn already carries the compact authoritative JD + applicant.json +
        # tailored-resume capsule, so the former every-8th full resend only
        # duplicated tens of thousands of characters and delayed both Easy
        # Apply and external ATS actions.
        _light_prompts = os.environ.get("AUTO_APPLY_VISUAL_LIGHT_PROMPT", "1") != "0"
        _full_prompt_turn = (
            _api_planner
            or not _light_prompts
            or (turn == 1 if easy_apply else not _form_prompt_sent)
            or bool(_email_recovery and _email_recovery.needs_form_prompt)
        )
        if _full_prompt_turn:
            _browser_scoped = browser_scoped_only(driver) or job_context.get("background_only")
            if not easy_apply:
                _sequence_rule = "Return exactly one action in the actions array. Wait for its verified result and a fresh screenshot."
            else:
                _sequence_rule = (
                    "Batch safe actions on the current screen and put page-changing actions last."
                    if _browser_scoped else _EASY_ACTION_SEQUENCE
                )
            prompt = (
                (_HEADLESS_PROMPT_HEADER if _browser_scoped else _PROMPT_HEADER)
                .replace("{action_sequence_rule}", _sequence_rule)
                .replace('Return exactly one JSON object {"actions":[...]} without markdown or prose.',
                         "Use the browser tool protocol below." if not easy_apply else
                         'Return exactly one JSON object {"actions":[...]} without markdown or prose.')
                + _strict_prompt
                + "\n\nJOB:\n"
                + (
                    f"  Title: {job_context.get('title', '')}\n"
                    f"  Company: {job_context.get('company', '')}\n"
                    f"  URL: {cur_url}\n"
                )
                + ("\n" + "\n\n".join(_job_extra) + "\n" if _job_extra else "")
                + "\n"
                + _tabs_block
                + "\n"
                + (("\n" + _empty_fields_block + "\n") if _empty_fields_block else "")
                + "\nAPPLICANT FACTS:\n"
                + profile_facts
                + "\n\nAUTH CREDENTIAL TOKENS:\n"
                + _credential_token_prompt()
                + "\nAUTH PRIORITY: obey the controller-enforced AUTH STATE "
                "included below. Saved credentials come first; a rejected saved "
                "password must go to Forgot Password, never Create account.\n"
                + (
                    f"\n\nVIEWPORT: the screenshot covers a browser viewport of "
                    f"{_vw} x {_vh} CSS pixels. Remember to return coords in the "
                    f"NORMALIZED 0..1000 range, NOT raw pixels.\n"
                    if _vw and _vh
                    else ""
                )
                + ("\n\n" + "\n".join(feedback_lines) if feedback_lines else "")
                + f"\n\nTURN: {turn} / {max_turns}\n"
                + "The image is captured from the actual user-visible left browser "
                "viewport, so native overlays may be visible. Use dismiss or press "
                "for those overlays."
                + (" Batch all safe visible actions top-to-bottom.\n" if easy_apply else "\n")
                + ("Return ONE JSON object with an actions array only (no markdown fences, no prose)."
                   if easy_apply else "Use the browser tool protocol below.")
            )
        else:
            prompt = (
                "Continue the SAME job application. All rules, applicant "
                "facts, job context and tailored-document info from my most "
                "recent full instruction message in this chat (the one "
                "starting 'You are filling a job application') still apply.\n"
                "A FRESH screenshot of the current browser viewport is "
                "attached — it is the source of truth.\n"
                + _strict_prompt
                + ('Reply with EXACTLY ONE JSON object {"actions":[...]}: up to 12 ordered safe actions. '
                   "Batch visible fields and put page-changing actions last.\n" if easy_apply else
                   "Return one action for the current observation using the browser tool protocol below.\n")
                + "Verbs: click, paste/type (text inputs), select (dropdowns/"
                "comboboxes — use the exact option from EMPTY FIELDS; the "
                "driver uses verified CDP/JS), scroll (scroll_direction up|"
                "down + scroll_amount pixels + scroll_target "
                "modal|page), key, upload (file: resume|cover|combined|"
                "transcript — NEVER click upload buttons; PREFER autofill-"
                "with-resume zones; if BOTH an autofill zone AND a separate "
                "Resume field exist, upload resume to BOTH), "
                "verify (channel: email|sms — code/"
                "magic-link pages; the hand reads the inbox itself, never "
                "type a guessed code), switch_tab, open_tab (absolute URL), "
                "close_tab, reload "
                "(refresh page), back (navigate back), forward (navigate "
                "forward), navigate (type/paste URL in address bar — "
                "use 'url' field), dismiss (Escape closes a visible popup), "
                "press (key field), done "
                "(only when a submitted/confirmation page is visible), "
                "stuck, captcha (return captcha — NOT stuck — for any "
                "CAPTCHA / 'tap on things' / reCAPTCHA / Arkose / FunCaptcha "
                "challenge; a local solver handles it). Login walls: PREFER "
                "Continue-with-Google.\n"
                "x,y NORMALIZED 0..1000 within the screenshot. NEVER use "
                "click/type/paste for a dropdown or its open menu option; "
                "return action=select on the closed field with the exact "
                "option text.\n"
                "NEVER put trailing commas after values in text/key fields.\n"
                + ("Never give a lone click (checkbox/radio excepted); pair it with a fill.\n"
                   if easy_apply else "")
                + "EEO/self-id questions (gender/race/veteran/disability): "
                "pick the decline option ('Decline to self-identify' / "
                "'Prefer not to say') when offered; otherwise answer ONLY "
                "from APPLICANT FACTS (race=Asian → 'Asian'/'Asian Indian', "
                "NEVER 'White'). Never guess demographics.\n"
                "Work auth (F-1 student): authorized to work in US = YES; "
                "needs future visa sponsorship = YES (BOTH yes is correct); "
                "US citizen/permanent resident = NO. Never assume "
                "citizenship.\n"
                + ("\n" + _persistent_facts + "\n" if _persistent_facts else "")
                + "\n"
                + _tabs_block
                + "\n"
                + (("\n" + _empty_fields_block + "\n") if _empty_fields_block else "")
                + (f"VIEWPORT: {_vw} x {_vh} CSS pixels.\n" if _vw and _vh else "")
                + ("\n" + "\n".join(feedback_lines) + "\n" if feedback_lines else "")
                + f"\nTURN: {turn} / {max_turns}"
            )

        if browser_scoped_only(driver) or job_context.get("background_only"):
            prompt += (
                "\nHEADLESS INPUT POLICY: All images and actions are browser-scoped. "
                "Use method=cdp only. Native desktop overlays, keyboard, mouse, clipboard "
                "and OS fallbacks are unavailable, including after browser/CDP failures."
            )

        # Log page state going into Gemini so we can compare against reply.
        try:
            cur_url_in = driver.current_url
            page_title = driver.execute_script("return document.title;") or ""
            scroll_y = driver.execute_script("return window.scrollY;") or 0
            log(
                f"[visual] page state in: url={_short_url(cur_url_in)!r} title={page_title[:60]!r} "
                f"scrollY={scroll_y}"
            )
        except Exception:
            pass

        try:
            # Browser auto-apply is pinned to full Gemini 3.6 Flash. Do not
            # select Extended thinking and do not use the ambiguous
            # Standard/Fast chip: in the current Gemini UI that chip can match
            # the 3.5 Flash-Lite model row (live run 2026-09-17).
            model_mode = "standard"
            if set_model_mode is not None:
                try:
                    set_model_mode(model_mode)
                except Exception as _mm_exc:
                    log(
                        f"[visual] model-mode pre-switch failed (continuing): {_mm_exc}"
                    )
            # Ensure the JOB page is fully LOADED and SETTLED right before the
            # capture EVERY turn (not just turn 1). After a navigation or a
            # new-tab open, the previous turn's load-wait may have finished
            # before the new page rendered — without this, the screenshot
            # captured the PREVIOUS page. User 2026-06-11: settle then SS so
            # Gemini sees the newly loaded page, not the old one.
            _wait_for_page_load(
                driver, timeout_s=8.0, log=log, label=f"turn {turn} pre-shot"
            )
            if (
                _controller is not None
                and browser_scoped_only(driver)
                and _cloudflare_interstitial(driver)
            ):
                run_visual_apply.last_review_reason = (
                    "Cloudflare verification remains visible after the page-load wait."
                )
                log("[external-agent] Cloudflare verification required; pausing before asking Gemini.")
                return "needs_user"
            # _wait_for_page_load above already confirmed readyState=complete,
            # so the page is LOADED. This pre-shot settle only needs to catch
            # brief post-load reflow, so use the FAST cap (not the 2.0s
            # page-change cap): the adaptive settle still returns the instant
            # the DOM goes quiet (~150ms) on a calm page, but a page that keeps
            # mutating (spinners/ads/polling) no longer holds the screenshot for
            # up to 2s. User 2026-06-13: "as soon as page is loaded at settle,
            # immediately send the screenshot to Gemini — make the loop fast".
            _settle_after_action(driver, _FAST_ACTION_SETTLE_SECONDS)
            # AUTH STATE MACHINE — runs before prefill and before Gemini sees
            # the page, so a rejected saved password can never be followed by
            # an incorrect Create Account decision.
            #
            # Headless runs set AUTO_APPLY_BROWSER_ONLY=1, which used to skip
            # this whole block. That left Workday auth loops (NVIDIA, Crowe)
            # with no bad-login detection, no Forgot Password, and no
            # account-creation fallback. The block is safe headless because
            # every click helper below switches to CDP input when there is no
            # desktop window to target.
            _auth_browser_only = bool(job_context.get("background_only"))
            if (
                not easy_apply
                and not job_context.get("dry_run")
                and job_context.get("auto_submit", True)
            ):
                _auth_url, _auth_text = _auth_page_snapshot(driver)
                if (
                    _auth_create_submits
                    and not _auth_signup_policy_retry_used
                    and not _auth_reset_in_progress
                    and _registration_form_present(driver)
                ):
                    from account_manager import _detect_form_errors, password_policy_rejected, pick_password

                    _policy_error = _detect_form_errors(driver)
                    if password_policy_rejected(_policy_error):
                        _auth_signup_policy_retry_used = True
                        _fallback_password = pick_password(
                            _policy_error, base=_auth_base_signup_password,
                        )
                        if _fallback_password:
                            _hand_ctx["credential_values"]["{{NEW_ACCOUNT_PASSWORD}}"] = _fallback_password
                            _auth_force_create = True
                            _auth_create_attempted = False
                            log("[visual-auth] Retrying signup once with a locally generated password.")
                # Carry the per-host reset-request total across the outer
                # recovery retries; a retry must not re-send the whole cap.
                _auth_host = urlparse(_auth_url).netloc.lower()
                if _auth_host:
                    _auth_reset_requests_total = max(
                        _auth_reset_requests_total,
                        _AUTH_RESET_REQUEST_TOTALS.get(_auth_host, 0),
                    )
                    _human_block = human_recovery_reason(_auth_host)
                    if _human_block:
                        run_visual_apply.last_review_reason = _human_block
                        log(
                            "[visual-auth] employer needs human recovery; "
                            f"parking without another attempt ({_auth_host}). "
                            "Delete "
                            f"others/{_AUTH_HUMAN_RECOVERY_PATH.name} to retry."
                        )
                        return "stuck"
                if _has_saved_site_credential(_auth_url):
                    _auth_saved = True
                # A signed-in dashboard proves the auth problem is solved. Clear
                # every recovery flag so a later rejected login starts clean.
                _auth_signed_in = bool(
                    re.search(
                        r"/(userhome|home|dashboard|my-?applications)\b",
                        _auth_url,
                        re.I,
                    )
                ) or any(
                    phrase in _auth_text
                    for phrase in (
                        "sign out",
                        "my applications",
                        "view application",
                        "my profile",
                    )
                )
                if _auth_signed_in and (
                    _auth_force_create or _auth_force_reset or _auth_reset_in_progress
                ):
                    _auth_force_create = False
                    _auth_force_reset = False
                    _auth_reset_in_progress = False
                    _auth_reset_form_seen = False
                    _auth_reset_link_opened = False
                    _auth_create_attempted = True
                    if _auth_host:
                        _AUTH_RESET_REQUEST_TOTALS.pop(_auth_host, None)
                        _save_reset_request_totals(_AUTH_RESET_REQUEST_TOTALS)
                        clear_human_recovery_host(_auth_host)
                    _auth_reset_requests_total = 0
                    log("[visual-auth] signed in; cleared recovery flags")
                # Workday's auth chooser (live 2026-11-06, NVIDIA) shows only
                # Google / LinkedIn / "Sign in with email" with NO inputs.
                # Planner fallbacks often cannot ground that button, so open
                # the email form deterministically instead of burning turns.
                if (
                    _auth_saved
                    and not _auth_force_reset
                    and not _auth_reset_in_progress
                    and not _auth_force_create
                    and any(
                        word in (driver.title or "").strip().lower()
                        for word in ("sign in", "sign-in", "login", "log in")
                    )
                ):
                    try:
                        # Any visible input means the email form is already
                        # open. Workday's input may expose only
                        # data-automation-id, so name/id/placeholder matching
                        # missed it and re-clicked the chooser every turn.
                        _visible_email_fields = driver.execute_script(
                            "return Array.from(document.querySelectorAll('input'))"
                            ".filter(e=>e.getClientRects().length&&!e.disabled&&"
                            "String(e.type||'').toLowerCase()!=='hidden').length;"
                        )
                    except Exception:
                        _visible_email_fields = 1
                    if not int(
                        _visible_email_fields or 0
                    ) and _click_visible_auth_control_os(
                        driver,
                        ("sign in with email", "continue with email", "use email"),
                        log=log,
                        browser_only=_auth_browser_only,
                    ):
                        log("[visual-auth] opened the email sign-in form")
                        continue
                _bad_login = any(
                    phrase in _auth_text
                    for phrase in (
                        "incorrect email or password",
                        "incorrect password",
                        "invalid email or password",
                        "invalid credentials",
                        "unable to sign in",
                        # Workday's exact wording (live 2026-11-06, NVIDIA):
                        # "You may have entered the wrong email address or
                        # password or your account might be locked."
                        "wrong email address or password",
                        "wrong email or password",
                        "account might be locked",
                        "account may be locked",
                    )
                )
                _account_exists = any(
                    phrase in _auth_text
                    for phrase in (
                        "account is already in use",
                        "email account is already in use",
                        "email is already in use",
                        "already registered",
                        "account already exists",
                        "email already exists",
                    )
                )
                _reset_form_state = _password_recovery_form_state(driver)
                _reset_form_now = _is_password_recovery_view(
                    _reset_form_state, _auth_url, _auth_text,
                )
                if _auth_reset_in_progress and _reset_form_now:
                    _auth_reset_form_seen = True
                _reset_success = any(
                    phrase in _auth_text
                    for phrase in (
                        "password has been reset",
                        "password reset successfully",
                        "password was reset",
                        "password updated successfully",
                        "password changed successfully",
                    )
                )
                # A refused reset request is evidence about the ACCOUNT: the
                # employer explicitly says the email is not registered. Workday
                # instead answers a rate-limited request with "Failed to
                # initiate password reset"; that is handled separately below
                # because Crowe signed in minutes before showing it.
                _reset_refused = _password_reset_refused(_auth_text) and (
                    _auth_reset_in_progress or _reset_form_now
                )
                _auth_reset_transient = _password_reset_transient(_auth_text) and (
                    _auth_reset_in_progress or _reset_form_now or _auth_force_reset
                )
                if _auth_reset_transient and not _auth_force_create:
                    if not _auth_reset_transient_at:
                        _auth_reset_transient_at = time.time()
                        log(
                            "[visual-auth] reset request failed transiently; "
                            "waiting for a fresh Gmail link instead of "
                            "creating a duplicate account"
                        )
                    elif (
                        _auth_recovery_submits.get("email", 0) >= 1
                        and time.time() - _auth_reset_transient_at > 120.0
                    ):
                        if (
                            _auth_reset_requests_total >= _AUTH_RESET_REQUEST_CAP
                            or _auth_reset_retry_rounds >= _AUTH_RESET_REQUEST_CAP
                        ):
                            run_visual_apply.last_review_reason = (
                                "Password-reset email could not be delivered "
                                f"after {_auth_reset_requests_total} request(s); "
                                "the employer account needs human recovery."
                            )
                            log(
                                "[visual-auth] reset-email request cap reached; "
                                "parking the job instead of looping"
                            )
                            mark_human_recovery_host(
                                _auth_host,
                                "Password-reset email could not be delivered "
                                f"after {_auth_reset_requests_total} request(s); "
                                "the employer account needs human recovery.",
                            )
                            # "needs_user" would block the headless job loop on
                            # input(); "stuck" parks the job for morning triage
                            # (same policy as the create-account cap).
                            return "stuck"
                        _auth_reset_retry_rounds += 1
                        _auth_recovery_submits["email"] = 0
                        _auth_reset_transient_at = time.time()
                        log(
                            "[visual-auth] reset cooldown elapsed; retrying "
                            "the reset email request"
                        )
                if (
                    _auth_reset_in_progress
                    and _auth_recovery_submits.get("email", 0) >= 1
                    and _auth_reset_last_request_at
                    and time.time() - _auth_reset_last_request_at > 180.0
                    and _auth_reset_requests_total < _AUTH_RESET_REQUEST_CAP
                    and _auth_reset_retry_rounds < _AUTH_RESET_REQUEST_CAP
                    and not _auth_force_create
                ):
                    # The email was requested but no usable link arrived.
                    # Ask once more instead of waiting until the turn cap.
                    _auth_reset_retry_rounds += 1
                    _auth_recovery_submits["email"] = 0
                    _auth_reset_last_request_at = time.time()
                    log("[visual-auth] no reset email arrived; requesting a fresh one")
                if (
                    _auth_saved
                    or _bad_login
                    or _auth_force_reset
                    or _auth_reset_in_progress
                    or _auth_force_create
                    or _reset_refused
                ):
                    log(
                        "[visual-auth-state] "
                        f"saved={int(_auth_saved)} bad_login={int(_bad_login)} "
                        f"force_reset={int(_auth_force_reset)} "
                        f"reset_in_progress={int(_auth_reset_in_progress)} "
                        f"force_create={int(_auth_force_create)} "
                        f"create_attempted={int(_auth_create_attempted)} "
                        f"reset_form={int(bool(_reset_form_now))} "
                        f"reset_refused={int(_reset_refused)}"
                    )
                # The planner sometimes clicks "Forgot your password?" even
                # though a saved credential exists and no reset was requested.
                # Workday keeps both panels mounted, so the reset panel covers
                # the sign-in form and every Sign In click misses. Return to
                # the saved-account sign-in deterministically — but only twice:
                # if the panel is still reported afterwards it is a detection
                # artifact, and clicking Sign In forever stalls the job
                # (Tencent 2026-11-09).
                if _auth_signin_return_url != _auth_url:
                    _auth_signin_return_url = _auth_url
                    _auth_signin_return_attempts = 0
                if (
                    _reset_form_state.get("present")
                    and _auth_saved
                    and _auth_signin_return_attempts < 2
                    and not (
                        _bad_login
                        or _auth_force_reset
                        or _auth_reset_in_progress
                        or _auth_force_create
                        or _reset_refused
                    )
                    and _click_visible_auth_control_os(
                        driver,
                        ("sign in", "already have an account"),
                        log=log,
                        browser_only=_auth_browser_only,
                    )
                ):
                    _auth_signin_return_attempts += 1
                    if _auth_signin_return_attempts >= 2:
                        log(
                            "[visual-auth] reset panel persisted after returning "
                            "to sign-in twice; treating this page as the sign-in form"
                        )
                    else:
                        log(
                            "[visual-auth] reset form was opened without a reset "
                            "request; returned to the saved-account sign in"
                        )
                    continue
                # Workday emails a password-reset link instead of showing a
                # same-page form. Read the signed-in Gmail and follow it before
                # concluding that the account is missing; the Gemini browser is
                # a different profile with no Gmail session.
                if (
                    (_bad_login or _auth_reset_in_progress or _reset_refused)
                    and (
                        not _reset_form_now
                        or _auth_recovery_submits.get("email", 0) >= 1
                    )
                    and not _auth_force_create
                    and not _auth_reset_link_opened
                    and time.time() - _auth_reset_link_checked_at > 20.0
                ):
                    _auth_reset_link_checked_at = time.time()
                    _reset_link = _gmail_password_reset_link(
                        _auth_url,
                        str((job_context or {}).get("company") or ""),
                        log=log,
                    )
                    if _reset_link:
                        if _reset_link in _auth_reset_links_seen:
                            log(
                                "[visual-auth] newest Gmail reset link was "
                                "already used; waiting for a fresh one"
                            )
                            continue
                        _auth_reset_links_seen.add(_reset_link)
                        _auth_reset_in_progress = True
                        _auth_force_reset = False
                        _auth_reset_link_opened = True
                        log(
                            "[visual-auth] following the employer "
                            "password-reset link from Gmail"
                        )
                        try:
                            driver.get(_reset_link)
                            _wait_for_page_load(
                                driver,
                                timeout_s=15.0,
                                log=log,
                                label="password reset link",
                            )
                            _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
                        except Exception as _rl_exc:
                            log(
                                "[visual-auth] reset link navigation failed: "
                                f"{type(_rl_exc).__name__}"
                            )
                        continue
                if _reset_refused:
                    # A refused reset means the account does not exist. Never
                    # keep re-submitting the recovery form or re-requesting a
                    # reset: that was the Crowe infinite loop (turn 336+,
                    # live 2026-11-05). Clear every reset flag and switch to
                    # account creation with the fresh password.
                    _auth_force_reset = False
                    _auth_reset_in_progress = False
                    _auth_reset_form_seen = False
                    if not _auth_force_create:
                        _auth_force_create = True
                        _auth_create_attempted = False
                        if _auth_base_signup_password:
                            _hand_ctx["credential_values"]["{{NEW_ACCOUNT_PASSWORD}}"] = _auth_base_signup_password
                        log(
                            "[visual-auth] password reset refused (account not found); "
                            "switching to account creation with the configured password"
                        )
                        if _click_visible_auth_control_os(
                            driver,
                            _CREATE_ACCOUNT_LABELS,
                            log=log,
                            browser_only=_auth_browser_only,
                        ) or _click_visible_auth_control_os(
                            driver,
                            ("sign in", "log in", "back to sign in"),
                            log=log,
                            browser_only=_auth_browser_only,
                        ):
                            continue
                if _auth_force_create:
                    # Deterministic create-account submitter. The native
                    # checkbox is opacity:0 and the submit button is covered
                    # by Workday's click_filter, so the planner's coordinate
                    # clicks are refused; fill through the native setter and
                    # click the label/button through the DOM instead.
                    _create_state = _create_account_form_state(driver)
                    if _create_state.get("present") and _create_state.get("hasSubmit"):
                        if _auth_create_submits >= _AUTH_CREATE_SUBMIT_CAP:
                            run_visual_apply.last_review_reason = (
                                "Create Account form rejected "
                                f"{_auth_create_submits} deterministic "
                                "submissions; employer account creation needs "
                                "a human review."
                            )
                            log(
                                "[visual-auth] create-account submit cap "
                                "reached; parking the job instead of looping"
                            )
                            # "needs_user" calls input() in the headless job
                            # loop and would hang forever; "stuck" records a
                            # real fill/submit failure and moves on.
                            return "stuck"
                        if _complete_create_account_form(
                            driver,
                            _hand_ctx.get("credential_values") or {},
                            log=log,
                        ):
                            _auth_create_submits += 1
                            _auth_create_attempted = True
                            _auth_force_reset = False
                            _auth_reset_in_progress = False
                            _auth_reset_form_seen = False
                            log(
                                "[visual-auth] create-account form submitted; "
                                "waiting for the employer response"
                            )
                            _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
                            continue
                    else:
                        # Taleo and other non-Workday registration forms have no
                        # data-automation-id hooks. Fill every identity field by
                        # role, then submit deterministically once nothing is
                        # empty, so account creation does not depend on the
                        # planner seeing the whole long form in one screenshot
                        # (Cognizant 2026-11-12).
                        if _registration_form_present(driver):
                            if _auth_create_submits >= _AUTH_CREATE_SUBMIT_CAP:
                                run_visual_apply.last_review_reason = (
                                    "Create Account form rejected "
                                    f"{_auth_create_submits} deterministic "
                                    "submissions; employer account creation needs "
                                    "a human review."
                                )
                                log(
                                    "[visual-auth] create-account submit cap "
                                    "reached on a generic registration form; "
                                    "parking the job instead of looping"
                                )
                                return "stuck"
                            if _complete_registration_identity_fields(
                                driver,
                                _hand_ctx.get("credential_values") or {},
                                log=log,
                            ):
                                _auth_create_attempted = True
                                log(
                                    "[visual-auth] registration identity fields "
                                    "filled; re-observing before submitting"
                                )
                                continue
                            if not _registration_identity_missing(driver):
                                if _click_visible_auth_control_os(
                                    driver,
                                    tuple(_CREATE_ACCOUNT_TARGETS),
                                    log=log,
                                    browser_only=_auth_browser_only,
                                ):
                                    _auth_create_submits += 1
                                    _auth_create_attempted = True
                                    log(
                                        "[visual-auth] submitted the filled "
                                        "registration form deterministically"
                                    )
                                    _settle_after_action(
                                        driver, _PAGE_CHANGE_SETTLE_SECONDS
                                    )
                                    continue
                        # The create form is gone. A visible sign-in password
                        # field means creation was accepted (or the page moved
                        # on); clear the create lock so a rejected login can
                        # use Forgot Password again. If no sign-in form is
                        # visible (e.g. an email-verification wall), keep the
                        # lock so the reset flow cannot fight the verification.
                        if _auth_create_submits and not _auth_saved:
                            # Only now is the password real. Saving it on
                            # submit overwrote a working credential with an
                            # unverified one when the email already existed
                            # (Crowe 2026-11-06).
                            _auth_saved = (
                                bool(
                                    _store_created_site_credential(
                                        _auth_url,
                                        _hand_ctx.get("credential_values"),
                                        log=log,
                                        notes=(
                                            "Account created by the deterministic "
                                            "visual external-apply submitter"
                                        ),
                                    )
                                )
                                or _auth_saved
                            )
                            if _auth_saved:
                                log(
                                    "[visual-auth] create-account accepted; "
                                    "saved the new credential"
                                )
                        try:
                            _signin_visible = driver.execute_script(
                                "return Array.from(document.querySelectorAll("
                                "'input[type=password]')).some("
                                "e=>e.getClientRects().length&&!e.disabled);"
                            )
                        except Exception:
                            _signin_visible = False
                        if _signin_visible:
                            _auth_force_create = False
                            log(
                                "[visual-auth] create form closed; sign-in "
                                "form is visible, clearing the create lock"
                            )
                if (
                    _auth_reset_in_progress
                    and _auth_reset_form_seen
                    and _reset_success
                    and not _auth_reset_saved
                    and not _auth_force_create
                ):
                    _auth_reset_saved = _store_created_site_credential(
                        _auth_url,
                        _hand_ctx.get("credential_values"),
                        log=log,
                        notes="Password reset and verified by visual external apply",
                    )
                    if _auth_reset_saved:
                        _auth_saved = True
                        _auth_force_reset = False
                        _auth_reset_in_progress = False
                        _auth_reset_link_opened = False
                        if _auth_host:
                            _AUTH_RESET_REQUEST_TOTALS.pop(_auth_host, None)
                            _save_reset_request_totals(_AUTH_RESET_REQUEST_TOTALS)
                            clear_human_recovery_host(_auth_host)
                        _auth_reset_requests_total = 0
                        log(
                            "[visual-auth] password reset completed; saved credential updated"
                        )
                        # Start a fresh turn so credential tokens are rebuilt
                        # from the newly saved password before any login fill.
                        continue
                if (
                    _auth_reset_in_progress
                    and _reset_form_state.get("present")
                    and not _auth_force_create
                    and not _reset_refused
                ):
                    _recovery_phase = str(_reset_form_state.get("phase") or "")
                    if (
                        _recovery_phase == "email"
                        and _auth_recovery_submits.get("email", 0) >= 1
                    ):
                        # The reset email was already requested. Keep the form
                        # untouched and let the Gmail link follower above try
                        # again next turn; resubmitting gets rate-limited.
                        time.sleep(4)
                        continue
                    if (
                        _recovery_phase == "email"
                        and _auth_reset_requests_total >= _AUTH_RESET_REQUEST_CAP
                    ):
                        run_visual_apply.last_review_reason = (
                            "Password-reset email could not be delivered "
                            f"after {_auth_reset_requests_total} request(s); "
                            "the employer account needs human recovery."
                        )
                        log(
                            "[visual-auth] reset-email request cap already "
                            "exhausted for this employer; parking the job"
                        )
                        mark_human_recovery_host(
                            _auth_host,
                            "Password-reset email could not be delivered "
                            f"after {_auth_reset_requests_total} request(s); "
                            "the employer account needs human recovery.",
                        )
                        return "stuck"
                    if _advance_password_recovery_form_os(
                        driver,
                        _reset_form_state,
                        _hand_ctx.get("credential_values") or {},
                        log=log,
                        browser_only=_auth_browser_only,
                    ):
                        _auth_recovery_submits[_recovery_phase] = (
                            _auth_recovery_submits.get(_recovery_phase, 0) + 1
                        )
                        log(
                            "[visual-auth] completed deterministic same-page "
                            f"recovery step {_reset_form_state.get('phase')!r}"
                        )
                        if _recovery_phase == "email":
                            # A fresh reset email was just requested; allow the
                            # Gmail follower to look for a NEW link (the
                            # seen-set still blocks the used one).
                            _auth_reset_link_opened = False
                            _auth_reset_last_request_at = time.time()
                            _auth_reset_requests_total += 1
                            if _auth_host:
                                _AUTH_RESET_REQUEST_TOTALS[_auth_host] = (
                                    _auth_reset_requests_total
                                )
                                _save_reset_request_totals(_AUTH_RESET_REQUEST_TOTALS)
                        if _recovery_phase == "new_password":
                            # The submitted password IS the new account
                            # password. Save it now; the employer success
                            # wording often disappears before the next turn,
                            # which left the old password in the store and
                            # caused an endless reset loop (Crowe 2026-11-06).
                            _auth_reset_saved = _store_created_site_credential(
                                _auth_url,
                                _hand_ctx.get("credential_values"),
                                log=log,
                                notes=(
                                    "Password reset submitted by the "
                                    "deterministic visual recovery"
                                ),
                            )
                            if _auth_reset_saved:
                                _auth_saved = True
                                if _auth_host:
                                    _AUTH_RESET_REQUEST_TOTALS.pop(_auth_host, None)
                                    _save_reset_request_totals(
                                        _AUTH_RESET_REQUEST_TOTALS
                                    )
                                    clear_human_recovery_host(_auth_host)
                                _auth_reset_requests_total = 0
                            _auth_force_reset = False
                            _auth_reset_in_progress = False
                            _auth_reset_form_seen = False
                            _auth_reset_link_opened = False
                            log(
                                "[visual-auth] password reset submitted; "
                                "saved the new credential"
                            )
                        continue
                if (
                    _bad_login
                    and not _auth_reset_in_progress
                    and not _auth_force_create
                ):
                    _auth_force_reset = True
                    if not _auth_reset_password:
                        _auth_reset_password = _generate_fresh_reset_password(
                            _hand_ctx.get("credential_values")
                        )
                        _hand_ctx["credential_values"]["{{NEW_ACCOUNT_PASSWORD}}"] = (
                            _auth_reset_password
                        )
                    log(
                        "[visual-auth] saved login rejected; generated a fresh local "
                        "reset password and made Forgot Password mandatory"
                    )
                if (
                    _account_exists
                    and not _auth_reset_in_progress
                    and not _auth_force_create
                ):
                    _auth_force_reset = True
                    if not _auth_reset_password:
                        _auth_reset_password = _generate_fresh_reset_password(
                            _hand_ctx.get("credential_values")
                        )
                        _hand_ctx["credential_values"]["{{NEW_ACCOUNT_PASSWORD}}"] = (
                            _auth_reset_password
                        )
                    log(
                        "[visual-auth] account already exists; routing to sign-in then Forgot Password"
                    )
                    if _click_visible_auth_control_os(
                        driver,
                        ("sign in now", "sign in", "log in", "back to sign in"),
                        log=log,
                        browser_only=_auth_browser_only,
                    ):
                        continue
                if (
                    _auth_force_reset
                    and not _auth_reset_in_progress
                    and not _auth_force_create
                ):
                    if _click_visible_auth_control_os(
                        driver,
                        ("forgot password", "forgot password?", "reset password"),
                        log=log,
                        browser_only=_auth_browser_only,
                    ):
                        _auth_reset_in_progress = True
                        if _wait_for_password_reset_page(driver):
                            log(
                                "[visual-auth] password-reset destination loaded; "
                                "continuing with one fresh screenshot"
                            )
                        else:
                            log(
                                "[visual-auth] reset navigation is still pending; "
                                "will not click Forgot Password again"
                            )
                        continue
                elif (
                    not _auth_saved or _auth_force_create
                ) and not _auth_create_attempted:
                    # Only follow a navigation control. On an already-open
                    # Create Account form the same label is the SUBMIT button;
                    # clicking it before the fields are filled would submit an
                    # empty form and mark creation as attempted, which then
                    # refuses the real submit.
                    _visible_passwords = driver.execute_script(
                        "return Array.from(document.querySelectorAll('input[type=password]'))"
                        ".filter(e=>e.getClientRects().length).length;"
                    )
                    if int(
                        _visible_passwords or 0
                    ) < 2 and _click_visible_auth_control_os(
                        driver,
                        _CREATE_ACCOUNT_LABELS,
                        log=log,
                        browser_only=_auth_browser_only,
                    ):
                        log("[visual-auth] opened the create-account form")
                        continue
            # Workday keeps the country phone code in a separate widget; a
            # repeated code in the phone field blocks Save and Continue.
            if not easy_apply and not job_context.get("dry_run"):
                _normalize_separate_country_phone(driver, log=log)
            # DETERMINISTIC PREFILL (2026-06-12 audit, user-approved):
            # external pages get a local applicant.json fill pass ONCE per
            # URL before their first screenshot — name/email/phone/links/
            # radios/selects land with zero Gemini latency and the
            # screenshots already show them filled. Easy Apply skips this
            # (its deterministic driver prefills before visual is invoked).
            # ── ANTI-BOT cascade decision (external only, per page URL):
            # choose OS-first vs CDP-first before any input fires this turn.
            if (not easy_apply) and not _cdp_env_forced:
                try:
                    _ab_url = (driver.current_url or "").split("#")[0]
                except Exception:
                    _ab_url = ""
                if _ab_url and _ab_url not in _cascade_decided_urls:
                    _cascade_decided_urls.add(_ab_url)
                    try:
                        import apply_health as _ah

                        _ab = _ah.detect_antibot(driver, _ab_url, log=log)
                    except Exception:
                        _ab = None
                    # Single explicit verdict line BEFORE any filling (user
                    # 2026-06-12: "log whether anti-bot exists in this page or
                    # not before starting the fill; make deterministic prefill
                    # AND Gemini both use the same OS-level / CDP cascade").
                    if _ab is True:
                        _CDP_INPUT_PRIMARY = True
                        log(
                            "[antibot] VERDICT: ANTI-BOT PRESENT on this page "
                            "→ CDP/JS primary with verified OS fallback"
                        )
                    elif _ab is False:
                        _CDP_INPUT_PRIMARY = True
                        log(
                            "[antibot] VERDICT: NO anti-bot (clean host) "
                            "→ CDP/JS primary with verified OS fallback"
                        )
                    else:
                        # Unknown is not evidence of an anti-bot wall. CDP is
                        # more reliable than screen coordinates on split-screen
                        # and DPI-scaled desktops; retain OS as the fallback.
                        _CDP_INPUT_PRIMARY = True
                        log(
                            "[antibot] VERDICT: anti-bot UNSURE/confused "
                            "→ CDP/JS primary with verified OS fallback"
                        )
            # Forms can advance without changing the URL.
            if not easy_apply:
                _det_sig = _form_signature(driver)
                _new_step = _det_sig != _last_det_sig
                if _new_step:
                    # Wait for skeleton loaders to resolve into real fields
                    # before filling / screenshotting.
                    _wait_for_form_ready(driver, log=log, timeout_s=8.0)
                    # Recompute the signature after load — field count grew as
                    # skeletons became real inputs.
                    _det_sig = _form_signature(driver)
                    _last_det_sig = _det_sig
                if _new_step:
                    _settle_after_action(driver, _FAST_ACTION_SETTLE_SECONDS)
                # The verified single-control pass runs below once the
                # page is ready. Final Submit uses the guarded review path.
                # ZOOM-OUT — applied AFTER the deterministic prefill, EVERY turn,
                # for BOTH navigation and filling turns (user 2026-06-13: "zoom
                # out should happen after deterministic pre-filling, for both
                # navigation and filling"). The prefill sweep scrolls/fills at
                # 100%, then we zoom the now-filled page so the screenshot Gemini
                # sees is filled AND zoomed. It runs on `driver` — the
                # application / LinkedIn (worker) browser, NEVER the
                # Gemini-controlling browser (that is a separate driver accessed
                # only via the gemini callback). The constant 0.67 is held and
                # re-asserted every turn (self-heals a re-render that wipes
                # body.style.zoom); it never zooms in or further out.
                # EXTERNAL APPLY ONLY (user 2026-06-18: "for easy apply don't
                # do zoom out, only for external apply"). The Easy Apply modal
                # is a fixed-size dialog whose own segment capture already fits
                # it; zooming it out shrank the modal text and hurt accuracy.
                if not easy_apply:
                    if strict_os_actions:
                        _zoom_key = (
                            _last_det_sig or ((driver.current_url or "").split("#")[0])
                        )
                        if _zoom_key and _zoom_key not in _zoomed_urls:
                            _zoomed_urls.add(_zoom_key)
                            _apply_os_browser_zoom_out(driver, log)
                    else:
                        driver.execute_script("document.body.style.zoom='1';")
                        if cur_url not in _zoomed_urls:
                            log(
                                "[visual] Native form scale retained to keep dropdown popups aligned."
                            )
                            _zoomed_urls.add(cur_url)
            # SCROLL-TO-TOP only on the FIRST screenshot of a given page / Easy
            # Apply modal step (user 2026-06-13: "only scroll up for the first
            # ss of the web page; after that only scroll up when Gemini says").
            # We no longer reset to the top every turn — that fought Gemini's
            # own scrolling and re-shot the top repeatedly. A genuinely new page
            # (external nav) or a new modal step (easy apply) has a new key and
            # gets ONE scroll-top. Never right after Gemini's own scroll.
            # External key = FORM SIGNATURE (not bare URL) so each new Workday /
            # Greenhouse STEP (same URL) counts as a new "page" and re-tops the
            # view ONCE — also corrects the scroll position after the
            # deterministic prefill sweep scrolled the page down.
            try:
                if easy_apply:
                    _scroll_key = "ea::" + (_easy_apply_step_signature(driver) or "")
                else:
                    _scroll_key = (
                        _last_det_sig or (driver.current_url or "").split("#")[0]
                    )
            except Exception:
                _scroll_key = ""
            if (
                last_ok_verb != "scroll"
                and _scroll_key
                and _scroll_key not in _scrolled_top_keys
            ):
                _scrolled_top_keys.add(_scroll_key)
                try:
                    if easy_apply:
                        _modal_scroll_to(driver, 0)
                    elif strict_os_actions:
                        eas._foreground_browser_global(driver)
                        _send_os_hotkey("ctrl", "home")
                        time.sleep(0.15)
                    else:
                        driver.execute_script(
                            "window.scrollTo({top: 0, left: 0, behavior: 'instant'});"
                        )
                        if not easy_apply and not _fullpage_runtime["on"]:
                            _scroll_application_section_into_view(driver, log)
                except Exception:
                    pass
            # Strip every legacy annotation before capture. The active route
            # is raw pixels only: no SOM overlay and no numbered anchor badges.
            try:
                driver.execute_script(
                    "var o = document.getElementById('__som_overlay__');"
                    "if (o) o.remove();"
                    "document.querySelectorAll('[data-anchor-badge]').forEach("
                    "function(el){el.remove();});"
                )
            except Exception:
                pass
            # Block the native OS file-picker (user 2026-06-12: "it should NOT
            # open file explorer"). A stray click on an Upload-File button/span
            # (Gemini coord-click, or a dropzone forwarding to a hidden file
            # input) pops the OS "Open" dialog, which blocks the whole UI.
            # Uploads go through CDP DOM.setFileInputFiles (no click, no
            # dialog), so neutering file-input click + showPicker is safe and
            # the legitimate upload path is unaffected. Re-armed every turn
            # (a navigation resets the document).
            try:
                driver.execute_script(r"""
                    (function(){
                      var P = window.HTMLInputElement && HTMLInputElement.prototype;
                      if (P && !P.__vad_click_patched){
                        P.__vad_click_patched = true;
                        var _oc = P.click;
                        P.click = function(){
                          if ((this.type||'').toLowerCase() === 'file') return;
                          return _oc.apply(this, arguments);
                        };
                        if (P.showPicker){
                          var _sp = P.showPicker;
                          P.showPicker = function(){
                            if ((this.type||'').toLowerCase() === 'file') return;
                            return _sp.apply(this, arguments);
                          };
                        }
                      }
                      if (!window.__vad_file_guard){
                        window.__vad_file_guard = true;
                        document.addEventListener('mousedown', function(e){
                          try{
                            var t = e.target;
                            if (t && t.tagName === 'INPUT' &&
                                (t.type||'').toLowerCase() === 'file')
                              e.preventDefault();
                          }catch(_){}
                        }, true);
                      }
                    })();
                """)
            except Exception:
                pass
            # Whole-page screenshot + accessibility capture. Each tile retains its scroll
            # offset so Gemini can return visual coordinates for all safe fields
            # in one response. Normal actions use AX-ref/CDP first with verified
            # OS fallback; action=select remains exact-text CDP/JS.
            _segments: list[dict] = []
            _seg_y_by_screen: dict[int, float] = {}
            _seg_tmp_paths: list[str] = []
            _seg_covered_bottom = True
            _segments_packed = False
            _ax_ref_map: dict[str, dict] = {}
            _ax_sections: list[str] = []
            if _fullpage_runtime["on"]:
                if easy_apply:
                    _segments, _seg_covered_bottom = _capture_modal_segments(
                        driver, log
                    )
                else:
                    _segments, _seg_covered_bottom = _capture_page_segments(driver, log)
            if _segments:
                for _screen_no, _segment in enumerate(_segments, start=1):
                    _seg_y_by_screen[_screen_no] = float(_segment.get("y") or 0)
                    _ax_ref_map.update(_segment.get("ax_refs") or {})
                    if _segment.get("ax_text"):
                        _ax_sections.append(
                            f"SCREEN {_screen_no} ACCESSIBILITY TREE:\n"
                            + str(_segment.get("ax_text") or "")
                        )
                _attachment_b64s, _segments_packed = _pack_segments_for_gemini(
                    _segments, log=log
                )
                if not _attachment_b64s:
                    log(
                        "[visual] full-page attachments could not be packed "
                        "without content loss; using a fresh single viewport"
                    )
                    _segments = []
                    _seg_y_by_screen.clear()
                    _fullpage_runtime["on"] = False
                    png_b64 = _grab_viewport_screenshot(driver)
                else:
                    png_b64 = _attachment_b64s[0]
                    for _attachment_no, _attachment_b64 in enumerate(
                        _attachment_b64s[1:], start=2
                    ):
                        _fd, _path = tempfile.mkstemp(
                            suffix=f"_attachment_{_attachment_no}.png",
                            prefix="auto_apply_fullpage_",
                        )
                        os.close(_fd)
                        Path(_path).write_bytes(base64.b64decode(_attachment_b64))
                        _seg_tmp_paths.append(_path)
                    prompt += (
                        f"\n\nWHOLE PAGE CAPTURE: {len(_segments)} raw viewport SCREEN "
                        f"panels are supplied in {len(_attachment_b64s)} attachment(s), "
                        "top-to-bottom. Return every safe action visible across the "
                        "page in one ordered actions array. Set the original labeled "
                        '"screen":1, 2, ... on every coordinate action. '
                        + (
                            "Several labeled SCREEN panels may be stacked inside one "
                            "attachment. For x/y, normalize 0..1000 WITHIN the chosen "
                            "SCREEN panel itself, excluding its dark label bar. "
                            if _segments_packed
                            else "Each attachment is one SCREEN panel. "
                        )
                        + "Use only raw screenshot pixels and normalized coordinates. "
                        "Put any page-changing Submit/Next action last."
                    )
            else:
                _observation_before = (
                    observe(driver) if _controller is not None else None
                )
                png_b64 = (
                    _grab_external_viewport_screenshot(driver)
                    if _controller is not None
                    else _grab_viewport_screenshot(driver)
                )
                if not easy_apply:
                    log("[visual] single current-form screenshot")
                    prompt += (
                        "\n\nCURRENT FORM CAPTURE: one screenshot of the current viewport "
                        "is attached. Use SCREEN 1 and its visible accessibility refs only. "
                        "The JD, applicant facts, and tailored resume are supplied as text "
                        "context. Return one action in the actions array. Use the exact "
                        "current accessibility ref and option label. Never guess offscreen fields."
                    )
                _single_ax, _single_refs = _cdp_accessibility_snapshot(
                    driver,
                    max_elements=max(
                        40,
                        int(os.environ.get("AUTO_APPLY_AX_MAX_PER_SCREEN", "180")),
                    ),
                    ref_prefix="s1ax",
                    log=log,
                )
                _ax_ref_map.update(_single_refs)
                if _single_ax:
                    _ax_sections.append("SCREEN 1 ACCESSIBILITY TREE:\n" + _single_ax)
            _field_focus = None
            _field_key = None
            if _controller is not None:
                _progress_state = progress_state(driver)
                _field_focus = next_required_field(_progress_state)
                if _rejected_field:
                    _retry_field = _rejected_field["field"]
                    _matching_rows = [
                        row for row in _progress_state.get("fields", [])
                        if matches_focused_field(_retry_field, row.get("label"), row.get("id"))
                    ]
                    if _rejected_field["url"] != driver.current_url or len(_matching_rows) != 1:
                        _rejected_field = None
                    else:
                        _field_focus = {**_retry_field, **_matching_rows[0]}
                if _field_focus:
                    _field_key = (driver.current_url, _field_focus.get("id"), _field_focus["label"])
                    if _api_field_attempts.get(_field_key, 0) >= 2 and (
                        not _rejected_field or _rejected_field["retried"]
                    ):
                        run_visual_apply.last_review_reason = _form_stall_review_reason([_field_focus["label"]])
                        log("[external-agent] API action did not commit " + _field_focus["label"])
                        return "stuck"
                _first_pass = first_pass(
                    driver,
                    _deterministic_facts,
                    _education_records,
                    _deterministic_attempts,
                    focus=_field_focus,
                    single=True,
                )
                _deterministic_feedback.extend(_first_pass["failures"])
                if _first_pass.get('blocking_popup'):
                    run_visual_apply.last_review_reason = _first_pass['blocking_popup']
                    log('[external-popup] ' + _first_pass['blocking_popup'])
                    return 'needs_user'
                if _first_pass["filled"]:
                    log("[deterministic] Verified: " + ", ".join(_first_pass["filled"]))
                    _rejected_field = None
                if _first_pass["changed"]:
                    _updated_progress = progress_state(driver)
                    _progress_monitor.update(_updated_progress)
                    if callable(job_context.get("progress_callback")):
                        job_context["progress_callback"](_updated_progress)
                    log(
                        "[deterministic] First pass changed the form; recapturing before Gemini."
                    )
                    continue
                if _deterministic_feedback:
                    prompt += "\nDETERMINISTIC CDP RESULTS: " + "; ".join(
                        _deterministic_feedback[-8:]
                    )
                if _field_key and (
                    _field_key not in _positioned_fields
                    or (_rejected_field and not _rejected_field["retried"])
                ):
                    _positioned_fields.add(_field_key)
                    if position_focused_field(driver, _field_focus):
                        continue
                _progress_state = progress_state(driver)
                _document_kind = (_field_focus or {}).get("label", "").casefold()
                _documents_changed, _document_messages = False, []
                if not _field_focus or _document_kind in _progress_state.get("requested_documents", []):
                    _document_state = (
                        {**_progress_state, "requested_documents": [_document_kind]}
                        if _field_focus else _progress_state
                    )
                    _documents_changed, _document_messages = attach_missing_documents(
                        driver, _document_state, _hand_ctx["upload_paths"],
                        _external_document_attempts, single=True,
                    )
                for _document_message in _document_messages:
                    log("[external-documents] " + _document_message)
                if _documents_changed:
                    _rejected_field = None
                    _updated_progress = progress_state(driver)
                    _progress_monitor.update(_updated_progress)
                    if callable(job_context.get("progress_callback")):
                        job_context["progress_callback"](_updated_progress)
                    log(
                        "[external-documents] Attachment changed the page; taking a fresh observation."
                    )
                    continue
                _missing_documents = [
                    kind
                    for kind in _progress_state.get("requested_documents", [])
                    if _hand_ctx["upload_paths"].get(kind)
                    and not attachment_present(
                        _hand_ctx["upload_paths"][kind], kind, _progress_state.get("attached_files", [])
                    )
                ]
                if _missing_documents:
                    prompt += (
                        "\nATTACH THESE EXISTING DOCUMENTS BEFORE SUBMIT: "
                        + ", ".join(_missing_documents)
                    )
                if _document_messages:
                    prompt += "\nDOCUMENT UPLOAD FEEDBACK: " + "; ".join(
                        _document_messages
                    )
                _education_errors = education_issues(
                    _progress_state.get("fields", []), _education_records
                )
                if _education_errors:
                    prompt += (
                        "\nCORRECT THESE SOURCE-RESUME EDUCATION MISMATCHES BEFORE SUBMIT: "
                        + "; ".join(_education_errors)
                    )
                _progress_monitor.update(_progress_state, new_turn=True)
                if callable(job_context.get("progress_callback")):
                    job_context["progress_callback"](_progress_state)
                _progress_status = _progress_monitor.status()
                log(
                    f"[form-progress] filled={_progress_status['filled']} required-missing={len(_progress_status['required_missing'])} unchanged-turns={_progress_status['unchanged_turns']} idle={_progress_status['seconds_without_progress']}s"
                )
                remaining = _progress_state.get("missing", [])
                if remaining and not _missing_documents and all(
                    unconfirmed_visa_eligibility(label, _deterministic_facts) for label in remaining
                ):
                    run_visual_apply.last_review_reason = "A specific visa eligibility question needs the applicant's confirmed answer."
                    log("[manual-review] " + run_visual_apply.last_review_reason)
                    return "needs_user"
                _required_labels = _progress_state["missing"]
                _invalid_labels = _progress_state.get("invalid", [])
                if _invalid_labels:
                    prompt += "\nCorrect invalid answers before final review: " + "; ".join(_invalid_labels)
                    prompt += "\nURL fields accept only a complete link. Leave an optional link blank when its purpose is unclear."
                _agreements = required_application_agreements(_progress_state)
                if _agreements:
                    if all(label in _agreements for label in _required_labels):
                        reason = "Review and accept the employer's required agreement to continue: " + "; ".join(_agreements)
                        run_visual_apply.last_review_reason = reason
                        log("[manual-review] " + reason)
                        return "needs_user"
                    prompt += (
                        "\nFill the remaining application fields. Leave these agreements "
                        "for the applicant to review before continuing to the next page: "
                        + "; ".join(_agreements)
                    )
                if any(_APPLICANT_WRITTEN_ANSWER.search(label) for label in _required_labels):
                    if all(_APPLICANT_WRITTEN_ANSWER.search(label) for label in _required_labels):
                        run_visual_apply.last_review_reason = "The remaining question requires an applicant-written answer without AI."
                        log("[manual-review] The remaining question requires an applicant-written answer without AI.")
                        return "needs_user"
                    prompt += "\nLeave any questions that require applicant-written answers without AI blank. Continue with the other fields."
                if not _progress_status["stalled"]:
                    _stall_events = 0
                if (
                    not _progress_state["missing"]
                    and not _invalid_labels
                    and _progress_state.get("fields")
                    and not any(field.get("type") == "password" for field in _progress_state["fields"])
                    and not _education_errors
                ):
                    _review_paths = {
                        key: Path(value)
                        for key, value in _hand_ctx["upload_paths"].items()
                        if value
                    }
                    _review_email = (_hand_ctx.get("credential_values") or {}).get(
                        "{{LOGIN_EMAIL}}", ""
                    )
                    if _review_email and all(
                        kind in _review_paths
                        and attachment_present(
                            _review_paths[kind], kind, _progress_state.get("attached_files", [])
                        )
                        for kind in _progress_state.get(
                            "requested_documents", ("resume",)
                        )
                    ):
                        from external_application_replay import (
                            submit_reviewed_application,
                        )

                        try:
                            submit_reviewed_application(
                                driver,
                                _review_paths,
                                cur_url,
                                _review_email,
                                log,
                                expected_education=_education_records,
                                validate_only=True,
                            )
                        except RuntimeError as _review_error:
                            prompt += "\nFINAL REVIEW CHECK: " + str(_review_error)
                            log(f"[external-agent] Final review check: {_review_error}")
                        else:
                            if job_context.get("auto_submit", True) is False:
                                run_visual_apply.last_review_reason = "All required answers, identity, education and attachments validated; final Submit is available"
                                log(
                                    "[external-agent] Completed form passed final checks; ending optional-field work at final review"
                                )
                                return "paused_before_submit"
                            _receipt_evidence = []

                            def _commit_receipt(result):
                                _receipt_evidence.append(
                                    _archive_submission_receipt(
                                        driver, result, job_context, log
                                    )
                                )

                            _receipt = submit_reviewed_application(
                                driver,
                                _review_paths,
                                cur_url,
                                _review_email,
                                log,
                                expected_education=_education_records,
                                verification_recovery=_email_recovery,
                                on_confirmed=_commit_receipt,
                            )
                            _receipt_dir = (
                                _receipt_evidence[0]
                                if _receipt_evidence
                                else _archive_submission_receipt(
                                    driver, _receipt, job_context, log
                                )
                            )
                            from application_outcomes import record_restriction

                            record_restriction(
                                job_context.get("company", ""),
                                cur_url,
                                _receipt,
                                str(_receipt_dir / "submission_result.json"),
                            )
                            log(
                                f"[external-agent] Submission confirmation={_receipt['confirmed']}; evidence={_receipt_dir}"
                            )
                            return (
                                "done"
                                if _receipt["confirmed"]
                                else _receipt.get("outcome", "submission_unconfirmed")
                            )
                _productive_scroll = bool(
                    history
                    and history[-1].get("action") == "scroll"
                    and history[-1].get("ok")
                )
                if _progress_status["stalled"] and not _productive_scroll:
                    _stall_events += 1
                    _stall_cap = _stall_limit(_progress_status["required_missing"])
                    if _keep_current_job and _stall_events >= _stall_cap:
                        log(
                            f"[external-recovery] {_stall_events} stalled "
                            "observations with no committed progress — giving "
                            "up on this application instead of looping forever"
                        )
                        run_visual_apply.last_review_reason = (
                            "Form made no committed progress across repeated "
                            "observations"
                        )
                        return "stuck"
                    log(
                        "[FORM STALLED] No committed form progress; re-plan from unfinished fields, not the last successful menu click"
                    )
                    if _error_repair_attempts < 3:
                        _banner_text = _page_error_banner_text(driver)
                        if _banner_text:
                            log("[visual] page error banner: " + _banner_text[:200])
                            _error_repair_attempts += 1
                            _section_repairs = _repair_incomplete_sections(
                                driver,
                                applicant,
                                log=log,
                                banner_text=_banner_text,
                            )
                            if _section_repairs:
                                log(
                                    "[visual] page error repaired "
                                    f"({len(_section_repairs)} field(s)); "
                                    "re-observing before re-planning"
                                )
                                _progress_monitor.same_turns = 0
                                continue
                    prompt += (
                        "\nFORM STALL DETECTED: skip already-correct controls. Fix these required fields: "
                        + json.dumps(_progress_status["required_missing"])
                    )
                    _recovered_field = (
                        None
                        if _blocked_dropdown
                        else recover_missing_field(
                            driver,
                            {**_progress_state, "fields": [_field_focus]}
                            if _field_focus else _progress_state,
                            _relocation_preference,
                            _missing_field_recoveries,
                        )
                    )
                    if _recovered_field:
                        log(
                            "[field-recovery] "
                            + _recovered_field["message"]
                            + ": "
                            + _recovered_field["label"]
                        )
                        _progress_monitor.same_turns = 0
                        continue
                    if not _progress_status["required_missing"]:
                        prompt += (
                            "\nAll required controls are complete. Do not get stuck filling optional controls. "
                            "Skip optional controls that failed grounding; scroll to the final Submit button and request final review. "
                            "Verify existing answers and attachments before submission."
                        )
                if (
                    _progress_status["unchanged_turns"] >= 5
                    and _progress_status["required_missing"]
                    and not _productive_scroll
                ):
                    if _keep_current_job:
                        log(
                            "[external-recovery] Keeping this application open; stalled progress triggers method recovery, not dismissal."
                        )
                        _progress_monitor.same_turns = 0
                    else:
                        run_visual_apply.last_review_reason = _form_stall_review_reason(
                            _progress_status["required_missing"]
                        )
                        log("[external-recovery] " + run_visual_apply.last_review_reason)
                        return "stuck"
                run_visual_apply.last_progress_status = _progress_status
                if _blocked_dropdown:
                    if _blocked_dropdown["url"] != driver.current_url:
                        _blocked_dropdown = None
                    else:
                        _blocked_field = next(
                            (
                                f
                                for f in _progress_state["fields"]
                                if (
                                    f.get("id")
                                    and f["id"] == _blocked_dropdown.get("dom_id")
                                )
                                or f.get("label") == _blocked_dropdown["label"]
                            ),
                            None,
                        )
                        if (
                            _blocked_field
                            and _blocked_field.get("value")
                            and _blocked_field["value"]
                            != _blocked_dropdown.get("value")
                        ):
                            log(
                                "[dropdown-recovery] Changed committed dropdown value verified; field recovery complete."
                            )
                            _blocked_dropdown = None
                        else:
                            prompt += (
                                "\nUNRESOLVED DROPDOWN: Stay on "
                                + _blocked_dropdown["label"]
                                + ". Do not scroll the page or move to another field. Choose an exact owned option and verify it. "
                                + _blocked_dropdown["reason"]
                                + " If browser input fails, use method=os in headed mode on this same field."
                            )
                if not _controller.bind(_observation_before, observe(driver)):
                    log(f"[external-agent] {_controller.feedback}; recapturing")
                    if _controller.exhausted and not _keep_current_job:
                        return "stuck"
                    continue
                prompt += _controller.prompt_rules()
                if _rejected_field:
                    prompt += (
                        "\nLOCAL REJECTION ON THIS FIELD: " + _rejected_field["reason"] +
                        " Inspect the fresh screenshot and current accessibility tree. "
                        "Choose a corrected action for this same field using a current ref."
                    )
                if _field_focus:
                    prompt += (
                        "\nONLY FIELD THIS TURN: " + json.dumps(_field_focus["label"]) +
                        ". Return exactly one action for this field and its current ref. "
                        "Use type or paste directly for text, select with an exact option for a dropdown, "
                        "or click the exact radio/checkbox option in this group. The local executor "
                        "will focus the field and verify the result. No preparatory click or other field."
                    )
                    if _field_key in _api_field_feedback:
                        prompt += "\nLAST VERIFIED FIELD RESULT: " + _api_field_feedback[_field_key]
                prompt += (
                    "\nFor a native numeric field (spinbutton), send one type action "
                    "directly to its exact ref. Use a single number, with no units or scale suffix."
                )
                if _deterministic_facts.get("_current_records"):
                    prompt += (
                        "\nCURRENT RECORD STATUS: "
                        + json.dumps(_deterministic_facts["_current_records"])
                        + "\nFor the matching current school/employment entry select Still Student/Currently Working when available. "
                        "Do not mark prior schools or employers current. Expected graduation remains the saved date; "
                        "do not undo a current-status checkbox to fill a disabled End Date. Fill an explicitly requested expected graduation date separately."
                    )
                prompt += "\nSkip optional SMS, text-message and marketing opt-ins unless the applicant explicitly saved a preference. They do not block the application; leave them unchanged and continue required fields."
                prompt += "\nWhen SMS permission is unspecified, do not opt in: choose No if a Yes/No answer is mandatory. An explicitly authorized submission includes the required recruitment privacy acknowledgement, after reading its actual wording; it does not authorize unrelated contracts or background checks."
                if job_context.get("background_only"):
                    prompt += "\nBACKGROUND BROWSER MODE: use exact AX refs, explicit fill/select/upload/click/scroll operations only. No OS shortcuts or browser-autofill popup actions. Dropdown options must match the target control's own menu."
                if job_context.get("auto_submit", True) is False:
                    prompt += (
                        "\nMANUAL SUBMISSION MODE: fill every application field and upload "
                        "the supplied documents, navigating Next/Continue as needed. Use "
                        "saved credentials and verification helpers when available. Never "
                        "submit the final application. Return an explicit Submit application "
                        "click only when the completed review screen is visible; the local "
                        "controller will stop before executing it. Do not use Enter for form "
                        "navigation; use exact Next/Continue buttons. Missing required facts "
                        "must be asked of the user, not invented."
                    )
            if not png_b64:
                log("[visual] failed to capture screenshot — aborting")
                return "fail"
            try:
                _ax_budget = int(
                    os.environ.get("AUTO_APPLY_AX_TOTAL_MAX_CHARS", "12000")
                )
            except Exception:
                _ax_budget = 12000
            _ax_joined = (
                "\n\n".join(_trim_ax_sections(_ax_sections, _ax_budget))
                if _ax_sections
                else "ACCESSIBILITY TREE UNAVAILABLE: use screenshot coordinates."
            )
            prompt += (
                "\n\nEXECUTION MODE: the attached images are raw screenshots with "
                "no visible overlay. The matching CDP accessibility tree is below. "
                "For controls, return its exact ref plus the SCREEN number; x/y may "
                "be included as visual fallback. The executor re-resolves the live "
                "ref before acting. "
                + ("Only browser-scoped input is available. " if browser_scoped_only(driver) else "")
                + 'For every dropdown/select/combobox return action="select" '
                "with the exact visible option text.\n\n" + _ax_joined
            )
            if not easy_apply:
                prompt += (
                    "\n\nEXTERNAL TARGET CONTRACT: include an exact accessibility ref "
                    "for each click/paste/type/select. The ref identifies the captured "
                    "control; target_desc must match the captured control's label. "
                    "Fill a textbox or textarea directly with one paste/type action, "
                    "including its exact ref and the answer in text; a focus click is unnecessary. "
                    "For radio/checkbox options use click on the option's own ref. "
                    "Do not change refs based on guessed ordering. Coordinates alone "
                    "are not proof of control identity. "
                    "Do not guess offscreen targets or repeat a click that failed to "
                    "change the expected form. Autofill with Resume is a click to open "
                    "the autofill flow, not an upload; upload only at a real file input. "
                    "When named contact fields and document uploads are already available, "
                    "skip optional generic account autofill and fill the direct form. "
                    "Use the supplied credential tokens, never invent a password. "
                    "Never assume a dropdown offers Yes/No. Open it to inspect its "
                    "options first, then use exact option text. If selection fails, "
                    "read the returned available choices and correct the answer; "
                    "never proceed to Submit with unfinished required fields. "
                    "For free-text answers, use only supplied applicant/resume facts. "
                    "For onsite/relocation answers include the applicant's earliest "
                    "available date and location restrictions rather than implying "
                    "immediate availability. Remote weekly hours do not establish immediate "
                    "onsite availability outside the applicant's currently permitted location. "
                    "Do not describe CPT/OPT as employer visa sponsorship. "
                    "Do not turn the employer's research or desired qualifications into "
                    "claims about the applicant's past work. Express new domains as "
                    "interests or learning goals, not established experience. "
                    "After account creation or rejected sign-in, use action=verify_email "
                    "to check the current employer's recent Gmail verification mail "
                    "before trying password reset. Do not use social footer icons as login. "
                    "This is a form action task. Use the browser tool protocol below."
                )
            # Rebuild tab state at the instant of capture. A tab can open or
            # close while the prompt is being prepared; this final block is
            # authoritative and guarantees that the star identifies the page
            # in the attached screenshot.
            try:
                _capture_tabs_block = _format_open_tabs(_list_open_tabs(driver))
                _capture_url = driver.current_url or ""
                _capture_title = driver.title or ""
            except Exception:
                _capture_tabs_block = _tabs_block
                _capture_url = ""
                _capture_title = ""
            prompt += (
                "\n\nAUTHORITATIVE TAB STATE AT SCREENSHOT CAPTURE:\n"
                + _capture_tabs_block
                + "\nThe attached screenshot depicts the starred tab exactly.\n"
                + f"Active title: {_capture_title!r}\nActive URL: {_capture_url}"
            )
            _cur_ss_hash = hashlib.sha1(
                (png_b64[:2000] + png_b64[-2000:]).encode()
            ).hexdigest()
            if _cur_ss_hash == last_screenshot_hash:
                consecutive_same_screenshot += 1
            else:
                consecutive_same_screenshot = 0
            last_screenshot_hash = _cur_ss_hash
            if easy_apply and consecutive_same_screenshot >= 3:
                feedback_lines.append(
                    "CRITICAL: The screenshot has NOT CHANGED for "
                    f"{consecutive_same_screenshot} consecutive turns. "
                    "Your previous actions had NO visible effect. You MUST "
                    "try a COMPLETELY DIFFERENT strategy: "
                    "(1) For every dropdown/select/combobox, return action=select "
                    "on the closed field with exact option text from EMPTY FIELDS; "
                    "the executor uses verified CDP/JS. "
                    "(2) For stuck fields: scroll to reveal them, or try a "
                    "different UI path. "
                    "(3) If nothing works, return "
                    '{"actions":[{"action":"stuck","reasoning":"..."}]}.'
                )
            elif easy_apply and consecutive_same_screenshot >= 2:
                feedback_lines.append(
                    "WARNING: The screenshot looks IDENTICAL to the previous "
                    "turn — your last action had no visible effect. Try a "
                    "DIFFERENT approach this turn (different verb or target; "
                    "dropdowns must use action=select with exact option text)."
                )
            log(
                f"[visual] asking Gemini (mode={model_mode}, "
                f"screenshot_bytes={len(png_b64) // 4 * 3 if png_b64 else 0}, "
                f"segments={max(1, len(_segments))})…"
            )
            if _controller is not None:
                prompt += _controller.tool_request()
                if _external_result_ready_at is not None:
                    log("[external-tool] Sending next observation "
                        f"{time.monotonic() - _external_result_ready_at:.2f}s after local verification.")
                    _external_result_ready_at = None
            t0 = time.time()
            _prev_require_ss = os.environ.get("AUTO_APPLY_REQUIRE_SCREENSHOT_FIRST")
            try:
                reply = ""
                if (
                    _accessibility_first and _controller is not None and _field_key
                    and _ax_ref_map and not _rejected_field
                    and not _browser_protocol_failures and _field_key not in _failed_field_plans
                    and not any(ref.get("input_type") == "password" for ref in _ax_ref_map.values())
                ):
                    from json_syntax import quote_object_keys

                    os.environ["AUTO_APPLY_REQUIRE_SCREENSHOT_FIRST"] = "0"
                    log("[external-tool] Asking Gemini with an accessibility snapshot first.")
                    reply = gemini_ask.plan_from_accessibility(
                        prompt + "\nOBSERVATION FOR THIS REQUEST: No screenshot is attached. "
                        "Use only the accessibility snapshot of the starred tab. "
                        "For a field action, provide its exact current ref. "
                        'Return {"request_screenshot":true} if the tree is insufficient.',
                        model_mode,
                    )
                    _ax_payload, _ = _extract_json_payload(quote_object_keys(reply or ""))
                    _ax_action, _ = _controller.receive_tool_call(_ax_payload, required=True)
                    if not _ax_action or _ax_action.get("ref", "").lower() not in _ax_ref_map:
                        reply = ""
                        _accessibility_first = False
                        log("[external-tool] Accessibility-only reply was insufficient; using the screenshot.")
                    if not reply:
                        if not _controller.current(observe(driver)):
                            log("[external-tool] Page changed during accessibility planning; recapturing.")
                            if _controller.exhausted and not _keep_current_job:
                                return "stuck"
                            continue
                        prompt += _controller.tool_request()
                os.environ["AUTO_APPLY_REQUIRE_SCREENSHOT_FIRST"] = "1"
                if not reply and _rejected_field and not _rejected_field["retried"]:
                    _rejected_field["retried"] = True
                    log("[external-target] Asking Gemini browser again for " + _field_focus["label"])
                    reply = gemini_ask(prompt, png_b64, _seg_tmp_paths or None, model_mode)
                elif not reply and _browser_first and _browser_protocol_failures >= 2:
                    _browser_protocol_failures = 0
                    reply = gemini_ask.plan_after_target_rejection(
                        prompt + "\nBrowser recovery returned an invalid tool call twice. "
                        "Return one action for the current observation.",
                        png_b64, _seg_tmp_paths or None, model_mode,
                    )
                    if not reply:
                        run_visual_apply.last_review_reason = "Repeated invalid browser tool calls and no API fallback available."
                        return "needs_user"
                elif not reply and _browser_first and _field_key and _failed_field_plans.get(_field_key) in ("browser", "api"):
                    reply = gemini_ask.plan_after_target_rejection(
                        prompt + "\nGemini browser did not commit this field. Return one exact action for the same field.",
                        png_b64, _seg_tmp_paths or None, model_mode,
                    )
                    if not reply:
                        run_visual_apply.last_review_reason = _form_stall_review_reason([_field_focus["label"]])
                        log("[external-agent] API fallback unavailable for " + _field_focus["label"])
                        return "stuck"
                elif not reply and not _field_key and _browser_first and _browser_target_failures >= 2 and not _browser_target_api_used:
                    _browser_target_api_used = True
                    reply = gemini_ask.plan_after_target_rejection(
                        prompt + "\nThe last browser plans were rejected. Return exact refs from the current accessibility tree.",
                        png_b64, _seg_tmp_paths or None, model_mode,
                    )
                    if not reply:
                        run_visual_apply.last_review_reason = "Repeated ambiguous form targets and no API fallback available."
                        return "needs_user"
                elif not reply:
                    reply = gemini_ask(prompt, png_b64, _seg_tmp_paths or None, model_mode)
                if reply:
                    if _field_key:
                        _failed_field_plans[_field_key] = getattr(gemini_ask, "last_plan_source", "browser") or "browser"
                        if _failed_field_plans[_field_key] == "api":
                            _api_field_attempts[_field_key] = _api_field_attempts.get(_field_key, 0) + 1
                    _form_prompt_sent = True
                    if _email_recovery is not None:
                        _email_recovery.needs_form_prompt = False
            finally:
                if _prev_require_ss is None:
                    os.environ.pop("AUTO_APPLY_REQUIRE_SCREENSHOT_FIRST", None)
                else:
                    os.environ["AUTO_APPLY_REQUIRE_SCREENSHOT_FIRST"] = _prev_require_ss
                for _sp in _seg_tmp_paths:
                    try:
                        os.unlink(_sp)
                    except Exception:
                        pass
            t1 = time.time()
            log(f"[visual] Gemini replied in {t1 - t0:.1f}s ({len(reply or '')} chars)")
        except Exception as exc:
            if _controller is not None and acknowledge_upload_confirmation(driver, exc):
                log("[external-documents] Resume upload confirmation cleared; refreshing the form.")
                continue
            log(f"[visual] Gemini ask raised: {exc}")
            traceback.print_exc()
            if _dead_session_error(exc):
                # Never convert a dead browser into a "failed job": the
                # caller must rebuild the session and retry.
                raise
            return "fail"

        if _controller is not None:
            _live_observation = observe(driver)
            if not _controller.current(_live_observation):
                if _controller.can_retarget(_live_observation):
                    _, _live_refs = _cdp_accessibility_snapshot(
                        driver, max_elements=180, ref_prefix="s1ax", log=log
                    )
                    if not _controller.bind(_live_observation, observe(driver)):
                        _controller.record_tool_result("rejected", "The form changed during target refresh.")
                        log("[external-agent] Form changed during target refresh; requesting a new plan.")
                        continue
                    _ax_ref_map = rebind_captured_refs(_ax_ref_map, _live_refs)
                    log(
                        "[external-agent] Same page updated; refreshed live controls. Each named target will be verified before input."
                    )
                else:
                    _controller.record_tool_result("rejected", "The page or tab changed before the action could run.")
                    log(
                        f"[external-agent] {_controller.feedback}; no stale actions executed"
                    )
                    if _controller.exhausted and not _keep_current_job:
                        return "stuck"
                    continue

        # Verbose: log the FULL reply (truncated) so the user can see what
        # Gemini actually said. Useful for diagnosing "Gemini gave the right
        # answer but OS-level didn't fire" reports.
        _trunc = (reply or "")[:600].replace("\n", "\\n")
        if easy_apply:
            log(f"[visual] Gemini reply (first 600 chars): {_trunc}")
        else:
            log(
                f"[visual] Gemini reply received ({len(reply or '')} chars); raw credential text suppressed"
            )

        # Something-went-wrong error detection in Gemini's reply (user
        # 2026-06-27). If Gemini says the page showed an error / something
        # went wrong, reload the page AND reset Gemini, then re-ask.
        _structured_browser_turn = (
            _controller is not None
            and getattr(gemini_ask, "structured_browser_calls", False) is True
            and getattr(gemini_ask, "last_plan_source", "") == "browser"
        )
        _reply_lower = "" if _structured_browser_turn else (reply or "").lower()
        if return_on_action_failure and any(
            phrase in _reply_lower
            for phrase in (
                "action failed to execute",
                "action could not be executed",
                "unable to execute the action",
                "unable to perform the action",
                "could not perform the action",
                "cannot interact with the page",
                "can't interact with the page",
            )
        ):
            log(
                "[visual] Gemini reported that the visible action could not be "
                "executed — handing the current page to Playwright MCP"
            )
            return "action_failed"
        _error_words = (
            "something went wrong",
            "an error occurred",
            "an error has occurred",
            "internal server error",
            "page error",
            "we encountered an error",
            "couldn't load",
            "failed to load",
            "the page didn't load",
            "page failed to load",
        )
        if any(w in _reply_lower for w in _error_words):
            _error_reload_count += 1
            if _error_reload_count > MAX_ERROR_RELOADS:
                log(
                    f"[visual] {MAX_ERROR_RELOADS} consecutive error reloads "
                    "reached — giving up as STUCK"
                )
                return "stuck"
            log(
                f"[visual] Gemini detected a page error ({_error_reload_count}/"
                f"{MAX_ERROR_RELOADS}) — reloading page and resetting Gemini"
            )
            if reset_gemini is not None:
                try:
                    reset_gemini()
                except Exception as _rg_exc:
                    log(f"[visual] Gemini reload hook raised: {_rg_exc}")
            try:
                _send_os_key("F5")
                time.sleep(0.15)
                _send_os_hotkey("ctrl", "r")
                _wait_for_page_load(
                    driver, timeout_s=12.0, log=log, label="error recovery reload"
                )
            except Exception as _rl_exc:
                log(f"[visual] page reload after error raised: {_rl_exc}")
            continue

        # EMPTY reply = transport failure (image attach incomplete, send
        # refused, watchdog bailed on a hung tab) — NOT a model decision.
        # Re-ask on a fresh turn instead of synthesizing STUCK (standing
        # rule: only Gemini's explicit STUCK verb ends a run; live
        # 2026-06-12: 3/4 images pasted → not sent → empty reply ended the
        # whole run on turn 1 and dropped it into SOM's bad labeling).
        if not (reply or "").strip():
            # If this was a FULL-PAGE (multi-image) prompt, the empty reply is
            # most likely Gemini choking on too many attached images (live
            # 2026-06-18: 7 images -> 0-char reply). DEGRADE to one screenshot
            # per prompt and retry immediately — re-sending the same N images
            # would just fail again. This keeps the job moving (NOT skipped)
            # and does not burn the transport-failure budget.
            if _segments and _fullpage_runtime["on"]:
                _fullpage_runtime["on"] = False
                log(
                    "[visual] empty reply on a full-page multi-image prompt "
                    f"({1 + len(_seg_tmp_paths)} attachments containing "
                    f"{len(_segments)} screens) — DEGRADING to single-"
                    "screenshot-per-prompt and retrying (job continues)."
                )
                continue
            consecutive_empty_replies += 1
            if consecutive_empty_replies >= 3:
                log(
                    "[visual] 3 consecutive empty Gemini replies — "
                    "transport is broken; returning fail"
                )
                return "fail"
            log(
                f"[visual] empty Gemini reply "
                f"({consecutive_empty_replies}/3) — retrying with a fresh "
                "capture next turn"
            )
            continue
        consecutive_empty_replies = 0

        _tool_action = None
        if _controller is not None:
            from external_agent_controller import FreshBrowserReply
            from json_syntax import quote_object_keys

            _payload, _ = _extract_json_payload(quote_object_keys(reply))
            _tool_action, _tool_error = _controller.receive_tool_call(
                _payload, required=_structured_browser_turn,
                fresh=isinstance(reply, FreshBrowserReply),
            )
            if (_tool_action is not None and _structured_browser_turn
                    and isinstance(_payload, dict) and "call_id" not in _payload):
                log("[external-tool] Matched the completed browser reply to the acknowledged request.")
            if _tool_error:
                if _structured_browser_turn:
                    _browser_protocol_failures += 1
                    remember_field_rejection(driver.current_url, _field_focus, _tool_error)
                _controller.record_tool_result("rejected", _tool_error)
                _controller.invalidate(_tool_error)
                log(f"[external-tool] Rejected call: {_tool_error}")
                if _controller.exhausted and not _keep_current_job:
                    return "stuck"
                continue
            _browser_protocol_failures = 0
            _controller.record_tool_result(
                "unverified", "No verified action result. Inspect the fresh page before retrying."
            )
        actions = ([_normalize_action(_tool_action)] if _tool_action is not None else
                   _parse_gemini_actions(
                       reply or "", max_actions=_MAX_SCREENSHOT_ACTIONS * max(1, len(_segments))
                   ))
        if _field_focus:
            _allowed_field_actions = {"type", "paste", "select", "click", "upload"}
            _field_actions = [a for a in actions if a.get("action") in _allowed_field_actions]
            if not _field_actions:
                if _controller is not None:
                    _reason = "The action did not address the focused field."
                    _controller.record_tool_result("rejected", _reason)
                    remember_field_rejection(driver.current_url, _field_focus, _reason)
                log("[external-agent] No usable action for the focused field; taking a fresh observation.")
                continue
            def action_priority(action):
                ref = str(action.get("ref") or action.get("element_ref") or "").lower()
                raw = _ax_ref_map.get(ref, {})
                matches = matches_focused_field(
                    _field_focus, raw.get("group_name") or raw.get("name"), raw.get("dom_id"),
                )
                return (matches, action.get("action") != "click")

            actions = [max(_field_actions, key=action_priority)]
        elif not easy_apply:
            actions = actions[:1]
        # AX refs are screen-scoped (s1ax1, s2ax3, ...). Derive SCREEN before
        # ordering/scroll restoration even when Gemini omitted redundant x/y.
        for _action in actions:
            _ref = (
                str(_action.get("ref") or _action.get("element_ref") or "")
                .strip()
                .lower()
            )
            _ref_screen = re.match(r"s(\d+)ax\d+$", _ref)
            if _ref_screen and not _action.get("screen"):
                _action["screen"] = int(_ref_screen.group(1))

        # GEMINI UI / PARSE FAILURE (reply present but no usable action JSON,
        # e.g. "Gemini said\nPASS"). This is a Gemini CHAT-UI problem, not a
        # real STUCK and definitely not a page CAPTCHA — so do NOT let it fall
        # through to the STUCK handler (which runs the captcha solver). Reload
        # the Gemini chat and re-ask, up to 3 attempts, then give up (user
        # 2026-06-18). A genuine STUCK from Gemini carries valid JSON and is
        # NOT caught here.
        if _is_parse_failure_actions(actions):
            consecutive_parse_failures += 1
            _why = (actions[0].get("reasoning") if actions else "") or ""
            if consecutive_parse_failures >= 3:
                log(
                    f"[visual] 3rd Gemini UI/parse failure ({_why[:80]}) — "
                    "giving up on this page (NOT a captcha)."
                )
                return "stuck"
            log(
                f"[visual] Gemini UI/parse failure "
                f"({consecutive_parse_failures}/3): {_why[:80]} — reloading "
                "the Gemini chat and re-asking (no captcha)."
            )
            if reset_gemini is not None:
                try:
                    reset_gemini()
                except Exception as _rg_exc:
                    log(f"[visual] Gemini reload hook raised: {_rg_exc}")
            continue
        consecutive_parse_failures = 0

        if _segments:
            # A coordinate from a full-page batch is safe only when Gemini
            # explicitly identifies its labeled panel. Defaulting a missing
            # value to SCREEN 1 caused verified OS clicks on unrelated job-copy
            # elements. Fall back before executing even one coordinate.
            _missing_or_bad_screen = []
            for _action_no, _action in enumerate(actions, start=1):
                if _action.get("x") is None and _action.get("y") is None:
                    continue
                try:
                    _explicit_screen = int(_action.get("screen"))
                except (TypeError, ValueError):
                    _explicit_screen = 0
                if not 1 <= _explicit_screen <= len(_segments):
                    _missing_or_bad_screen.append(_action_no)
            if _missing_or_bad_screen:
                _fullpage_runtime["on"] = False
                log(
                    "[visual] full-page reply omitted/invalidated explicit SCREEN "
                    f"numbers for action(s) {_missing_or_bad_screen}; refusing all "
                    "coordinates and DEGRADING to a fresh single-viewport prompt"
                )
                continue
            actions = _order_actions_by_screen(actions, len(_segments), log=log)

        if _auth_force_reset or _auth_reset_in_progress:
            _guarded_actions = []
            for _auth_action in actions:
                _auth_desc = " ".join(
                    str(_auth_action.get(key) or "")
                    for key in ("target_desc", "reasoning", "text")
                ).lower()
                if any(
                    phrase in _auth_desc
                    for phrase in (
                        "create account",
                        "create an account",
                        "sign up",
                        "register",
                    )
                ):
                    log(
                        "[visual-auth] rejected Gemini Create Account action because "
                        "Forgot Password is mandatory"
                    )
                    continue
                _guarded_actions.append(_auth_action)
            actions = _guarded_actions
            if not actions:
                log(
                    "[visual-auth] no allowed reset action remained; taking a fresh "
                    "screenshot instead of executing the wrong auth branch"
                )
                continue

        def _seg_scroll_for(action: dict) -> bool:
            """Restore the scroll offset of the screenshot this action's
            coordinates came from (full-page capture only). Returns True iff
            the scroll landed (so the coordinates are now live); False means
            the caller must NOT fire the coordinate (would hit a wrong
            element)."""
            if not _seg_y_by_screen:
                return True
            k = _action_screen(action, len(_seg_y_by_screen))
            return _scroll_to_segment(
                driver,
                _seg_y_by_screen.get(k, _seg_y_by_screen.get(1, 0.0)),
                modal=easy_apply,
            )

        # Denormalize 0..1000 → viewport pixel coords (user 2026-06-08).
        # Gemini returns NORMALIZED coords (its native bounding-box format)
        # to avoid DPI / screenshot-rescaling mismatches that previously
        # caused (604,338) → wrong element.
        vw_n, vh_n = 0, 0
        for _vp_try in range(2):
            try:
                vw_n = int(driver.execute_script("return window.innerWidth;") or 0)
                vh_n = int(driver.execute_script("return window.innerHeight;") or 0)
            except Exception:
                vw_n, vh_n = 0, 0
            if vw_n and vh_n:
                break
            time.sleep(0.4)
        if not vw_n or not vh_n:
            # Without the viewport size, normalized coords cannot be mapped
            # — executing them would OS-click random pixels. Skip the turn.
            log(
                "[visual] viewport size unreadable — skipping this turn's "
                "actions (page/session not ready)"
            )
            continue
        for action in actions:
            _denormalize_action(action, vw_n, vh_n)

        if _controller is not None:
            _decision = _controller.accept_plan(actions)
            if _decision != "execute":
                log(f"[external-agent] {_controller.feedback}; {_decision}")
                if _decision == "stop":
                    if not _keep_current_job:
                        progress = _progress_monitor.status()
                        if progress["stalled"] and progress["required_missing"]:
                            run_visual_apply.last_review_reason = _form_stall_review_reason(
                                progress["required_missing"]
                            )
                            log("[external-recovery] " + run_visual_apply.last_review_reason)
                        return "stuck"
                    _controller.attempts.clear()
                    _controller.replans = 0
                continue
        log(
            f"[visual] received {len(actions)} ordered action(s) for current screenshot"
        )
        for idx, action in enumerate(actions, start=1):
            log(
                f"[visual]   action {idx}: verb={action.get('action')!r} "
                f"screen={action.get('screen', 1)!r} "
                f"raw_xy=({action.get('_raw_x')},{action.get('_raw_y')}) "
                f"viewport_xy=({action.get('x')},{action.get('y')}) "
                f"text={((action.get('text') or '') if easy_apply else _safe_external_action_text(action))[:40]!r} "
                f"target={action.get('target_desc', '?')[:60]!r} "
                f"reasoning={(action.get('reasoning', '') if easy_apply else '[suppressed]')[:100]!r}"
            )
            if action.get("x") is not None and action.get("y") is not None:
                try:
                    if _segments:
                        log(
                            "[visual]   element preflight deferred until "
                            "that screen is reached"
                        )
                    else:
                        info = _element_at(driver, int(action["x"]), int(action["y"]))
                        action["_preflight_info"] = info
                        log(
                            f"[visual]   element {idx} at viewport({action['x']},{action['y']}): "
                            f"{info.get('tag')}#{info.get('id') or '?'} "
                            f"type={info.get('input_type') or '?'} "
                            f"actionable={info.get('actionable')} "
                            f"text={('***' if not easy_apply and info.get('input_type') == 'password' else (info.get('text') or ''))[:50]!r}"
                        )
                except Exception:
                    pass
        _trace_actions = (
            actions
            if easy_apply
            else [
                {
                    key: (
                        _safe_external_action_text(action) if key == "text" else value
                    )
                    for key, value in action.items()
                    if key not in ("_preflight_info", "reasoning")
                }
                for action in actions
            ]
        )
        _save_trace_screenshot(turn, png_b64, {"actions": _trace_actions})
        png_b64 = ""

        # 3. HAND — execute ordered current-screenshot actions while the
        # screenshot coordinates remain valid.
        actions_executed = 0
        batch_target_rejected = False
        batch_failed = 0
        _batch_recapture_reason = "gemini action list exhausted"
        for action_index, action in enumerate(actions, start=1):
            verb = action.get("action")
            if _field_focus and verb == "upload":
                if str(action.get("file") or "").strip().casefold() != _field_focus["label"].casefold():
                    log("[external-agent] Upload refused: file kind does not match the focused field.")
                    break
            if _blocked_dropdown and verb in (
                "scroll",
                "navigate",
                "url",
                "back",
                "forward",
                "switch_tab",
                "close_tab",
            ):
                history.append(
                    {
                        "turn": turn,
                        "action": verb,
                        "ok": False,
                        "result": "Resolve the current dropdown before leaving it: "
                        + _blocked_dropdown["label"]
                        + "; "
                        + _blocked_dropdown["reason"],
                    }
                )
                log(
                    "[dropdown-recovery] Refused to leave the unresolved dropdown; requesting its exact option."
                )
                should_stop_for_refresh = True
                break
            _live_observation = observe(driver) if _controller is not None else None
            if _controller is not None and not _controller.current(_live_observation):
                if _controller.can_retarget(_live_observation):
                    _, _live_refs = _cdp_accessibility_snapshot(
                        driver, max_elements=180, ref_prefix="s1ax", log=log
                    )
                    if not _controller.bind(_live_observation, observe(driver)):
                        log("[external-agent] Form changed during target refresh; stopping this batch.")
                        should_stop_for_refresh = True
                        break
                    _ax_ref_map = rebind_captured_refs(_ax_ref_map, _live_refs)
                    log(
                        "[external-agent] Updated live controls before verifying the next named target."
                    )
                else:
                    log(
                        f"[external-agent] {_controller.feedback}; discarding remaining actions"
                    )
                    should_stop_for_refresh = True
                    break
            if (
                _controller is not None
                and job_context.get("dry_run")
                and action_boundary(action)
            ):
                log(
                    "[external-agent] DRY RUN: stopping before navigation, upload, account or submit action"
                )
                return "dry_run"

            # Snapshot tab count + URL BEFORE the action so a navigation /
            # new-tab spawn can be detected post-action. User 2026-06-08:
            # wait for the loaded page before screenshotting Gemini's next
            # turn so it sees the destination, not a blank loader.
            _pre_handles_n = 0
            _pre_url = ""
            try:
                _pre_handles_n = len(driver.window_handles)
            except Exception:
                pass
            try:
                _pre_url = driver.current_url or ""
            except Exception:
                pass
            _arm_nav_token(driver)

            # Full-page capture: scroll to the segment this action's
            # coordinates came from BEFORE validation + execution.
            if (
                action.get("x") is not None
                or action.get("y") is not None
                or action.get("ref")
                or action.get("element_ref")
            ):
                _seg_landed = _seg_scroll_for(action)
                if _segments and not _seg_landed:
                    # The page could not be returned to this segment's offset
                    # (scroll-jacking page, e.g. Workday). Firing the coordinate
                    # now would hit the WRONG element. Rather than skip the job,
                    # AUTO-DEGRADE this page to the reliable one-screenshot-per-
                    # prompt mode and re-capture immediately — the rest of this
                    # full-page batch is suspect (all later actions need the same
                    # or a further scroll-back). Work already done on earlier
                    # screens this turn stands; the page then completes one
                    # viewport at a time. NO job is skipped (user 2026-06-18:
                    # "it shouldn't just skip ... it will waste my night").
                    _fullpage_runtime["on"] = False
                    log(
                        f"[visual]   full-page scroll-back unreliable on this "
                        f"page (screen {_action_screen(action, len(_segments))} "
                        f"offset not restored) — DEGRADING to single-viewport-"
                        f"per-prompt for the rest of this page and re-capturing. "
                        f"Job continues (not skipped)."
                    )
                    break
                _had_coordinate_fallback = (
                    action.get("x") is not None and action.get("y") is not None
                )
                if action.get("ref") or action.get("element_ref"):
                    _ref_ok, _ref_msg = _resolve_cdp_action_ref(
                        driver, action, _ax_ref_map, log=log
                    )
                    if _ref_ok:
                        log(f"[cdp-agent] {_ref_msg}")
                    elif (_controller is not None and _field_focus
                          and verb in ("type", "paste", "select")):
                        log(f"[cdp-agent] {_ref_msg}; checking the exact focused field against live controls.")
                    elif not _had_coordinate_fallback:
                        if _controller is not None:
                            remember_action_rejection(
                                _pre_url, _field_focus, _progress_state, action, _ref_msg
                            )
                            batch_target_rejected = True
                        _batch_recapture_reason = _ref_msg
                        log(
                            f"[cdp-agent] {_ref_msg}; no visual coordinate "
                            "fallback was supplied, taking a fresh capture"
                        )
                        break
                    else:
                        log(
                            f"[cdp-agent] {_ref_msg}; using Gemini's verified "
                            "screenshot coordinate fallback"
                        )
                if (
                    _segments
                    and action.get("x") is not None
                    and action.get("y") is not None
                ):
                    try:
                        info = _element_at(driver, int(action["x"]), int(action["y"]))
                        action["_preflight_info"] = info
                        log(
                            f"[visual]   reached screen "
                            f"{_action_screen(action, len(_segments))}; "
                            f"element at viewport({action['x']},{action['y']}): "
                            f"{info.get('tag')}#{info.get('id') or '?'} "
                            f"type={info.get('input_type') or '?'} "
                            f"actionable={info.get('actionable')} "
                            f"text={('***' if not easy_apply and info.get('input_type') == 'password' else (info.get('text') or ''))[:50]!r}"
                        )
                        if verb in ("paste", "type") and not info.get("actionable"):
                            _fullpage_runtime["on"] = False
                            _batch_recapture_reason = (
                                "full-page coordinate did not hit a fillable element"
                            )
                            log(
                                "[visual]   coordinate/segment mismatch: "
                                f"{verb} target {action.get('target_desc', '?')!r} "
                                "is not actionable at the reported SCREEN coordinate; "
                                "refusing the OS click and DEGRADING to a fresh "
                                "single-viewport prompt"
                            )
                            break
                    except Exception:
                        pass

            if verb == "done":
                # Require confirmation page text — Gemini DONE alone isn't
                # enough. Settle-based wait (returns instantly on a quiet
                # page) instead of a fixed 0.6s sleep — user 2026-06-11:
                # "as soon as the page is loaded, start immediately".
                _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
                if (not easy_apply) and _submission_rejected(driver):
                    log(
                        "[visual] Gemini said DONE but page shows a spam/error "
                        "rejection — recording host, returning rejected"
                    )
                    _record_spam_host(driver, log)
                    return "submission_rejected"
                if _looks_like_done(driver):
                    log("[visual] DONE confirmed by page state")
                    return "done"
                if _controller is not None:
                    _controller.record_tool_result(
                        "rejected", "The employer confirmation was not observed."
                    )
                log(
                    "[visual] Gemini said DONE but no confirmation text — "
                    "requesting another turn"
                )
                history.append(
                    {
                        "turn": f"{turn}.{action_index}",
                        "action": "done-rejected",
                        "target_desc": action.get("target_desc", ""),
                        "result": "no confirmation text",
                    }
                )
                break

            if verb == "captcha":
                if not easy_apply and browser_scoped_only(driver):
                    if _cloudflare_interstitial(driver) or _visible_captcha_now(driver):
                        run_visual_apply.last_review_reason = "Employer CAPTCHA requires manual verification."
                        log("[visual] Employer CAPTCHA requires manual verification; parking the application.")
                        return "captcha_required"
                    log("[visual] No current challenge was verified; observing the form again.")
                    break
                # Explicit CAPTCHA signal from Gemini → solve, don't pend
                # (user 2026-06-12). Headless runs used to return needs_user
                # here before the solver ran, so an automatically solvable
                # challenge parked the job with no attempt (Amplify 2026-11-08).
                # Always try the local/LLM/hybrid solver first; ask for a human
                # only when every configured solver fails.
                _ctype = (
                    action.get("captcha_type")
                    or action.get("captchaType")
                    or action.get("type")
                )
                _hint = action.get("instruction") or action.get("reasoning")
                if _ctype:
                    log(f"[visual] Gemini reports captcha type={_ctype!r}")
                # A Cloudflare interstitial hides its widget in a shadow root,
                # so the generic solver finds nothing and burns a full sweep.
                # Recover it deterministically first (Pinterest 2026-11-09).
                if _cloudflare_interstitial(driver):
                    if _url_is_known_bot_blocked(driver):
                        log(
                            "[visual] this URL pattern has been Cloudflare-blocked "
                            "repeatedly — parking without another sweep"
                        )
                        return _park_cloudflare_bot_block(driver, log)
                    if _recover_cloudflare_interstitial(driver, log):
                        log(
                            "[visual] Cloudflare interstitial cleared — "
                            "re-capturing page"
                        )
                        history.append(
                            {
                                "turn": f"{turn}.{action_index}",
                                "action": "captcha",
                                "result": "cleared",
                            }
                        )
                        break
                    # Non-interactive bot management exposes nothing to click
                    # and survives reloads. Park as a bot block so triage can
                    # retry later instead of sweeping every turn.
                    log(
                        "[visual] Cloudflare bot block persists after automatic "
                        "recovery — parking as bot_block"
                    )
                    return _park_cloudflare_bot_block(driver, log)
                if _try_captcha_solver(
                    driver,
                    log,
                    captcha_type=_ctype,
                    hint_text=_hint,
                    rounds=1 if _proactive_captcha_attempts else None,
                    fast=bool(_proactive_captcha_attempts),
                    force=True,
                ):
                    log("[visual] captcha cleared — re-capturing page")
                    history.append(
                        {
                            "turn": f"{turn}.{action_index}",
                            "action": "captcha",
                            "result": "solved",
                        }
                    )
                    break
                # The challenge can clear between the screenshot and the
                # solver call. Re-probe before parking: if no widget is left
                # AND this is not a Cloudflare interstitial the block is gone
                # and the job can continue (Pinterest 2026-11-09).
                _cf_cleared = _wait_for_cloudflare_clear(driver, log)
                if _cf_cleared or (
                    not _cloudflare_interstitial(driver)
                    and not _visible_captcha_now(driver)
                ):
                    log(
                        "[visual] captcha is gone (challenge auto-cleared) — "
                        "re-capturing page instead of pending the job"
                    )
                    history.append(
                        {
                            "turn": f"{turn}.{action_index}",
                            "action": "captcha",
                            "result": "cleared",
                        }
                    )
                    break
                if _controller is not None and (
                    job_context.get("auto_submit", True) is False
                    or job_context.get("background_only")
                ):
                    run_visual_apply.last_review_reason = (
                        "Visible CAPTCHA could not be solved automatically; "
                        "human completion required"
                    )
                    log(
                        "[external-agent] CAPTCHA solver could not clear the "
                        "challenge; human completion required"
                    )
                    return "needs_user"
                log("[visual] captcha not solved — pending the job")
                return "stuck"

            if verb == "stuck":
                # Gemini often calls a Cloudflare interstitial STUCK. Recover
                # it deterministically and park as a bot block when it is
                # genuinely non-interactive (Pinterest 2026-11-09).
                if _cloudflare_interstitial(driver):
                    if _url_is_known_bot_blocked(driver):
                        log(
                            "[visual] this URL pattern has been Cloudflare-blocked "
                            "repeatedly — parking without another sweep"
                        )
                        return _park_cloudflare_bot_block(driver, log)
                    if _recover_cloudflare_interstitial(driver, log):
                        log(
                            "[visual] Cloudflare interstitial cleared — "
                            "resuming the apply"
                        )
                        history.append(
                            {
                                "turn": f"{turn}.{action_index}",
                                "action": "stuck",
                                "result": "cloudflare cleared, resuming",
                            }
                        )
                        break
                    log(
                        "[visual] Cloudflare bot block persists after automatic "
                        "recovery — parking as bot_block"
                    )
                    return _park_cloudflare_bot_block(driver, log)
                if _keep_current_job:
                    history.append(
                        {
                            "turn": turn,
                            "action": "method-recovery",
                            "ok": False,
                            "result": "Stay on this job. Reobserve the field and try method=os after CDP failed, or request user assistance. Do not dismiss.",
                        }
                    )
                    log(
                        "[external-recovery] Gemini STUCK requests a fresh recovery attempt; same application retained."
                    )
                    break
                # A STUCK caused by a CAPTCHA must trigger the solver FIRST
                # (user 2026-06-12: Gemini said STUCK on an Arkose 'tap on
                # things that fold/bend' challenge — that pended a solvable
                # job). _try_captcha_solver is a fast no-op when no captcha is
                # actually present, so it's safe to run on every STUCK.
                if (
                    job_context.get("auto_submit", True)
                    and not job_context.get("background_only")
                    and (easy_apply or not browser_scoped_only(driver))
                    and _try_captcha_solver(driver, log)
                ):
                    log("[visual] captcha solved after STUCK — resuming apply")
                    history.append(
                        {
                            "turn": f"{turn}.{action_index}",
                            "action": "stuck",
                            "result": "captcha solved, resuming",
                        }
                    )
                    break
                log(f"[visual] STUCK — {action.get('reasoning', '')}")
                if _ad is not None:
                    try:
                        _ad.dump(
                            driver,
                            reason="visual_stuck",
                            som_map={},
                            page_field_index=None,
                            gemini_reply=reply,
                            feedback="\n".join(feedback_lines),
                            extra={
                                "turn": turn,
                                "history": history[-10:],
                                "url": cur_url,
                                "actions": actions,
                            },
                            log=log,
                        )
                    except Exception:
                        pass
                return "stuck"

            # Later actions rely on coordinates from the original screenshot.
            # Refuse the rest of the current-screenshot action list if the
            # element under a coordinate no longer matches what was visible
            # when Gemini planned it.
            if not easy_apply:
                if (
                    verb == "click"
                    and _external_target_label(action.get("target_desc", ""))
                    in _CREATE_ACCOUNT_TARGETS
                    and _auth_create_attempted
                ):
                    history.append(
                        {
                            "turn": turn,
                            "action": "signup-already-attempted",
                            "ok": False,
                            "result": "An account credential/signup attempt is already saved. Use Sign In, email verification, or password recovery; do not create the account again.",
                        }
                    )
                    log(
                        "[external-auth] Refused repeated account creation; use the saved login and verify its email."
                    )
                    if _switch_to_signin(driver, log):
                        # Re-observe the sign-in view on the next turn so the
                        # saved credentials are filled and submitted there.
                        should_stop_for_refresh = True
                    break
                if (
                    verb == "click"
                    and _external_target_label(action.get("target_desc", ""))
                    in _CREATE_ACCOUNT_TARGETS
                    and not _auth_create_attempted
                ):
                    # Taleo clears the whole registration form on a premature
                    # Register click ("You must enter a user name"), so the
                    # per-turn fills never accumulate. Fill every identity
                    # field deterministically first; only refuse if that
                    # cannot complete the form.
                    _missing_identity = _registration_identity_missing(driver)
                    if _missing_identity:
                        _filled_registration = _complete_registration_identity_fields(
                            driver,
                            _hand_ctx.get("credential_values") or {},
                            log=log,
                        )
                        if _filled_registration:
                            history.append(
                                {
                                    "turn": turn,
                                    "action": "registration-fields-filled",
                                    "ok": True,
                                    "result": "Filled registration fields: "
                                    + ", ".join(_filled_registration),
                                }
                            )
                            should_stop_for_refresh = True
                            break
                        history.append(
                            {
                                "turn": turn,
                                "action": "registration-field-missing",
                                "ok": False,
                                "result": "Before Register, fill these empty fields: "
                                + ", ".join(_missing_identity),
                            }
                        )
                        log(
                            "[external-auth] Register refused: empty registration "
                            "fields: " + ", ".join(_missing_identity)
                        )
                        break
                if verb == "click" and _external_target_label(
                    action.get("target_desc", "")
                ) in {"sign in", "log in", "login"}:
                    from external_form_controls import fill_local_login

                    if fill_local_login(
                        driver, _hand_ctx.get("credential_values") or {}
                    ):
                        log(
                            "[external-auth] Login fields populated from local credentials; Chrome autofill replaced."
                        )
                    elif driver.execute_script(
                        "return Array.from(document.querySelectorAll('input[type=password]')).some(e=>e.getClientRects().length&&!e.disabled);"
                    ):
                        history.append(
                            {
                                "turn": turn,
                                "action": "login-values-unverified",
                                "ok": False,
                                "result": "Login fields did not match local credentials; do not submit unverified values. Re-observe and fill the intended fields.",
                            }
                        )
                        log(
                            "[external-auth] Sign In refused: local credential values were not verified."
                        )
                        break
                grounded, grounding_message = _ground_external_action(
                    driver, action, _ax_ref_map, log, focus=_field_focus,
                    require_exact_label=_tool_action is not None and not action.get("ref"),
                )
                if not grounded and grounding_message.startswith((
                    "external target not uniquely grounded",
                    "Captured ref is unknown",
                    "Captured ref contradicts",
                )):
                    batch_target_rejected = True
                if grounded and not easy_apply:
                    from education_consistency import future_enrollment_issue
                    from external_deterministic import saved_boolean_choice_issue
                    from external_form_controls import focused_field_owns_option

                    target = _ax_ref_map.get(action.get("ref"), {})
                    if _field_focus and verb != "upload" and not matches_focused_field(
                        _field_focus, target.get("group_name") or target.get("name"), target.get("dom_id"),
                    ):
                        if not (
                            action.get("action") == "click"
                            and target.get("role") in {"option", "menuitem"}
                            and focused_field_owns_option(driver, _field_focus, action.get("_target_token"))
                        ):
                            grounded, grounding_message = False, "Action does not belong to the focused field."
                    if verb == "click" and target.get("role") == "checkbox":
                        agreement_label = next(
                            (label for label in (target.get("option_name"), target.get("name"))
                             if is_application_agreement(label)), None
                        )
                        if agreement_label:
                            action["_application_agreement"] = agreement_label
                    if verb == "click" and target.get("role") == "button" and action.get("_target_token"):
                        action["_final_application_submit"] = is_final_apply_control(
                            driver, target_token=action["_target_token"]
                        )
                    enrollment_issue = future_enrollment_issue(
                        target.get("group_name")
                        or target.get("name")
                        or action.get("target_desc", ""),
                        action.get("text")
                        or target.get("option_name")
                        or target.get("name", ""),
                        _education_records,
                    )
                    if enrollment_issue:
                        grounded, grounding_message = False, enrollment_issue
                    group = target.get("group_name")
                    sibling_options = (
                        ref.get("option_name", "") for ref in _ax_ref_map.values()
                        if group and ref.get("group_name") == group and not ref.get("invalid_reason")
                    )
                    saved_issue = saved_boolean_choice_issue(
                        action, target, _deterministic_facts, sibling_options
                    )
                    if saved_issue:
                        grounded, grounding_message = False, saved_issue
                if not grounded:
                    remember_action_rejection(
                        _pre_url, _field_focus, _progress_state, action, grounding_message
                    )
                    log(
                        f"[external-target] refused action {action_index}: {grounding_message}"
                    )
                    history.append(
                        {
                            "turn": f"{turn}.{action_index}",
                            "action": verb,
                            "target_desc": action.get("target_desc", ""),
                            "result": grounding_message,
                            "ok": False,
                        }
                    )
                    if (
                        action_index < len(actions)
                        and actions[action_index].get("action")
                        in ("paste", "type", "select")
                        and not _blocked_dropdown
                    ):
                        log(
                            "[external-agent] No input executed for rejected target; verifying the next independent field instead of discarding it."
                        )
                        continue
                    should_stop_for_refresh = True
                    break
                verb = action.get("action")
                from external_form_controls import optional_messaging_optin

                if optional_messaging_optin(driver, action):
                    log(
                        "[external-agent] Optional messaging opt-in left unchanged; continuing the application."
                    )
                    history.append(
                        {
                            "turn": turn,
                            "action": "optional-opt-in-skipped",
                            "ok": True,
                            "result": "Optional SMS/marketing preference is unspecified. Leave it unchanged; complete the application fields.",
                        }
                    )
                    continue
            pre_info = action.get("_preflight_info")
            if pre_info and action.get("x") is not None and action.get("y") is not None:
                try:
                    cur_info = _element_at(driver, int(action["x"]), int(action["y"]))
                except Exception:
                    cur_info = {}
                if not _same_element_signature(pre_info, cur_info):
                    log(
                        f"[visual] current-screenshot actions stopped before "
                        f"action {action_index}: "
                        f"target changed from {_element_signature(pre_info)} "
                        f"to {_element_signature(cur_info)}"
                    )
                    history.append(
                        {
                            "turn": f"{turn}.{action_index}",
                            "action": "screenshot-action-stale",
                            "target_desc": action.get("target_desc", ""),
                            "result": "target changed before execution",
                            "ok": False,
                        }
                    )
                    break

            _pre_visual_fp = _visual_page_fingerprint(driver) if _controller is None else None
            if (
                _controller is not None
                and verb == "click"
                and manual_review_reason(action)[0] == "paused_before_submit"
            ):
                _submit_state = progress_state(driver)
                _unfinished = _submit_state.get("missing", []) + _submit_state.get("invalid", [])
                if _unfinished:
                    history.append(
                        {
                            "turn": turn,
                            "action": "required-field-missing",
                            "ok": False,
                            "result": "Before Submit, complete: "
                            + ", ".join(_unfinished),
                        }
                    )
                    log(
                        "[external-agent] Submit refused: missing required fields: "
                        + ", ".join(_unfinished)
                    )
                    break
                _education_errors = education_issues(
                    _submit_state.get("fields", []), _education_records
                )
                if _education_errors:
                    history.append(
                        {
                            "turn": turn,
                            "action": "education-mismatch",
                            "ok": False,
                            "result": "Correct education before Submit: "
                            + "; ".join(_education_errors),
                        }
                    )
                    log(
                        "[external-agent] Submit refused: education does not match the source resume."
                    )
                    break
            if (
                not easy_apply
                and verb in ("type", "paste")
                and action.get("_password_input")
            ):
                # The planner chooses a field, never a password. Resolve credentials locally.
                _new_password_field = _new_password_target(driver, action["_target_token"])
                _password_token = (
                    "{{NEW_ACCOUNT_PASSWORD}}"
                    if _new_password_field is True
                    else "{{SITE_PASSWORD}}"
                )
                if _new_password_field is None or not (_hand_ctx.get("credential_values") or {}).get(_password_token):
                    run_visual_apply.last_review_reason = "No locally configured credential for the verified password field."
                    log("[external-auth] " + run_visual_apply.last_review_reason)
                    return "needs_user"
                action["text"] = _password_token
                if _new_password_field and re.search(
                    r"create account|sign up|register", driver.title or "", re.I
                ):
                    _local_signup_started = True
            if (
                _controller is not None
                and job_context.get("auto_submit", True) is False
            ):
                _local_password = str(
                    (_hand_ctx.get("credential_values") or {}).get(
                        "{{NEW_ACCOUNT_PASSWORD}}"
                    )
                    or ""
                )
                _configured_password_authorized = bool(
                    job_context.get("allow_account_setup")
                    and _local_password
                    and str(action.get("text") or "")
                    in (
                        "{{NEW_ACCOUNT_PASSWORD}}",
                        "{{SITE_PASSWORD}}",
                        _local_password,
                    )
                )
                from external_form_controls import application_data_consent

                _application_consent_authorized = bool(
                    job_context.get("allow_application_consents")
                    and application_data_consent(driver, action)
                )
                review_status, review_reason = manual_review_reason(
                    action,
                    configured_password_authorized=_configured_password_authorized,
                    application_consent_authorized=_application_consent_authorized,
                )
                if review_status == "paused_before_submit":
                    _review_state = progress_state(driver)
                    _missing_at_review = list(_review_state.get("missing") or [])
                    _missing_at_review.extend("Correct " + label for label in _review_state.get("invalid", []))
                    for _kind in _review_state.get(
                        "requested_documents", ("resume", "cover")
                    ):
                        _document = _hand_ctx["upload_paths"].get(_kind)
                        if _document and not attachment_present(
                            _document, _kind, _review_state.get("attached_files") or []
                        ):
                            _missing_at_review.append(f"Attach {_kind} document")
                    if _missing_at_review:
                        log(
                            f"[external-agent] Submit refused: required fields still missing: {_missing_at_review}"
                        )
                        history.append(
                            {
                                "turn": f"{turn}.{action_index}",
                                "action": "review-incomplete",
                                "target_desc": "Required application fields",
                                "result": "Fill these required fields before final review: "
                                + "; ".join(_missing_at_review),
                                "ok": False,
                            }
                        )
                        should_stop_for_refresh = True
                        break
                if review_status:
                    log(
                        f"[external-agent] REVIEW PAUSE: {review_reason}; action was NOT executed"
                    )
                    run_visual_apply.last_review_reason = review_reason
                    return review_status
            _transition_before = (
                _external_transition_state(driver)
                if not easy_apply and _requires_external_transition(action)
                else {}
            )
            try:
                ok, msg = _execute_hand_action(driver, action, log, ctx=_hand_ctx)
            except Exception as exc:
                ok, msg = False, f"executor raised: {exc}"
                traceback.print_exc()

            # A click that opened a native OS file-picker dialog would stall
            # every later screenshot (the dialog is invisible to Selenium).
            # Dismiss it and turn the action into explicit Gemini feedback.
            if (
                verb == "click"
                and not job_context.get("background_only")
                and _find_native_file_dialog()
            ):
                _dismiss_native_file_dialog(log)
                ok = False
                msg = (
                    "click opened a native OS file-picker dialog — it was "
                    "dismissed. NEVER click upload buttons; use "
                    'action="upload" with "file":"resume|cover|combined|'
                    'transcript" instead.'
                )

            actions_executed += 1

            # Full diagnostics from the hand layer.
            log(
                f"  [hand] action={action_index}/{len(actions)} verb={verb!r} "
                f"{('OK' if ok else 'FAIL')} — {msg}"
            )
            log(f"  [verify] {_local_verification_summary(action, ok, msg)}")
            try:
                url_after = driver.current_url
                page_text_len = (
                    driver.execute_script(
                        "return (document.body && document.body.innerText || '').length;"
                    )
                    or 0
                )
                log(
                    f"  [hand] url-after={_short_url(url_after)!r} body_text_len={page_text_len}"
                )
            except Exception:
                pass
            history.append(
                {
                    "turn": f"{turn}.{action_index}",
                    "action": verb,
                    "target_desc": action.get("target_desc", ""),
                    "result": msg,
                    "ok": ok,
                }
            )

            if _controller is not None:
                _field_identity = _ax_ref_map.get(action.get("ref"), {})
                _is_dropdown_input = verb == "select" or (
                    verb in ("paste", "type")
                    and _field_identity.get("role") == "combobox"
                )
                if _is_dropdown_input and not ok:
                    _blocked_dropdown = {
                        "url": driver.current_url,
                        "label": _field_identity.get("name")
                        or action.get("target_desc", ""),
                        "dom_id": _field_identity.get("dom_id"),
                        "reason": msg,
                    }
                    _blocked_dropdown["value"] = next(
                        (
                            f.get("value")
                            for f in progress_state(driver)["fields"]
                            if (
                                f.get("id")
                                and f["id"] == _blocked_dropdown.get("dom_id")
                            )
                            or f.get("label") == _blocked_dropdown["label"]
                        ),
                        None,
                    )
                elif ok and _blocked_dropdown and _is_dropdown_input:
                    if (
                        _blocked_dropdown.get("dom_id")
                        and _blocked_dropdown["dom_id"] == _field_identity.get("dom_id")
                    ) or _blocked_dropdown["label"] == _field_identity.get("name"):
                        _blocked_dropdown = None

            if not ok and return_on_action_failure:
                log(
                    "[visual] OS action failed verification — handing the "
                    "current page to Playwright MCP"
                )
                return "action_failed"

            # Track repetition / failed-action streaks for the next prompt.
            cur_target = action.get("target_desc", "")
            if cur_target == last_target_desc and not ok:
                consecutive_repeat += 1
            elif not ok:
                consecutive_repeat = 1
                last_target_desc = cur_target
            else:
                consecutive_repeat = 0
                last_target_desc = cur_target
            consecutive_failed_actions = consecutive_failed_actions + 1 if not ok else 0
            if consecutive_failed_actions >= 5:
                if not _keep_current_job:
                    log("[visual] 5 consecutive failed actions — bailing as STUCK")
                    return "stuck"
                log(
                    "[external-recovery] Repeated input failure; retaining job and requesting another method."
                )
                consecutive_failed_actions = 0

            # Wait just enough after field fills; navigation-ish actions stop
            # the current-screenshot action list and get a full settle + fresh
            # screenshot.
            refresh_after_action = _must_refresh_after_action(action, ok)
            # A scroll only moves the viewport — it does NOT load a new page,
            # so it gets the FAST settle (next screenshot the instant the page
            # is quiet) rather than the 2s page-change settle (user 2026-06-13:
            # "remove the 1s gap on scrolling"). It still forces a fresh
            # screenshot because the coordinates moved.
            if _controller is None or not ok or verb not in ("type", "paste", "select"):
                _settle_after_action(
                    driver,
                    settle_seconds=(
                        _FAST_ACTION_SETTLE_SECONDS
                        if (verb == "scroll" or not refresh_after_action)
                        else _PAGE_CHANGE_SETTLE_SECONDS
                    ),
                )

            try:
                now_url = driver.current_url
            except Exception:
                now_url = last_url
            if now_url != last_url:
                log(f"[visual] URL changed: {last_url!r} → {now_url!r}")
            last_url = now_url

            if easy_apply and ok and refresh_after_action and easy_step_before:
                easy_step_after = _easy_apply_step_signature(driver)
                if easy_step_after and easy_step_after != easy_step_before:
                    log(
                        "[visual] easy-apply step advanced via OS action; "
                        "returning to deterministic driver"
                    )
                    log(f"[visual] easy-apply step after: {easy_step_after[:180]}")
                    return "advanced"

            # Did this action spawn a new tab OR navigate? Navigation commit
            # and tab spawn are ASYNC: the instantaneous check here used to
            # race the browser and lose — the OLD document still reported
            # readyState=complete + the old URL, so no load wait ran and the
            # next screenshot showed the PREVIOUS page. Poll a short grace
            # window for the nav token vanishing / a new handle / a URL
            # change, THEN block until the destination finishes loading.
            # User 2026-06-11: "after web page loads get settled then take
            # ss — ss of previous page was being sent; same for new tab".
            if verb in ("switch_tab", "open_tab"):
                _nav_kind = "nav"
            elif ok and refresh_after_action and verb in ("click", "key"):
                # Scrolls never navigate — only clicks and key presses
                # (Enter submit) pay the nav-commit grace poll. And only
                # NAVIGATION-LOOKING targets (links, buttons, Next/Submit/
                # Apply wording) pay the full grace; other clicks (expand a
                # section, open a menu) get a 0.35s quick check so the next
                # screenshot fires the moment the action completes (user
                # 2026-06-11: "as soon as the web action is completed,
                # take the ss").
                _pf = action.get("_preflight_info") or {}
                _desc_l = (action.get("target_desc") or "").lower()
                _navish = (
                    (_pf.get("tag") or "").lower() in ("a", "button")
                    or (_pf.get("input_type") or "").lower() in ("submit", "button")
                    or (_pf.get("role") or "").lower() in ("button", "link")
                    or any(
                        w in _desc_l
                        for w in (
                            "next",
                            "submit",
                            "continue",
                            "apply",
                            "review",
                            "save",
                            "start",
                            "sign in",
                            "log in",
                            "login",
                            "agree",
                            "accept",
                            "confirm",
                            "finish",
                        )
                    )
                )
                _nav_kind = _poll_nav_or_new_tab(
                    driver,
                    _pre_handles_n,
                    _pre_url,
                    log=log,
                    grace_s=(_NAV_COMMIT_GRACE_S if _navish else 0.35),
                )
            else:
                _nav_kind = "none"
                try:
                    if len(driver.window_handles) > _pre_handles_n:
                        _nav_kind = "new_tab"
                    elif (driver.current_url or "") != _pre_url:
                        _nav_kind = "nav"
                except Exception:
                    pass
            if _nav_kind == "new_tab":
                # Switch focus to the newly opened tab (last in handle list)
                # so the load wait + next screenshot land on the right page.
                try:
                    driver.switch_to.window(driver.window_handles[-1])
                    log(f"  [tabs] new tab spawned; switching to it for load wait")
                except Exception:
                    pass
                _wait_for_page_load(driver, timeout_s=12.0, log=log, label="new tab")
                _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
            elif _nav_kind == "nav":
                _wait_for_page_load(
                    driver, timeout_s=10.0, log=log, label=f"after {verb}"
                )
                _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
            if _nav_kind != "none":
                try:
                    last_url = driver.current_url or last_url
                except Exception:
                    pass
                # A later navigation may also land on an embedded cross-origin
                # ATS form (multi-step flows). Re-enter it so OS input keeps
                # working without the iframe hit-test barrier (user 2026-06-15).
                if not easy_apply:
                    try:
                        if _maybe_enter_embedded_ats_iframe(driver, log):
                            last_url = driver.current_url or last_url
                            _settle_after_action(driver, _PAGE_CHANGE_SETTLE_SECONDS)
                    except Exception:
                        pass

            ok, msg, _nav_corrected = _promote_observed_navigation(ok, msg, _nav_kind)
            if _nav_corrected:
                log(
                    "  [verify] corrected prior action failure because the "
                    f"browser produced {_nav_kind}"
                )
                history[-1]["ok"] = True
                history[-1]["result"] = msg
                consecutive_failed_actions = 0
                consecutive_repeat = 0

            _external_action_delivered = bool(ok)
            if not easy_apply and ok and _requires_external_transition(action):
                ok, transition_message = _verify_external_transition(
                    driver, _transition_before
                )
                msg = f"{msg}; {transition_message}"
                history[-1]["ok"] = ok
                history[-1]["result"] = msg
                log(
                    f"  [verify-transition] {'OK' if ok else 'FAIL'} — {transition_message}"
                )

            if _email_recovery is not None and verb == "click":
                _auth_action_name = _external_target_label(
                    action.get("target_desc", "")
                )
                if (
                    _auth_action_name in _CREATE_ACCOUNT_TARGETS
                    and _local_signup_started
                    and _external_action_delivered
                ):
                    _auth_create_attempted = True
                    _auth_create_submits += 1
                    if ok and not _registration_form_present(driver):
                        _auth_saved = _store_created_site_credential(
                            driver.current_url,
                            _hand_ctx.get("credential_values"),
                            log=log,
                            notes="Employer accepted signup; email activation may still be required",
                        )
                if (
                    _auth_action_name == "reset password"
                    and not ok
                    and _email_recovery.queries >= 2
                    and not _email_recovery.activation_confirmed
                ):
                    run_visual_apply.last_review_reason = (
                        "Employer password-reset request rejected; email activation is unconfirmed. Workspace result: "
                        + _email_recovery.last_status
                    )
                    log(
                        "[external-auth] Password reset rejected after Workspace checks; preserving the application for review instead of repeating account requests."
                    )
                    return "needs_user"
                if _auth_action_name in _CREATE_ACCOUNT_TARGETS or (
                    _auth_action_name in {"sign in", "log in", "login"} and not ok
                ):
                    if _email_recovery.recover(driver):
                        if (
                            _local_signup_started
                            and _email_recovery.activation_confirmed
                        ):
                            _store_created_site_credential(
                                cur_url,
                                _hand_ctx.get("credential_values"),
                                log=log,
                                notes="Configured signup credential; employer email activation confirmed",
                            )
                        history.append(
                            {
                                "turn": turn,
                                "action": "verify_email",
                                "ok": True,
                                "result": "Employer email verification step performed; re-observe before login",
                            }
                        )
                    elif (
                        _auth_action_name in {"sign in", "log in", "login"}
                        and not ok
                        and _email_recovery.queries >= 3
                    ):
                        run_visual_apply.last_review_reason = (
                            "Account verification pending: Gemini Workspace returned "
                            + _email_recovery.last_status
                        )
                        log(
                            "[external-auth] Login still rejected after bounded Workspace verification checks; retaining the application for user review."
                        )
                        return "needs_user"

            if _controller is not None:
                _after = observe(driver)
                _material_state_changed = (
                    _after is not None and _controller.expected != _after
                )
                _action_feedback = _controller.after_action(_after, verb=verb, ok=ok)
                if _field_key and _failed_field_plans.get(_field_key) == "api":
                    _api_field_feedback[_field_key] = (
                        " ".join(msg.split())[:1800] if not ok else
                        "The browser executed the prior operation. Inspect the refreshed field and complete any open selection."
                    )
                _controller.record_tool_result(
                    "failed" if not ok else "unverified" if _action_feedback else "verified",
                    _action_feedback or "The local browser check passed for this operation.",
                )
                if _rejected_field and ok and not _action_feedback and (
                    verb in ("type", "paste", "select", "upload")
                    or (verb == "click" and _ax_ref_map.get(action.get("ref"), {}).get("role")
                        in ("checkbox", "radio", "switch"))
                ):
                    _rejected_field = None
                _external_result_ready_at = time.monotonic()
                if _action_feedback:
                    log(f"[external-agent] {_action_feedback}")
                _progress_state = progress_state(driver)
                _progress_monitor.update(_progress_state)
                if callable(job_context.get("progress_callback")):
                    job_context["progress_callback"](_progress_state)
            else:
                _post_visual_fp = _visual_page_fingerprint(driver)
                _material_state_changed = bool(
                    _pre_visual_fp and _post_visual_fp and _pre_visual_fp != _post_visual_fp
                )
            # Fresh-image gate: keep executing Gemini's ordered actions while
            # the screenshot remains geometrically valid. Re-capture only
            # after an observed page/UI change, an explicit viewport/tab
            # operation, a failed action, or successful exhaustion of the
            # complete action list.
            should_stop_for_refresh = bool(
                not ok
                or _nav_kind != "none"
                or _material_state_changed
                or (
                    not easy_apply
                    and verb == "select"
                    and not msg.startswith("already selected:")
                )
                or verb
                in (
                    "scroll",
                    "dismiss",
                    "switch_tab",
                    "open_tab",
                    "close_tab",
                    "reload",
                    "back",
                    "forward",
                    "navigate",
                    "url",
                )
            )
            _atomic_dropdown_keys = bool(
                ok
                and easy_apply
                and _nav_kind == "none"
                and _continues_atomic_dropdown_key_sequence(actions, action_index)
            )
            if _atomic_dropdown_keys:
                # The popup/focus change is the intended result of the click
                # or navigation key.  The queued key is meaningful only while
                # that exact popup remains open, so do not throw it away for a
                # screenshot refresh between ArrowDown and Enter.
                should_stop_for_refresh = False
                log(
                    "[visual] dropdown interaction is mid-sequence; continuing "
                    "queued OS navigation key before recapturing"
                )
            if _nav_kind != "none":
                _batch_recapture_reason = f"observed {_nav_kind}"
            elif _material_state_changed:
                _batch_recapture_reason = "visible page/action state changed"
            elif not ok:
                _batch_recapture_reason = "action failed verification"
            elif should_stop_for_refresh:
                _batch_recapture_reason = f"{verb} invalidated screenshot coordinates"
            if ok:
                batch_failed = 0
                last_ok_verb = verb
            if not ok and verb in ("verify", "verify_email"):
                _verify_email_failures += 1
                if _verify_email_failures >= MAX_VERIFY_EMAIL_FAILURES:
                    # Only a real email-code/link wall justifies parking the
                    # job. Live run 2026-11-05 (Crowe): a refused password
                    # reset made Gemini guess verify_email twice; the page
                    # never asked for a code, yet the job was parked as
                    # verification_blocked until "Gmail renewal".
                    try:
                        from email_verification_recovery import (
                            page_asks_for_verification,
                        )

                        _verification_wall = page_asks_for_verification(driver)
                    except Exception:
                        _verification_wall = True
                    if _verification_wall:
                        log(
                            f"[visual] {_verify_email_failures} verification attempts "
                            "could not obtain a code — reporting VERIFICATION_BLOCKED "
                            "instead of looping on the same screen"
                        )
                        return "verification_blocked"
                    log(
                        "[visual] verification action failed but this page has no "
                        "email-code wall; continuing with the current auth/recovery state"
                    )
                    _verify_email_failures = 0
            if (
                _segments
                and easy_apply
                and not ok
                and _nav_kind == "none"
                and action_index < len(actions)
            ):
                # Full-page batch: a failed/refused action must NEVER throw
                # away the remaining screens' actions — refusals have no page
                # side effects, and each later action re-scrolls to its own
                # segment and re-verifies its own target before executing, so
                # skipping is always safe. The failure goes into history →
                # next turn's prompt. Only 3 CONSECUTIVE failures stop the
                # batch (that means real layout drift or a dead session, not
                # a stray miss). Live 2026-06-12: the old total-2 rule let a
                # designed upload miss + one edge-coordinate refusal kill
                # every screen-2..4 action.
                batch_failed += 1
                if batch_failed < 3:
                    should_stop_for_refresh = False
                    log(
                        f"[visual] action {action_index} failed — skipping "
                        "it and continuing the full-page sequence "
                        "(failure reported to Gemini next turn)"
                    )
                else:
                    log(
                        f"[visual] {batch_failed} consecutive failures — "
                        "layout likely shifted; stopping for a fresh capture"
                    )
            if (
                _segments
                and easy_apply
                and ok
                and _nav_kind == "none"
                and not _material_state_changed
                and verb in ("click", "key", "upload", "verify")
                and action_index < len(actions)
            ):
                # Full-page batch: Gemini was promised the driver only stops
                # for a real navigation/page change, a failed verification,
                # or the final Next/Submit action. A verified click/key/
                # upload that did NOT navigate keeps the per-segment
                # coordinates valid (each action re-scrolls to its own
                # segment and re-probes the element signature first), so
                # continue the sequence instead of dropping screens 2..N
                # (user 2026-06-12: "only screen 1 actions executed").
                should_stop_for_refresh = False
                log(
                    f"[visual] verified {verb} did not navigate; continuing "
                    "full-page sequence to the next screen/action"
                )

            if _controller is not None and (
                not ok
                or (action_boundary(action) and not msg.startswith("already selected:"))
            ):
                should_stop_for_refresh = True
                _batch_recapture_reason = (
                    "external action boundary; observe before dependent actions"
                )
            if (
                _controller is not None
                and ok
                and verb == "select"
                and _nav_kind == "none"
                and str(action.get("method", "")).lower() != "os"
                and msg.startswith(
                    (
                        "committed dropdown value verified:",
                        "native option verified",
                        "already selected:",
                    )
                )
                and action_index < len(actions)
                and actions[action_index].get("action") in ("paste", "type", "select")
                and str(actions[action_index].get("method", "")).lower() != "os"
            ):
                _before_refresh = observe(driver)
                _, _live_refs = _cdp_accessibility_snapshot(
                    driver, max_elements=180, ref_prefix="s1ax", log=log
                )
                if _controller.can_retarget(_before_refresh) and _controller.bind(
                    _before_refresh, observe(driver)
                ):
                    _ax_ref_map = rebind_captured_refs(_ax_ref_map, _live_refs)
                    should_stop_for_refresh = False
                    log(
                        "[external-agent] Dropdown committed; rebound remaining field targets before continuing this batch."
                    )
            if should_stop_for_refresh:
                if ok:
                    log(
                        f"[visual] freshness gate: {_batch_recapture_reason}; "
                        "taking a fresh screenshot"
                    )
                else:
                    log(
                        "[visual] stopping current-screenshot actions after failed action"
                    )
                break

        if actions_executed and not should_stop_for_refresh:
            if _controller is None:
                _settle_after_action(driver, _FAST_ACTION_SETTLE_SECONDS)
            log(
                "[visual] freshness gate: Gemini action list exhausted "
                "successfully; taking a fresh screenshot"
            )

        # Post-turn checks (user 2026-06-27):
        # 1. Check if the page shows a "something went wrong" error.
        #    If so, reload and re-ask Gemini.
        _page_error = _page_has_error(driver)
        if _page_error and not _submission_rejected(driver):
            _error_reload_count += 1
            if _error_reload_count > MAX_ERROR_RELOADS:
                log(
                    f"[visual] {MAX_ERROR_RELOADS} error reloads exhausted "
                    "— giving up as STUCK"
                )
                return "stuck"
            log(
                f"[visual] page error detected ({_error_reload_count}/"
                f"{MAX_ERROR_RELOADS}): {_page_error!r} — reloading"
            )
            if reset_gemini is not None:
                try:
                    reset_gemini()
                except Exception:
                    pass
            try:
                if job_context.get("background_only"):
                    driver.refresh()
                else:
                    _send_os_key("F5")
                    time.sleep(0.15)
                    _send_os_hotkey("ctrl", "r")
                _wait_for_page_load(
                    driver, timeout_s=12.0, log=log, label="error page reload"
                )
            except Exception:
                pass
            continue

        # 2. Account-created detection: if Gemini was creating an account
        #    and the actions succeeded (create-account pages have "create
        #    account", "sign up", "register" in the URL or page text), set
        #    the flag so subsequent turns tell Gemini to sign in instead.
        if not _account_created:
            try:
                _cur_url_l = (driver.current_url or "").lower()
                _page_text_l = (
                    driver.execute_script(
                        "return (document.body && document.body.innerText) || '';"
                    )
                    or ""
                ).lower()
            except Exception:
                _cur_url_l = ""
                _page_text_l = ""
            _page_has_signup = any(
                w in _page_text_l
                for w in (
                    "create account",
                    "create an account",
                    "create an ibmid",
                    "create your account",
                    "create your ibmid",
                    "sign up",
                    "register",
                )
            )
            _url_has_signup = any(
                w in _cur_url_l
                for w in (
                    "signup",
                    "sign-up",
                    "register",
                    "create-account",
                    "createaccount",
                )
            )
            _recent_actions = [h.get("action", "") for h in history[-4:]]
            _was_doing_signup = any(
                "create" in a or "sign" in a or "register" in a or "verify" in a
                for a in _recent_actions
            )
            if (_page_has_signup or _url_has_signup) and _was_doing_signup:
                # We're actively working on account creation — don't set flag
                # yet. Wait until the page changes away from signup.
                pass
            elif not _page_has_signup and not _url_has_signup and _was_doing_signup:
                # We were doing signup and now the page has moved past it
                # (logged in or verification sent). Set the flag.
                _account_created = True
                log(
                    "[visual] account creation appears complete — flagging "
                    "account_created so future turns tell Gemini to sign in"
                )
                _store_created_site_credential(
                    _cur_url_l,
                    _hand_ctx.get("credential_values"),
                    log=log,
                )

        if _browser_first:
            if actions_executed == 0 and batch_target_rejected:
                _browser_target_failures += 1
                log(f"[external-target] Consecutive batches blocked by target verification: {_browser_target_failures}")
                if _browser_target_api_used and _browser_target_failures >= 4:
                    run_visual_apply.last_review_reason = "The form still has ambiguous targets after browser and API replanning."
                    return "needs_user"
            else:
                _browser_target_failures = 0
        if actions_executed == 0:
            log(
                "[visual] no executable action in current-screenshot list; "
                "requesting fresh screenshot"
            )

    log(f"[visual] reached max_turns ({max_turns}) — STUCK")
    return "stuck"


__all__ = [
    "run_visual_apply",
    "run_mcp_native_prompt_visual",
    "run_mcp_visual_fallback",
]

#!/usr/bin/env python3
"""
Account management for the job-tailor auto-apply bot.

Features:
- Plaintext credential storage in site_credentials.json
- Auto-login and auto-signup on external job portals
- Gmail IMAP OTP reading
- Password generation with site-specific adaptation
- Credential export to DOCX
"""

from __future__ import annotations

import email as email_mod
import imaplib
import json
import os
import re
import secrets
import string
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# Load .env file if present (for GMAIL_APP_PASSWORD etc.)
try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    # Fallback: manually read .env if python-dotenv not installed
    _env_path = Path(__file__).resolve().parent / ".env"
    if _env_path.exists():
        for _line in _env_path.read_text().splitlines():
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _, _v = _line.partition("=")
                os.environ.setdefault(_k.strip(), _v.strip())

try:
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.remote.webelement import WebElement

    _SELENIUM_OK = True
except ImportError:
    _SELENIUM_OK = False

BASE_DIR = Path(__file__).resolve().parent
CREDENTIALS_JSON = BASE_DIR / "site_credentials.json"
PENDING_JOBS_JSON = BASE_DIR / "pending_jobs.json"
# ── Default credentials ──────────────────────────────────────────────────────
from application_identity import application_email, matching_application_credential

DEFAULT_EMAIL = application_email()
ALT_EMAIL = DEFAULT_EMAIL


def _configured_new_account_password() -> str:
    """Read the account-creation password from applicant.json when configured."""
    try:
        data = json.loads((BASE_DIR / "applicant.json").read_text(encoding="utf-8"))
        value = str(
            (data.get("credentials", {}) or {}).get("new_account_password") or ""
        )
        if value:
            return value
    except Exception:
        pass
    return os.environ.get("AUTO_APPLY_NEW_ACCOUNT_PASSWORD", "")


BASE_PASSWORD = _configured_new_account_password()
GMAIL_IMAP_HOST = "imap.gmail.com"
GMAIL_IMAP_PORT = 993

# ── SMS gateway domains (carrier email-to-SMS forwarders) ───────────────────
# When a verification code comes to your phone via SMS, US carriers can
# forward it to your Gmail at <10-digit-number>@<gateway-domain>. Listed
# below are the major US carriers — extend as needed. Per user 2026-05-24
# request: pick up SMS-forwarded OTPs from Gmail alongside regular email
# OTPs. To enable: ask your carrier to enable SMS-to-email forwarding (or
# use the carrier's app/web portal), then any SMS containing a code lands
# in Gmail with the sender's domain matching one of these.
_SMS_GATEWAY_DOMAINS = (
    "tmomail.net",  # T-Mobile, Sprint (post-merger), MetroPCS
    "mailmymobile.net",  # Mint Mobile (T-Mobile MVNO — user's carrier 2026-06-12)
    "vtext.com",  # Verizon (SMS)
    "vzwpix.com",  # Verizon (MMS — sometimes used for codes)
    "txt.att.net",  # AT&T (SMS)
    "mms.att.net",  # AT&T (MMS)
    "messaging.sprintpcs.com",  # Sprint legacy
    "pm.sprint.com",  # Sprint legacy MMS
    "msg.fi.google.com",  # Google Fi
    "vmobl.com",  # Virgin Mobile
    "vmpix.com",  # Virgin Mobile MMS
    "mymetropcs.com",  # MetroPCS legacy
    "mmst5.tracfone.com",  # TracFone
    "email.uscc.net",  # US Cellular
    "mms.uscc.net",  # US Cellular MMS
    "sms.mycricket.com",  # Cricket
    "mms.mycricket.com",  # Cricket MMS
    "vtext.net",  # Verizon alt
    "page.metropcs.com",  # MetroPCS page
)

# Google Voice "Forward messages to email": texts to a GV number arrive in
# Gmail from "<from-number>.<gv-number>.<id>@txt.voice.google.com" — the
# local part is NOT a bare phone number, so it gets its own rule below.
_GV_FORWARD_DOMAIN = "txt.voice.google.com"

# iPhone-Shortcuts SMS forwarding (Mint Mobile / any carrier with no
# SMS-to-email): the phone emails each verification text to the applicant's
# own Gmail. The Shortcut MUST use one of these subjects so the scanner
# treats the message with SMS priority (sender is the user, not a carrier).
_SMS_FORWARD_SUBJECT_MARKERS = (
    "sms code forward",
    "sms forward",
    "forwarded sms",
    "text message forward",
    "sms code",
)


def _is_sms_forward_subject(subject: str) -> bool:
    """True when an email subject marks an iPhone-Shortcut SMS forward."""
    s = (subject or "").strip().lower()
    return any(m in s for m in _SMS_FORWARD_SUBJECT_MARKERS)


def _is_sms_gateway_sender(from_addr: str) -> bool:
    """True if *from_addr* looks like an SMS-to-email gateway address.

    Matches "<digits>@<known-carrier-domain>" plus Google Voice forwards
    (dotted local part). Accepts the full RFC-2822 "Name <addr@domain>"
    form by stripping to the bare address first.
    """
    if not from_addr:
        return False
    # Strip "Name <addr>" wrapping.
    m = re.search(r"<([^>]+)>", from_addr)
    raw = (m.group(1) if m else from_addr).strip().lower()
    if "@" not in raw:
        return False
    local, _, domain = raw.partition("@")
    if domain == _GV_FORWARD_DOMAIN:
        return True
    if domain not in _SMS_GATEWAY_DOMAINS:
        return False
    # Local part is the phone number (digits only, 7-15 chars).
    return bool(re.fullmatch(r"\+?\d{7,15}", local))


# ── Detection signals ────────────────────────────────────────────────────────
_CAPTCHA_SIGNALS = (
    "captcha",
    "hcaptcha",
    "recaptcha",
    "cf-challenge",
    "cf_chl",
    "checking your browser",
    "prove you are human",
)

_LOGIN_SIGNALS = (
    "sign in",
    "log in",
    "login",
    "already have an account",
)

_SIGNUP_SIGNALS = (
    "create account",
    "create an account",
    "register",
    "sign up",
    "signup",
    "create profile",
    "join now",
    "get started",
    "create your account",
    "don't have an account",
    "new here",
    "sign up free",
    "sign up for free",
    "create a free account",
    "start for free",
    "join for free",
    "new user",
    "new account",
    "registration",
)

# URL fragments that indicate a signup page
_SIGNUP_URL_SIGNALS = (
    "/sign_up",
    "/signup",
    "/register",
    "/create-account",
    "/create_account",
    "/join",
    "/new-account",
    "/registration",
    "/onboarding",
)

# URL fragments that indicate a login page
_LOGIN_URL_SIGNALS = (
    "/sign_in",
    "/signin",
    "/login",
    "/log-in",
    "/auth",
)

_OTP_SIGNALS = (
    "enter the code",
    "verification code",
    "one-time password",
    "one time password",
    "otp",
    "sent to your email",
    "enter code",
    "confirm your email",
    "verify your email",
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def domain_for_url(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return url.lower()[:60]


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _page_text(driver: Any) -> str:
    if driver is None:
        return ""
    chunks: list[str] = []
    for attr in ("current_url", "title", "page_source"):
        try:
            chunks.append(str(getattr(driver, attr, "")))
        except Exception:
            pass
    if _SELENIUM_OK:
        try:
            chunks.append(driver.find_element(By.TAG_NAME, "body").text)
        except Exception:
            pass
    return " ".join(chunks).lower()


def _find_first_visible(driver: Any, selectors: list[tuple]) -> Any:
    """Find the first visible element matching any of the selectors."""
    for by, sel in selectors:
        try:
            elements = driver.find_elements(by, sel)
            for el in elements:
                if el.is_displayed():
                    return el
        except Exception:
            continue
    return None


def _fill_input(element: Any, value: str) -> None:
    """Clear and set value on an input element. Uses JS for speed, falls back to send_keys."""
    try:
        element.click()
        time.sleep(0.1)
    except Exception:
        pass
    # Primary: JS set value + dispatch events (fastest, works with React/Angular)
    try:
        driver = element.parent
        driver.execute_script(
            "var el = arguments[0]; var val = arguments[1];"
            "el.focus();"
            "el.value = '';"
            "el.value = val;"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "el.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true}));"
            "el.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true}));",
            element,
            value,
        )
        # Verify it was set
        actual = element.get_attribute("value") or ""
        if actual == value:
            return
    except Exception:
        pass
    # Fallback: clear + send_keys (no char-by-char, just paste the whole string)
    try:
        element.clear()
    except Exception:
        pass
    try:
        element.send_keys(value)
    except Exception:
        pass


def _extract_site_identity(driver: Any) -> list[str]:
    """
    Extract company/site name keywords from the current page.
    Pulls from: page title, <h1>/<h2> headings, <img> alt text (logos),
    meta tags, and the URL domain itself.
    Returns a list of keywords useful for searching the credential store.
    """
    keywords: list[str] = []
    if driver is None:
        return keywords

    # 1. Domain parts from URL (e.g. "app.dataannotation.tech" -> ["dataannotation"])
    try:
        host = urlparse(driver.current_url).netloc.lower()
        # Strip www. and common subdomains
        for prefix in ("www.", "app.", "jobs.", "boards.", "careers.", "apply."):
            if host.startswith(prefix):
                host = host[len(prefix) :]
        # Take the main domain name (before TLD)
        domain_name = host.split(".")[0] if "." in host else host
        if len(domain_name) >= 3:
            keywords.append(domain_name)
        # Also add full host without TLD parts
        keywords.append(host)
    except Exception:
        pass

    if not _SELENIUM_OK:
        return keywords

    # 2. Page title
    try:
        title = driver.title or ""
        if title:
            # Remove common suffixes like "| Login", "- Sign Up", etc.
            for sep in [" | ", " - ", " — ", " – "]:
                if sep in title:
                    title = title.split(sep)[0]
            keywords.append(title.strip())
    except Exception:
        pass

    # 3. H1 and H2 headings (often contain company name)
    for tag in ("h1", "h2"):
        try:
            for el in driver.find_elements(By.TAG_NAME, tag)[:3]:
                if el.is_displayed():
                    txt = (el.text or "").strip()
                    if txt and len(txt) < 100:
                        keywords.append(txt)
        except Exception:
            pass

    # 4. Logo alt text
    try:
        for sel in (
            "img[alt*='logo']",
            "img[class*='logo']",
            "img[id*='logo']",
            "a[class*='logo'] img",
            "div[class*='logo'] img",
            "img[alt]",
        ):
            for el in driver.find_elements(By.CSS_SELECTOR, sel)[:3]:
                alt = (el.get_attribute("alt") or "").strip()
                if alt and len(alt) < 60 and alt.lower() not in ("logo", "icon"):
                    keywords.append(alt)
        # Also check <a> with class logo for text
        for el in driver.find_elements(
            By.CSS_SELECTOR, "a[class*='logo'], div[class*='logo']"
        )[:3]:
            txt = (el.text or "").strip()
            if txt and len(txt) < 60:
                keywords.append(txt)
    except Exception:
        pass

    # 5. Meta description / og:site_name
    try:
        for meta_sel in (
            "meta[property='og:site_name']",
            "meta[name='application-name']",
        ):
            for el in driver.find_elements(By.CSS_SELECTOR, meta_sel):
                content = (el.get_attribute("content") or "").strip()
                if content:
                    keywords.append(content)
    except Exception:
        pass

    # Deduplicate while preserving order
    seen = set()
    unique = []
    for kw in keywords:
        kw_low = kw.lower()
        if kw_low not in seen and kw_low:
            seen.add(kw_low)
            unique.append(kw)
    return unique


# ── Credential Store ─────────────────────────────────────────────────────────


class CredentialStore:
    """
    Stores credentials (email + password) in site_credentials.json.
    Passwords are stored in plaintext for auto-login convenience.
    """

    def __init__(self) -> None:
        raw = _load_json(CREDENTIALS_JSON, {})
        self._data: dict[str, dict] = raw if isinstance(raw, dict) else {}

    def get(self, domain: str, *, log=print) -> dict | None:
        """Return stored credentials for a domain, or None.
        Also checks base domain (e.g. app.example.com -> example.com) and
        subdomain variants stored under different keys.
        """
        log(f"[account] Looking up credentials for domain: {domain}")
        active = {key: value for key, value in self._data.items() if matching_application_credential(value)}
        # Exact match first
        if domain in active:
            log(f"[account] Domain exact match: {domain}")
            return active[domain]
        # Try base domain (strip first subdomain: app.dataannotation.tech -> dataannotation.tech)
        parts = domain.split(".")
        if len(parts) > 2:
            base = ".".join(parts[1:])
            if base in active:
                log(f"[account] Domain base match: {domain} -> {base}")
                return active[base]
        # Try matching stored subdomains against our base domain
        for stored_domain, creds in active.items():
            stored_parts = stored_domain.split(".")
            if len(stored_parts) > 2:
                stored_base = ".".join(stored_parts[1:])
                if stored_base == domain:
                    log(
                        f"[account] Domain reverse match: {domain} <- {stored_domain}"
                    )
                    return creds
            # Also check if one contains the other
            if domain.endswith("." + stored_domain) or stored_domain.endswith(
                "." + domain
            ):
                log(f"[account] Domain suffix match: {domain} ~ {stored_domain}")
                return creds
        log(f"[account] No domain match for: {domain}")
        return None

    def save(
        self,
        domain: str,
        email: str,
        password: str = "",
        job_url: str = "",
        job_title: str = "",
        notes: str = "",
    ) -> None:
        """Save credentials for a domain. Password IS stored."""
        existing = self._data.get(domain, {})
        self._data[domain] = {
            "email": email,
            "password": password or existing.get("password", ""),
            "job_url": job_url or existing.get("job_url", ""),
            "job_title": job_title or existing.get("job_title", ""),
            "created_at": existing.get("created_at", utc_now_iso()),
            "updated_at": utc_now_iso(),
            "notes": notes or existing.get("notes", ""),
        }
        _save_json(CREDENTIALS_JSON, self._data)
        print(f"[account] Saved credentials for {domain} (email={email})")
        # Auto-export to DOCX
        try:
            self._export_to_docx()
        except Exception as exc:
            print(f"[account] DOCX export failed: {exc}")

    def search_by_keywords(self, keywords: list[str]) -> dict | None:
        """
        Fuzzy-search all stored credentials by keywords extracted from the page.
        Checks against: domain key, job_url, job_title, notes.
        Returns the best matching credential entry or None.
        """
        if not keywords:
            return None
        # Normalize keywords
        kw_lower = [k.lower().strip() for k in keywords if len(k.strip()) >= 3]
        if not kw_lower:
            return None

        best_match = None
        best_score = 0
        best_domain = ""
        print(
            f"[account] Searching {len(self._data)} stored credentials with keywords: {kw_lower[:5]}"
        )
        for domain, creds in self._data.items():
            if not matching_application_credential(creds):
                continue
            # Build a search blob from all fields
            blob = " ".join(
                [
                    domain,
                    creds.get("job_url", ""),
                    creds.get("job_title", ""),
                    creds.get("notes", ""),
                    creds.get("email", ""),
                ]
            ).lower()
            score = sum(1 for kw in kw_lower if kw in blob)
            if score > best_score:
                best_score = score
                best_match = creds
                best_domain = domain
        if best_match:
            print(
                f"[account] Keyword match: domain={best_domain}, score={best_score}, email={best_match.get('email', '')}"
            )
        else:
            print(f"[account] No keyword match found in stored credentials")
        return best_match if best_score > 0 else None

    def all_entries(self) -> dict[str, dict]:
        return dict(self._data)

    def _export_to_docx(self) -> None:
        """Export all stored credentials to site_passwords.docx."""
        from docx import Document
        from docx.shared import Pt

        docx_path = BASE_DIR / "site_passwords.docx"
        doc = Document()
        doc.add_heading("Site Credentials", level=1)
        doc.add_paragraph(f"Last updated: {utc_now_iso()}")
        doc.add_paragraph("")

        for domain, creds in sorted(self._data.items()):
            doc.add_heading(domain, level=2)
            table = doc.add_table(rows=0, cols=2)
            table.style = "Table Grid"
            for key, val in [
                ("Email", creds.get("email", "")),
                ("Password", creds.get("password", "")),
                ("Job URL", creds.get("job_url", "")),
                ("Job Title", creds.get("job_title", "")),
                ("Created", creds.get("created_at", "")),
                ("Updated", creds.get("updated_at", "")),
                ("Notes", creds.get("notes", "")),
            ]:
                if val:
                    row = table.add_row()
                    row.cells[0].text = key
                    row.cells[1].text = str(val)
            doc.add_paragraph("")

        doc.save(str(docx_path))
        print(f"[account] Exported credentials to {docx_path.name}")


_cred_store: CredentialStore | None = None


def get_credential_store() -> CredentialStore:
    global _cred_store
    if _cred_store is None:
        _cred_store = CredentialStore()
    return _cred_store


# ── Pending Jobs ──────────────────────────────────────────────────────────────


def save_pending_job(
    url: str,
    title: str = "",
    company: str = "",
    reason: str = "manual_gate",
    notes: str = "",
    resume: str = "",
    cover_letter: str = "",
    combined: str = "",
) -> None:
    data = _load_json(PENDING_JOBS_JSON, [])
    entries: list[dict] = data if isinstance(data, list) else []
    key = url.split("#")[0].rstrip("/")
    entries = [
        entry
        for entry in entries
        if (entry.get("url") or "").split("#")[0].rstrip("/") != key
    ]
    entry = {
        "url": url,
        "original_url": url,
        "blocked_url": url,
        "title": title,
        "company": company,
        "reason": reason,
        "notes": notes,
        "added_at": utc_now_iso(),
    }
    if resume:
        entry["resume"] = resume
    if cover_letter:
        entry["cover_letter"] = cover_letter
    if combined:
        entry["combined"] = combined
    entries.append(entry)
    _save_json(PENDING_JOBS_JSON, entries)
    print(f"[pending] Saved pending job ({reason}): {url}")


def load_pending_jobs() -> list[dict]:
    data = _load_json(PENDING_JOBS_JSON, [])
    return data if isinstance(data, list) else []


def remove_pending_job(url: str) -> None:
    key = url.split("#")[0].rstrip("/")
    entries = [
        entry
        for entry in load_pending_jobs()
        if (entry.get("original_url") or entry.get("url") or "")
        .split("#")[0]
        .rstrip("/")
        != key
    ]
    _save_json(PENDING_JOBS_JSON, entries)


def clear_pending_jobs() -> None:
    _save_json(PENDING_JOBS_JSON, [])


# ── CAPTCHA Detection ─────────────────────────────────────────────────────────


def detect_captcha(driver: Any) -> bool:
    text = _page_text(driver)
    if any(signal in text for signal in _CAPTCHA_SIGNALS):
        return True
    if _SELENIUM_OK and driver is not None:
        for selector in (
            "iframe[src*='recaptcha']",
            "iframe[src*='hcaptcha']",
            "div.g-recaptcha",
            "div[class*='captcha']",
            "div[id*='captcha']",
        ):
            try:
                if any(
                    el.is_displayed()
                    for el in driver.find_elements(By.CSS_SELECTOR, selector)
                ):
                    return True
            except Exception:
                continue
    return False


# ── Page State Detection ──────────────────────────────────────────────────────

# Ollama config for local LLM vision detection
_OLLAMA_HOST = (
    (os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").strip().rstrip("/")
)
_OLLAMA_VISION_MODEL = "gemma4:latest"


_llm_detect_call_count = 0  # Track calls to avoid spamming LLM


def _llm_detect_page_type(driver: Any) -> str:
    """
    Take a screenshot and send to local Gemma4 via Ollama to detect page type.
    Returns one of: "login", "signup", "otp", "captcha", "assessment", "other"
    Falls back to "unknown" if Ollama is unavailable.
    """
    global _llm_detect_call_count
    _llm_detect_call_count += 1

    # No limit — always use LLM when needed
    if False and _llm_detect_call_count > 9999:
        return "unknown"

    if driver is None:
        return "unknown"

    import base64
    import threading

    # Take screenshot in a thread with timeout to avoid blocking
    img_b64 = ""
    ss_error = [None]

    def _take_ss():
        nonlocal img_b64
        try:
            # Method 1: CDP command (fastest, works with undetected-chromedriver)
            result = driver.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})
            img_b64 = result.get("data", "")
            if img_b64:
                return
        except Exception:
            pass
        try:
            # Method 2: get_screenshot_as_base64
            img_b64 = driver.get_screenshot_as_base64()
        except Exception as exc:
            ss_error[0] = exc

    t = threading.Thread(target=_take_ss, daemon=True)
    t.start()
    t.join(timeout=15)  # 15 second max wait

    if not img_b64:
        print(f"[llm-detect] Screenshot failed: {ss_error[0] or 'timeout'}")
        return "unknown"

    # Also get page URL for context
    page_url = ""
    try:
        page_url = driver.current_url
    except Exception:
        pass

    prompt = (
        f"Current URL: {page_url}\n\n"
        "Look at this screenshot of a web page. "
        "What type of page is this? Respond with EXACTLY one word:\n"
        "- signup (if the page is asking the user to create a new account / register / sign up)\n"
        "- login (if the page is asking the user to sign in / log in to an existing account)\n"
        "- otp (if the page is asking for a verification code / OTP)\n"
        "- captcha (if there is a CAPTCHA challenge)\n"
        "- assessment (if there is a quiz / test / coding challenge)\n"
        "- other (if none of the above)\n\n"
        "IMPORTANT: If the page says 'sign up' or 'create account' or 'register' "
        "or has a signup form, answer 'signup'. "
        "If it says 'sign in' or 'log in' or 'login' with email/password fields, answer 'login'. "
        "If it shows BOTH login and signup options, check what the main form is - "
        "if the main heading says 'Login' or 'Sign in' answer 'login', "
        "if it says 'Sign up' or 'Register' answer 'signup'.\n\n"
        "Your answer (one word only):"
    )

    payload = {
        "model": _OLLAMA_VISION_MODEL,
        "prompt": prompt,
        "images": [img_b64],
        "stream": False,
        "options": {
            "temperature": 0.0,
            "num_ctx": 2048,
            "num_predict": 64,
        },
    }

    try:
        from urllib import request as urlrequest
        import json as _json

        req = urlrequest.Request(
            f"{_OLLAMA_HOST}/api/generate",
            data=_json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlrequest.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = _json.loads(raw)
        response_text = str(parsed.get("response", "")).strip().lower()
        # Extract just the first word
        first_word = (
            response_text.split()[0].strip(".,!:;\"'") if response_text else "unknown"
        )
        valid = {"signup", "login", "otp", "captcha", "assessment", "other"}
        result = first_word if first_word in valid else "unknown"
        print(f"[llm-detect] Gemma4 says page is: {result} (raw: {response_text[:60]})")
        return result
    except Exception as exc:
        print(f"[llm-detect] Ollama call failed: {exc}")
        return "unknown"


def _llm_ask_next_action(driver: Any, context: str = "") -> str:
    """
    Send screenshot to Gemma4 and ask what specific action to take next.
    Returns a short instruction string like:
      "click_signup_link", "fill_login_form", "fill_signup_form",
      "click_signup_tab", "enter_otp", "solve_captcha", "none"
    """
    if driver is None:
        return "none"

    import base64
    import threading as _thr

    img_b64 = ""

    def _take_ss2():
        nonlocal img_b64
        try:
            result = driver.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})
            img_b64 = result.get("data", "")
            if img_b64:
                return
        except Exception:
            pass
        try:
            img_b64 = driver.get_screenshot_as_base64()
        except Exception:
            pass

    t = _thr.Thread(target=_take_ss2, daemon=True)
    t.start()
    t.join(timeout=15)

    if not img_b64:
        print(f"[llm-action] Screenshot failed")
        return "none"

    page_url = ""
    try:
        page_url = driver.current_url
    except Exception:
        pass

    prompt = (
        f"URL: {page_url}\n"
        f"Context: {context}\n\n"
        "Look at the screenshot. I need to access this website. "
        "What is the SINGLE most important next action I should take? "
        "Respond with EXACTLY one of these:\n"
        "- click_signup_link (there is a 'Sign up' or 'Register' or 'Create account' link I should click)\n"
        "- click_signup_tab (there is a signup tab I should switch to)\n"
        "- fill_signup_form (the signup/register form is visible and ready to fill)\n"
        "- fill_login_form (the login/sign-in form is visible and ready to fill)\n"
        "- click_login_link (there is a 'Sign in' or 'Log in' link I should click)\n"
        "- enter_otp (page is asking for a verification code)\n"
        "- solve_captcha (page has a CAPTCHA)\n"
        "- click_continue_google (there is a 'Continue with Google' button)\n"
        "- none (page doesn't need any login/signup action)\n\n"
        "IMPORTANT: If the page has BOTH a login form AND a 'Sign up' link at the bottom, "
        "and I don't have an account yet, answer 'click_signup_link'.\n"
        "Your answer (one phrase only):"
    )

    payload = {
        "model": _OLLAMA_VISION_MODEL,
        "prompt": prompt,
        "images": [img_b64],
        "stream": False,
        "options": {"temperature": 0.0, "num_ctx": 2048, "num_predict": 64},
    }

    try:
        from urllib import request as urlrequest
        import json as _json

        req = urlrequest.Request(
            f"{_OLLAMA_HOST}/api/generate",
            data=_json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlrequest.urlopen(req, timeout=45) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        parsed = _json.loads(raw)
        response_text = str(parsed.get("response", "")).strip().lower()
        # Extract action
        valid_actions = {
            "click_signup_link",
            "click_signup_tab",
            "fill_signup_form",
            "fill_login_form",
            "click_login_link",
            "enter_otp",
            "solve_captcha",
            "click_continue_google",
            "none",
        }
        # Try to match response to a valid action
        for action in valid_actions:
            if action in response_text:
                print(
                    f"[llm-action] Gemma4 says next action: {action} (raw: {response_text[:80]})"
                )
                return action
        print(
            f"[llm-action] Gemma4 response didn't match actions: {response_text[:80]}"
        )
        return "none"
    except Exception as exc:
        print(f"[llm-action] Ollama call failed: {exc}")
        return "none"


def _has_password_field(driver: Any) -> bool:
    """Check if the page has a visible password input — indicates login/signup, NOT OTP."""
    if not _SELENIUM_OK or driver is None:
        return False
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, "input[type='password']"):
            if el.is_displayed():
                return True
    except Exception:
        pass
    return False


def _manual_gate_reason(driver: Any) -> str:
    # Wait for page to finish rendering before checking
    try:
        from selenium.webdriver.support.ui import WebDriverWait

        WebDriverWait(driver, 5).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )
    except Exception:
        time.sleep(2.0)

    # ── Use heuristic detection (fast, no LLM call here) ──
    # LLM calls happen in try_auto_login_or_signup where they matter most
    text = _page_text(driver)
    has_pw = _has_password_field(driver)

    # If no password field found, wait a bit more and retry (page may be loading)
    if not has_pw:
        time.sleep(1.0)
        has_pw = _has_password_field(driver)
        if not has_pw:
            text = _page_text(driver)

    page_url = ""
    try:
        page_url = driver.current_url.lower() if driver else ""
    except Exception:
        pass

    if any(signal in text for signal in _CAPTCHA_SIGNALS):
        return "captcha_required"

    url_says_signup = any(sig in page_url for sig in _SIGNUP_URL_SIGNALS)
    url_says_login = any(sig in page_url for sig in _LOGIN_URL_SIGNALS)

    if has_pw:
        if url_says_signup:
            return "account_required"
        if url_says_login:
            return "login_required"
        if any(signal in text for signal in _SIGNUP_SIGNALS):
            return "account_required"
        if any(signal in text for signal in _LOGIN_SIGNALS):
            return "login_required"
        return "login_required"

    if url_says_signup:
        return "account_required"
    if url_says_login:
        return "login_required"

    if any(signal in text for signal in _SIGNUP_SIGNALS):
        return "account_required"
    if any(signal in text for signal in _LOGIN_SIGNALS):
        return "login_required"

    if any(signal in text for signal in _OTP_SIGNALS):
        return "otp_required"

    return "manual_gate"


def _otp_page_detected(driver: Any) -> bool:
    return _manual_gate_reason(driver) == "otp_required"


# ── Password Generation ──────────────────────────────────────────────────────


def password_policy_rejected(message: str) -> bool:
    return bool(re.search(
        r"\bpassword\b[^.!\n]{0,120}(?:too (?:short|long|weak)|"
        r"must (?:contain|include|have|be|not)|does not meet|doesn't meet|"
        r"does not satisfy|cannot contain|can't contain|invalid character|"
        r"at least|minimum|maximum|not allowed)",
        str(message or ""), re.I,
    ))


def pick_password(criteria_hint: str = "", *, base: str | None = None) -> str:
    """Use the configured password first or generate a replacement locally."""
    if not criteria_hint:
        return (BASE_PASSWORD if base is None else base) or pick_password("generate")

    hint = criteria_hint.casefold()
    minimum = re.search(r"(?:at least|minimum(?: of)?|between)\s+(\d{1,3})\s*(?:characters?|and)", hint)
    maximum = re.search(r"(?:at most|maximum(?: of)?|no more than|up to|and)\s+(\d{1,3})\s*characters?", hint)
    if maximum is None and "too long" in hint and base:
        limit = max(0, len(base) - 1)
    else:
        limit = min(128, int(maximum[1])) if maximum else 128
    if minimum and int(minimum[1]) > limit:
        return ""
    length = min(limit, max(24, int(minimum[1]) if minimum else 0))
    pools = [string.ascii_lowercase, string.ascii_uppercase, string.digits]
    if not re.search(r"\b(?:no|without|must not (?:contain|include)|cannot (?:contain|include))\s+special\s+characters?\b|\balphanumeric only\b", hint):
        pools.append("!#$%")
        if re.search(r"\b(?:two|2)\s+special", hint):
            pools.append("!#$%")
    if length < len(pools):
        return ""
    alphabet = "".join(pools)
    characters = [secrets.choice(pool) for pool in pools]
    characters.extend(secrets.choice(alphabet) for _ in range(length - len(characters)))
    secrets.SystemRandom().shuffle(characters)
    return "".join(characters)


# ── Auto Login / Signup ───────────────────────────────────────────────────────


def try_auto_login_or_signup(
    driver: Any,
    job_url: str = "",
    job_title: str = "",
    job_company: str = "",
    email: str = "",
    password_override: str = "",
) -> str:
    """
    Attempt to auto-login or auto-signup on the current page.

    Returns:
        "success"  - logged in / signed up successfully
        "captcha"  - CAPTCHA detected, job queued to pending
        "otp"      - OTP required, attempted Gmail read
        "manual"   - needs manual intervention, job queued to pending
        "not_needed" - no login/signup gate detected
    """
    if not _SELENIUM_OK or driver is None:
        return "not_needed"

    reason = _manual_gate_reason(driver)
    if reason == "manual_gate":
        return "not_needed"

    current_url = job_url
    try:
        current_url = driver.current_url
    except Exception:
        pass

    # Use current_url (external portal where we got blocked) for pending saves
    pending_url = current_url
    current_domain = domain_for_url(current_url)
    store = get_credential_store()

    # ── CAPTCHA gate ──────────────────────────────────────────────────────
    if reason == "captcha_required":
        save_pending_job(
            pending_url,
            job_title,
            job_company,
            reason,
            notes="CAPTCHA detected — run --pending-jobs to solve manually",
        )
        return "captcha"

    # ── OTP gate ──────────────────────────────────────────────────────────
    if reason == "otp_required":
        print(f"[account] OTP page detected on {current_domain}")
        otp = read_gmail_otp(timeout=60.0)
        if otp:
            filled = fill_otp_on_page(driver, otp)
            if filled:
                time.sleep(3.0)
                # Check if we're past the OTP page
                if not _otp_page_detected(driver):
                    return "success"
        # OTP not available or failed — skip
        print(f"[account] OTP required but couldn't auto-fill — skipping")
        return "skip"

    # ── LOCAL PAGE READ: detect sign-in/sign-up and find credentials ────
    print(f"[account] ── Reading page locally to detect login/signup ──")
    # Step 1: Read page content locally (URL, title, headings, body text)
    site_keywords = _extract_site_identity(driver)
    page_text_blob = ""
    try:
        page_text_blob = (
            (driver.current_url or "")
            + " "
            + (driver.title or "")
            + " "
            + (driver.find_element(By.TAG_NAME, "body").text or "")
        ).lower()
    except Exception:
        pass

    print(f"[account] Site identity keywords: {site_keywords[:5]}")

    # Step 2: Detect page type locally from text + URL
    try:
        cur_url_low = driver.current_url.lower()
    except Exception:
        cur_url_low = ""

    _is_signup_page = any(
        sig in cur_url_low
        for sig in ("signup", "sign_up", "register", "create", "join")
    )
    _is_login_page = any(
        sig in cur_url_low
        for sig in ("login", "log_in", "signin", "sign_in", "session")
    )
    # Also check body text for sign-in / sign-up signals
    if not _is_signup_page and not _is_login_page:
        _is_signup_page = any(
            sig in page_text_blob
            for sig in (
                "create account",
                "create an account",
                "sign up",
                "register",
                "get started",
                "join now",
            )
        )
        _is_login_page = any(
            sig in page_text_blob
            for sig in ("sign in", "log in", "login", "already have an account")
        )

    # Check for "email already taken" errors on page
    early_error = _detect_form_errors(driver)
    _email_already_taken = False
    if early_error:
        early_low = early_error.lower()
        if (
            "already" in early_low
            and (
                "taken" in early_low
                or "registered" in early_low
                or "exists" in early_low
            )
        ) or ("account" in early_low and "exists" in early_low):
            _email_already_taken = True
            print(f"[account] Page shows 'email taken' error — will force LOGIN")

    page_type = (
        "login" if _is_login_page else ("signup" if _is_signup_page else "unknown")
    )
    print(f"[account] Local page detection: type={page_type}, url={cur_url_low[:80]}")

    # ── GOOGLE SIGN-IN FIRST (preferred) ─────────────────────────────────
    # Always try Google sign-in/sign-up FIRST before email/password forms.
    # If a Google button or logo exists, click it. Only fall back to email if
    # Google sign-in isn't available or fails.
    _google_tried = False
    _google_btn_texts = [
        "Continue with Google",
        "Sign in with Google",
        "Sign up with Google",
        "Log in with Google",
        "Google",
    ]
    # Also try finding Google buttons by CSS (icon/logo based)
    _google_css_selectors = [
        "button[data-provider='google']",
        "a[data-provider='google']",
        "[class*='google-login']",
        "[class*='google-signin']",
        "[class*='google-signup']",
        "[class*='google-auth']",
        "[id*='google-login']",
        "[id*='google-signin']",
        "button[aria-label*='Google']",
        "a[aria-label*='Google']",
        "[data-social='google']",
        "[data-method='google']",
    ]
    print("[account] Trying Google sign-in/sign-up FIRST (preferred)...")
    for btn_text in _google_btn_texts:
        if _click_button_by_text(driver, btn_text):
            _google_tried = True
            print(f"[account] Clicked Google button: {btn_text}")
            time.sleep(4.0)
            break
    if not _google_tried:
        # Try CSS selectors for Google buttons/icons
        for sel in _google_css_selectors:
            try:
                els = driver.find_elements(By.CSS_SELECTOR, sel)
                for el in els:
                    try:
                        if el.is_displayed():
                            el.click()
                            _google_tried = True
                            print(f"[account] Clicked Google button via CSS: {sel}")
                            time.sleep(4.0)
                            break
                    except Exception:
                        continue
            except Exception:
                continue
            if _google_tried:
                break
    if not _google_tried:
        # Last resort: search for any element containing Google logo/icon SVG
        try:
            google_el = driver.execute_script("""
                var btns = document.querySelectorAll('button, a, [role="button"], div[tabindex]');
                for (var i = 0; i < btns.length; i++) {
                    var b = btns[i];
                    var r = b.getBoundingClientRect();
                    if (r.width < 10 || r.height < 10) continue;
                    var txt = (b.innerText || b.textContent || '').toLowerCase();
                    var aria = (b.getAttribute('aria-label') || '').toLowerCase();
                    var cls = (b.className || '').toString().toLowerCase();
                    // Check for Google text or known Google icon patterns
                    if (txt.indexOf('google') !== -1 || aria.indexOf('google') !== -1 ||
                        cls.indexOf('google') !== -1) {
                        return b;
                    }
                    // Check for Google SVG logo (colorful G icon)
                    var imgs = b.querySelectorAll('img, svg');
                    for (var j = 0; j < imgs.length; j++) {
                        var src = (imgs[j].getAttribute('src') || '').toLowerCase();
                        var alt = (imgs[j].getAttribute('alt') || '').toLowerCase();
                        if (src.indexOf('google') !== -1 || alt.indexOf('google') !== -1) {
                            return b;
                        }
                    }
                }
                return null;
            """)
            if google_el:
                from selenium.webdriver.common.action_chains import ActionChains

                ActionChains(driver).move_to_element(google_el).pause(
                    0.3
                ).click().perform()
                _google_tried = True
                print("[account] Clicked Google button via JS DOM search")
                time.sleep(4.0)
        except Exception:
            pass

    if _google_tried:
        # Check if Google OAuth completed (page changed away from login/signup)
        time.sleep(3.0)
        # If Google opened in a popup/new tab, switch to it so the rest of
        # the flow (password entry + 2SV) targets the right window.
        attach_to_google_oauth_window(driver)
        new_reason = _manual_gate_reason(driver)
        if new_reason == "manual_gate":
            print("[account] Google sign-in appears successful!")
            store.save(
                current_domain,
                DEFAULT_EMAIL,
                "google_oauth",
                current_url,
                job_title,
                notes=f"Google OAuth login at {utc_now_iso()}",
            )
            return "success"
        # Google sign-in might have opened a popup or needs password — check if
        # we're now on Google's auth page
        try:
            _cur_url_after = driver.current_url.lower()
        except Exception:
            _cur_url_after = ""
        if "accounts.google.com" in _cur_url_after:
            print(
                "[account] Google OAuth page opened — proceeding with Google auth flow"
            )
            # Dedicated Google-account sign-in steps (2026-06-12, user-provided
            # creds in .env GOOGLE_SIGNIN_EMAIL/PASSWORD): account chooser →
            # email → password → 2SV. The generic site form-filler below does
            # not understand Google's one-field-per-page UI.
            _g_result = complete_google_account_signin(driver)
            if _g_result == "success":
                store.save(
                    current_domain,
                    DEFAULT_EMAIL,
                    "google_oauth",
                    current_url,
                    job_title,
                    notes=f"Google OAuth login at {utc_now_iso()}",
                )
                return "success"
            if _g_result == "failed":
                print(
                    "[account] Google account sign-in FAILED — falling "
                    "back to email/password methods below"
                )
            # any other result: fall through to the generic flow below.
        else:
            print(
                "[account] Google sign-in clicked but page didn't change — falling back to email"
            )

    # Step 3: Search credentials store using domain + page keywords
    use_email = email or DEFAULT_EMAIL
    use_password = password_override

    stored = store.get(current_domain)
    if not stored and site_keywords:
        stored = store.search_by_keywords(site_keywords)
        if stored:
            print(
                f"[account] Found credentials via page keyword match (email={stored.get('email', '')})"
            )

    has_real_stored = stored and stored.get("password")

    # Step 4: DECISION — credentials found -> SIGN IN, else -> SIGN UP
    if has_real_stored or _email_already_taken:
        # ── SIGN IN path: we have credentials for this site ──────────────
        if stored and stored.get("password"):
            use_email = stored.get("email", use_email)
            use_password = stored["password"]
        print(
            f"[account] *** Credentials FOUND for {current_domain} -> will SIGN IN (email={use_email}) ***"
        )
        reason = "login_required"

        # Navigate to login page if we're on signup/landing
        if _is_signup_page or _email_already_taken:
            _navigate_to_sign_in(driver)
    else:
        # ── SIGN UP path: no credentials found ───────────────────────────
        print(f"[account] *** No credentials for {current_domain} -> will SIGN UP ***")
        reason = "account_required"

        # If we're on a login page, navigate to signup
        if _is_login_page or page_type == "unknown":
            print(f"[account] Navigating to signup form...")
            clicked = False
            for btn_text in [
                "Sign Up",
                "Sign up",
                "Create Account",
                "Register",
                "Don't have an account",
                "Create an account",
                "Continue with Email",
                "Continue with email",
                "Get Started",
            ]:
                if _click_button_by_text(driver, btn_text):
                    clicked = True
                    print(f"[account] Clicked: {btn_text}")
                    break
            if not clicked:
                _navigate_to_signup_form(driver)
            time.sleep(2.0)
        elif _is_signup_page:
            # Already on signup page — just need to reveal the form
            for btn_text in [
                "Continue with Email",
                "Continue with email",
                "Sign Up",
                "Sign up with Email",
                "Create Account",
                "Get Started",
            ]:
                if _click_button_by_text(driver, btn_text):
                    print(f"[account] Clicked: {btn_text}")
                    break
            time.sleep(2.0)

    if not use_password:
        use_password = pick_password()

    # ── Find form fields ──────────────────────────────────────────────────
    email_selectors = [
        (By.CSS_SELECTOR, "input[type='email']"),
        (By.CSS_SELECTOR, "input[name='email']"),
        (By.CSS_SELECTOR, "input[id*='email']"),
        (By.CSS_SELECTOR, "input[autocomplete='email']"),
        (By.CSS_SELECTOR, "input[autocomplete='username']"),
        (By.CSS_SELECTOR, "input[name='username']"),
        (By.CSS_SELECTOR, "input[name='login']"),
        (By.CSS_SELECTOR, "input[type='text']"),
    ]
    password_selectors = [
        (By.CSS_SELECTOR, "input[type='password']"),
        (By.CSS_SELECTOR, "input[autocomplete='current-password']"),
        (By.CSS_SELECTOR, "input[autocomplete='new-password']"),
    ]
    submit_selectors = [
        (By.CSS_SELECTOR, "button[type='submit']"),
        (By.CSS_SELECTOR, "input[type='submit']"),
        (By.CSS_SELECTOR, "button.btn-primary"),
        (By.CSS_SELECTOR, "button[class*='submit']"),
        (By.CSS_SELECTOR, "button[class*='login']"),
        (By.CSS_SELECTOR, "button[class*='signin']"),
        (By.CSS_SELECTOR, "button[class*='signup']"),
        (By.CSS_SELECTOR, "button[class*='register']"),
    ]

    print(f"[account] Searching for form fields (reason={reason})...")
    email_field = _find_first_visible(driver, email_selectors)
    pass_field = _find_first_visible(driver, password_selectors)
    print(
        f"[account] Fields: email={'YES' if email_field else 'NO'}, pass={'YES' if pass_field else 'NO'}"
    )

    if email_field is None and pass_field is None:
        print(f"[account] No form fields found — trying to reveal form...")
        if reason == "login_required":
            # For login: prioritize Sign In buttons, then fallback to login form nav
            for btn_text in [
                "Sign In",
                "Sign in",
                "Log In",
                "Log in",
                "Login",
                "Continue with Email",
                "Continue with email",
                "Continue",
            ]:
                if _click_button_by_text(driver, btn_text):
                    print(f"[account] Clicked: {btn_text}")
                    break
            time.sleep(1.0)
            if _find_first_visible(driver, email_selectors) is None:
                _navigate_to_login_form(driver)
        else:
            # For signup: try common signup CTAs
            for btn_text in [
                "Continue with Email",
                "Continue with email",
                "Sign Up",
                "Sign up with Email",
                "Create Account",
                "Register",
                "Get Started",
                "Continue",
            ]:
                if _click_button_by_text(driver, btn_text):
                    print(f"[account] Clicked: {btn_text}")
                    break
        time.sleep(2.0)
        email_field = _find_first_visible(driver, email_selectors)
        pass_field = _find_first_visible(driver, password_selectors)

    # Try scrolling down — some forms are below the fold
    if email_field is None and pass_field is None:
        try:
            driver.execute_script("window.scrollBy(0, 400);")
            time.sleep(1.0)
            email_field = _find_first_visible(driver, email_selectors)
            pass_field = _find_first_visible(driver, password_selectors)
        except Exception:
            pass

    # ── Ask Gemma what to click when stuck ──
    if email_field is None and pass_field is None:
        print("[account] Still no form — asking Gemma what button to click...")
        llm_action = _llm_ask_next_action(
            driver,
            context="I cannot find email/password fields. What button or link should I click to reveal the form?",
        )
        print(f"[account] Gemma says: {llm_action}")
        if llm_action == "click_continue_google" or llm_action != "none":
            # Try Google OAuth first (preferred sign-in method)
            google_clicked = False
            for btn_text in [
                "Continue with Google",
                "Sign in with Google",
                "Log in with Google",
                "Google",
            ]:
                if _click_button_by_text(driver, btn_text):
                    google_clicked = True
                    print(f"[account] Clicked Google sign-in: {btn_text}")
                    time.sleep(4.0)
                    break
            if google_clicked:
                # Check if Google OAuth completed (page changed away from login)
                time.sleep(3.0)
                # Switch into the popup/new tab if Google opened one.
                attach_to_google_oauth_window(driver)
                new_reason = _manual_gate_reason(driver)
                if new_reason == "manual_gate":
                    # Google sign-in worked — no longer on a login page
                    print("[account] Google sign-in appears successful")
                    store.save(
                        current_domain,
                        use_email,
                        "google_oauth",
                        current_url,
                        job_title,
                        notes=f"Google OAuth login at {utc_now_iso()}",
                    )
                    return "success"
                # Google sign-in opened a popup or needs more steps — check for form fields
                email_field = _find_first_visible(driver, email_selectors)
                pass_field = _find_first_visible(driver, password_selectors)
            if not google_clicked or (email_field is None and pass_field is None):
                # Fallback: try email-based login buttons
                for btn_text in [
                    "Continue with Email",
                    "Continue with email",
                    "Login",
                    "Log In",
                    "Sign In",
                    "Sign Up",
                    "Create Account",
                    "Get Started",
                    "Register",
                    "Next",
                ]:
                    if _click_button_by_text(driver, btn_text):
                        time.sleep(2.0)
                        break
                email_field = _find_first_visible(driver, email_selectors)
                pass_field = _find_first_visible(driver, password_selectors)

    if email_field is None and pass_field is None:
        # If signup failed to find form, try login instead (account may already exist)
        if reason == "account_required":
            print(
                "[account] Signup form not found — falling back to login (account may exist)..."
            )
            _navigate_to_login_form(driver)
            time.sleep(2.0)
            email_field = _find_first_visible(driver, email_selectors)
            pass_field = _find_first_visible(driver, password_selectors)
            if email_field is not None or pass_field is not None:
                reason = "login_required"  # Switch to login mode
                # Use stored creds if available
                stored = store.get(current_domain)
                if stored and stored.get("password"):
                    use_email = stored.get("email", use_email)
                    use_password = stored["password"]

    if email_field is None and pass_field is None:
        print(
            f"[account] Could not find login/signup form on {current_domain} — skipping job"
        )
        return "skip"

    # ── Fill the form ─────────────────────────────────────────────────────
    try:
        if email_field is not None:
            _fill_input(email_field, use_email)
            print(f"[account] Filled email: {use_email}")
            time.sleep(0.5)

        if pass_field is not None:
            _fill_input(pass_field, use_password)
            print(f"[account] Filled password field")
            time.sleep(0.5)
        elif email_field is not None:
            # Some sites show password field after email is entered
            email_field.send_keys(Keys.TAB)
            time.sleep(1.5)
            pass_field = _find_first_visible(driver, password_selectors)
            if pass_field is not None:
                _fill_input(pass_field, use_password)
                print(f"[account] Filled password field (appeared after email)")
                time.sleep(0.5)

        # Look for name fields on signup pages
        if reason == "account_required":
            _fill_signup_extras(driver)

        # Look for confirm password field
        confirm_selectors = [
            (By.CSS_SELECTOR, "input[name*='confirm']"),
            (By.CSS_SELECTOR, "input[id*='confirm']"),
            (By.CSS_SELECTOR, "input[autocomplete='new-password']:nth-of-type(2)"),
            (By.CSS_SELECTOR, "input[placeholder*='confirm']"),
            (By.CSS_SELECTOR, "input[placeholder*='Confirm']"),
            (By.CSS_SELECTOR, "input[placeholder*='Re-enter']"),
        ]
        confirm_field = _find_first_visible(driver, confirm_selectors)
        if confirm_field is not None and confirm_field != pass_field:
            _fill_input(confirm_field, use_password)
            print("[account] Filled confirm password field")
            time.sleep(0.3)

        # Check any "I agree to terms" checkboxes
        _check_terms_checkboxes(driver)

        # Submit the form
        submit_btn = _find_first_visible(driver, submit_selectors)
        if submit_btn is None:
            # Broader search for any visible button that looks like submit
            submit_btn = _find_submit_button(driver, reason)
        if submit_btn is not None:
            submit_btn.click()
            print(f"[account] Clicked submit button")
        elif pass_field is not None:
            pass_field.send_keys(Keys.ENTER)
            print(f"[account] Pressed Enter to submit")
        elif email_field is not None:
            email_field.send_keys(Keys.ENTER)

        time.sleep(3.0)

        # ── Check for validation errors and retry once ──
        error_text = _detect_form_errors(driver)
        if error_text:
            print(f"[account] Form error detected: {error_text[:120]}")
            # Common fixes based on error message
            err_low = error_text.lower()
            retried = False

            if reason == "account_required" and password_policy_rejected(error_text):
                new_pw = pick_password(error_text, base=use_password)
                pass_field2 = _find_first_visible(driver, password_selectors)
                if pass_field2 and new_pw:
                    _fill_input(pass_field2, new_pw)
                    use_password = new_pw
                    # Re-fill confirm if exists
                    cf = _find_first_visible(driver, confirm_selectors)
                    if cf and cf != pass_field2:
                        _fill_input(cf, new_pw)
                    retried = True
                    print("[account] Retrying with a locally generated password")

            _email_taken = (
                (
                    "email" in err_low
                    and (
                        "taken" in err_low
                        or "exists" in err_low
                        or "already" in err_low
                        or "registered" in err_low
                    )
                )
                or (
                    "already" in err_low
                    and (
                        "taken" in err_low
                        or "registered" in err_low
                        or "exists" in err_low
                    )
                )
                or (
                    "account" in err_low
                    and ("exists" in err_low or "already" in err_low)
                )
            )
            if _email_taken:
                # Email already registered — switch to login
                print("[account] Email already registered — switching to login")
                reason = "login_required"
                # Try navigating to login
                _navigate_to_login_form(driver)
                time.sleep(2.0)
                login_email = _find_first_visible(driver, email_selectors)
                login_pass = _find_first_visible(driver, password_selectors)
                if login_email:
                    _fill_input(login_email, use_email)
                if login_pass:
                    _fill_input(login_pass, use_password)
                sbtn = _find_first_visible(
                    driver, submit_selectors
                ) or _find_submit_button(driver, "login_required")
                if sbtn:
                    sbtn.click()
                    print("[account] Submitted login (email was already registered)")
                time.sleep(3.0)
                retried = True

            if retried:
                # Re-submit after fix
                if "email" not in err_low or "taken" not in err_low:
                    sbtn = _find_first_visible(
                        driver, submit_selectors
                    ) or _find_submit_button(driver, reason)
                    if sbtn:
                        sbtn.click()
                    time.sleep(3.0)

        # Check what happened after submission
        if detect_captcha(driver):
            save_pending_job(
                pending_url,
                job_title,
                job_company,
                "captcha_required",
                notes="CAPTCHA appeared after form submission",
            )
            store.save(current_domain, use_email, use_password, current_url, job_title)
            return "captcha"

        # ── Google 2-Step Verification check ──
        # Only run when this flow actually attempted Google sign-in — plain
        # email-OTP verification on a regular site is handled by the
        # _otp_page_detected branch below and does NOT need this handler.
        if _google_tried or _on_google_oauth_window(driver):
            _g2sv_prev = attach_to_google_oauth_window(driver)
            if _google_2sv_page_detected(driver):
                print("[account] Google 2SV detected after form submit — handling...")
                g2sv_result = handle_google_2sv(driver, DEFAULT_EMAIL, timeout=150.0)
                print(f"[account] Google 2SV result: {g2sv_result}")
                if g2sv_result == "success":
                    store.save(
                        current_domain,
                        DEFAULT_EMAIL,
                        "google_oauth",
                        current_url,
                        job_title,
                        notes=f"Google OAuth (2SV completed) at {utc_now_iso()}",
                    )
                    try:
                        if _g2sv_prev and _g2sv_prev in driver.window_handles:
                            driver.switch_to.window(_g2sv_prev)
                    except Exception:
                        pass
                    return "success"
                if g2sv_result == "skip":
                    return "skip"
            elif _g2sv_prev:
                # Hopped into a Google window but no 2SV was needed — hop back.
                try:
                    if _g2sv_prev in driver.window_handles:
                        driver.switch_to.window(_g2sv_prev)
                except Exception:
                    pass

        if _otp_page_detected(driver):
            print("[account] OTP page appeared after signup -- trying Gmail...")
            store.save(current_domain, use_email, use_password, current_url, job_title)
            otp = read_gmail_otp(timeout=90.0)
            if otp:
                fill_otp_on_page(driver, otp)
                time.sleep(3.0)
                if not _otp_page_detected(driver):
                    print(f"[account] OTP verified successfully for {current_domain}")
                    return "success"
            print(
                f"[account] OTP required after signup but couldn't auto-fill — skipping"
            )
            return "skip"

        # ── Email confirmation check (e.g. "confirm your email before continuing") ──
        if _detect_email_confirmation_page(driver):
            print(f"[account] Email confirmation required for {current_domain}")
            store.save(
                current_domain,
                use_email,
                use_password,
                current_url,
                job_title,
                notes="Email confirmation pending",
            )
            confirm_result = handle_email_confirmation(driver, timeout=120.0)
            print(f"[account] Email confirmation result: {confirm_result}")
            if confirm_result == "success":
                # After confirmation, may need to log in again
                time.sleep(3.0)
                if _detect_email_confirmation_page(driver):
                    print(
                        "[account] Still on confirmation page -- may need to log in again"
                    )
                else:
                    return "success"

        if reason == "account_required" and password_policy_rejected(_detect_form_errors(driver)):
            print("[account] Employer rejected the signup password; leaving the account for review.")
            return "manual"

        # Save credentials
        store.save(
            current_domain,
            use_email,
            use_password,
            current_url,
            job_title,
            notes=f"Auto-{'signup' if reason == 'account_required' else 'login'} at {utc_now_iso()}",
        )

        # ── After signup: check if we landed on a login page and sign in ──
        if reason == "account_required":
            post_reason = _manual_gate_reason(driver)
            if post_reason == "login_required":
                print(
                    f"[account] Signup done — login page detected, signing in with same credentials..."
                )
                time.sleep(1.0)
                # Re-find form fields on the new login page
                login_email = _find_first_visible(driver, email_selectors)
                login_pass = _find_first_visible(driver, password_selectors)

                if login_email is None and login_pass is None:
                    # Click "Sign In" / "Log In" CTA first
                    for btn_text in ["Sign In", "Log In", "Login", "Continue"]:
                        if _click_button_by_text(driver, btn_text):
                            time.sleep(2.0)
                            login_email = _find_first_visible(driver, email_selectors)
                            login_pass = _find_first_visible(driver, password_selectors)
                            break

                if login_email is not None:
                    _fill_input(login_email, use_email)
                    time.sleep(0.3)
                if login_pass is not None:
                    _fill_input(login_pass, use_password)
                    time.sleep(0.3)

                # Submit login
                login_submit = _find_first_visible(driver, submit_selectors)
                if login_submit is not None:
                    login_submit.click()
                    print("[account] Submitted login after signup")
                elif login_pass is not None:
                    login_pass.send_keys(Keys.ENTER)
                    print("[account] Pressed Enter to login after signup")
                elif login_email is not None:
                    login_email.send_keys(Keys.ENTER)

                time.sleep(3.0)

                # Check for OTP after login
                if _otp_page_detected(driver):
                    print("[account] OTP page after login — trying Gmail...")
                    otp = read_gmail_otp(timeout=90.0)
                    if otp:
                        fill_otp_on_page(driver, otp)
                        time.sleep(3.0)
                    if _otp_page_detected(driver):
                        print(
                            f"[account] OTP required after signup+login but couldn't auto-fill — skipping"
                        )
                        return "skip"

                # Check for CAPTCHA after login
                if detect_captcha(driver):
                    save_pending_job(
                        pending_url,
                        job_title,
                        job_company,
                        "captcha_required",
                        notes="CAPTCHA after signup+login",
                    )
                    return "captcha"

                print(f"[account] Signup + login completed for {current_domain}")
            else:
                print(f"[account] Signup appears successful for {current_domain}")
        else:
            # ── After login: verify we're past the login page ──
            # Use heuristic only (no LLM) to check quickly
            post_url = ""
            try:
                post_url = driver.current_url.lower()
            except Exception:
                pass
            still_on_login = any(sig in post_url for sig in _LOGIN_URL_SIGNALS)
            if not still_on_login and _has_password_field(driver):
                still_on_login = True

            if still_on_login:
                print(f"[account] Still on login page -- login may have failed")
                # Check for error messages
                error_text = _detect_form_errors(driver)
                if error_text:
                    print(f"[account] Form error: {error_text[:120]}")

                # ── Check if it's an email confirmation issue ──
                if _detect_email_confirmation_page(driver):
                    print(f"[account] Email confirmation needed -- reading Gmail...")
                    store.save(
                        current_domain,
                        use_email,
                        use_password,
                        current_url,
                        job_title,
                        notes="Email confirmation pending after login",
                    )
                    confirm_result = handle_email_confirmation(driver, timeout=120.0)
                    print(f"[account] Email confirmation result: {confirm_result}")
                    if confirm_result == "success":
                        # Try logging in again after confirmation
                        time.sleep(3.0)
                        login_email2 = _find_first_visible(driver, email_selectors)
                        login_pass2 = _find_first_visible(driver, password_selectors)
                        if login_email2:
                            _fill_input(login_email2, use_email)
                        if login_pass2:
                            _fill_input(login_pass2, use_password)
                        sbtn2 = _find_first_visible(
                            driver, submit_selectors
                        ) or _find_submit_button(driver, "login_required")
                        if sbtn2:
                            sbtn2.click()
                            time.sleep(3.0)
                        # Check if we're past login now
                        try:
                            new_url = driver.current_url.lower()
                        except Exception:
                            new_url = ""
                        if not any(sig in new_url for sig in _LOGIN_URL_SIGNALS):
                            print(
                                f"[account] Login successful after email confirmation!"
                            )
                            return "success"

                # ── Fallback: login failed -- try signup ──────────────────
                print(f"[account] Login failed -- trying signup as fallback...")
                signup_clicked = False
                # Try to navigate to signup page
                for btn_text in [
                    "Sign Up",
                    "Sign up",
                    "Create Account",
                    "Register",
                    "Don't have an account",
                    "Create an account",
                ]:
                    if _click_button_by_text(driver, btn_text):
                        signup_clicked = True
                        print(f"[account] Clicked signup fallback: {btn_text}")
                        break
                if not signup_clicked:
                    signup_clicked = _navigate_to_signup_form(driver)

                if signup_clicked:
                    time.sleep(2.0)
                    su_email = _find_first_visible(driver, email_selectors)
                    su_pass = _find_first_visible(driver, password_selectors)

                    if su_email is not None or su_pass is not None:
                        if su_email is not None:
                            _fill_input(su_email, use_email)
                            time.sleep(0.5)
                        if su_pass is not None:
                            _fill_input(su_pass, use_password)
                            time.sleep(0.5)
                        # Fill confirm password if present
                        confirm_selectors_fb = [
                            (By.CSS_SELECTOR, "input[name*='confirm']"),
                            (By.CSS_SELECTOR, "input[id*='confirm']"),
                            (By.CSS_SELECTOR, "input[placeholder*='confirm']"),
                            (By.CSS_SELECTOR, "input[placeholder*='Confirm']"),
                            (By.CSS_SELECTOR, "input[placeholder*='Re-enter']"),
                        ]
                        cf = _find_first_visible(driver, confirm_selectors_fb)
                        if cf and cf != su_pass:
                            _fill_input(cf, use_password)
                        # Fill name fields and terms
                        _fill_signup_extras(driver)
                        _check_terms_checkboxes(driver)
                        # Submit
                        su_btn = _find_first_visible(
                            driver, submit_selectors
                        ) or _find_submit_button(driver, "account_required")
                        if su_btn:
                            su_btn.click()
                        elif su_pass:
                            su_pass.send_keys(Keys.ENTER)
                        elif su_email:
                            su_email.send_keys(Keys.ENTER)
                        time.sleep(3.0)

                        # Check result
                        if detect_captcha(driver):
                            store.save(
                                current_domain,
                                use_email,
                                use_password,
                                current_url,
                                job_title,
                                notes="Signup fallback — CAPTCHA appeared",
                            )
                            save_pending_job(
                                pending_url,
                                job_title,
                                job_company,
                                "captcha_required",
                                notes="CAPTCHA after signup fallback",
                            )
                            return "captcha"
                        if _otp_page_detected(driver):
                            store.save(
                                current_domain,
                                use_email,
                                use_password,
                                current_url,
                                job_title,
                                notes="Signup fallback — OTP required",
                            )
                            otp = read_gmail_otp(timeout=90.0)
                            if otp:
                                fill_otp_on_page(driver, otp)
                                time.sleep(3.0)
                                if not _otp_page_detected(driver):
                                    print(
                                        f"[account] Signup fallback + OTP succeeded for {current_domain}"
                                    )
                                    return "success"
                            print(
                                f"[account] OTP required after signup fallback — skipping"
                            )
                            return "skip"

                        # Check if signup succeeded (no longer on login/signup page)
                        su_error = _detect_form_errors(driver)
                        su_url = ""
                        try:
                            su_url = driver.current_url.lower()
                        except Exception:
                            pass
                        su_still_stuck = any(
                            sig in su_url for sig in _LOGIN_URL_SIGNALS
                        ) or _has_password_field(driver)

                        if not su_still_stuck:
                            store.save(
                                current_domain,
                                use_email,
                                use_password,
                                current_url,
                                job_title,
                                notes=f"Signup fallback succeeded at {utc_now_iso()}",
                            )
                            print(
                                f"[account] Signup fallback succeeded for {current_domain}"
                            )
                            return "success"
                        elif su_error:
                            print(
                                f"[account] Signup fallback also failed: {su_error[:120]}"
                            )

                # ── Both login and signup failed -> try alternate email ───
                print(
                    f"[account] Both login and signup failed — trying alternate email ({ALT_EMAIL})..."
                )
                alt_email = ALT_EMAIL if use_email != ALT_EMAIL else DEFAULT_EMAIL
                # Navigate back to login
                _navigate_to_login_form(driver)
                time.sleep(2.0)
                alt_email_field = _find_first_visible(driver, email_selectors)
                alt_pass_field = _find_first_visible(driver, password_selectors)
                if alt_email_field is not None:
                    _fill_input(alt_email_field, alt_email)
                    time.sleep(0.5)
                    if alt_pass_field is not None:
                        _fill_input(alt_pass_field, use_password)
                        time.sleep(0.5)
                    alt_btn = _find_first_visible(
                        driver, submit_selectors
                    ) or _find_submit_button(driver, "login_required")
                    if alt_btn:
                        alt_btn.click()
                    elif alt_pass_field:
                        alt_pass_field.send_keys(Keys.ENTER)
                    time.sleep(3.0)

                    alt_url = ""
                    try:
                        alt_url = driver.current_url.lower()
                    except Exception:
                        pass
                    alt_stuck = any(
                        sig in alt_url for sig in _LOGIN_URL_SIGNALS
                    ) or _has_password_field(driver)
                    if not alt_stuck:
                        store.save(
                            current_domain,
                            alt_email,
                            use_password,
                            current_url,
                            job_title,
                            notes=f"Alt-email login succeeded at {utc_now_iso()}",
                        )
                        print(
                            f"[account] Alt-email login succeeded for {current_domain}"
                        )
                        return "success"

                # ── Try Google / SSO sign-in as fallback ─────────────────
                print(f"[account] Trying Google / SSO sign-in as last resort...")
                # Navigate back to main login/signup page
                try:
                    driver.back()
                    time.sleep(2.0)
                except Exception:
                    pass

                sso_methods = [
                    # Google (preferred)
                    "Continue with Google",
                    "Sign in with Google",
                    "Log in with Google",
                    "Google",
                    # LinkedIn
                    "Continue with LinkedIn",
                    "Sign in with LinkedIn",
                    "LinkedIn",
                    # Apple
                    "Continue with Apple",
                    "Sign in with Apple",
                    # Microsoft
                    "Continue with Microsoft",
                    "Sign in with Microsoft",
                    "Microsoft",
                    # SSO / generic
                    "Single Sign-On",
                    "SSO",
                    "Sign in with SSO",
                ]
                sso_success = False
                for sso_text in sso_methods:
                    if _click_button_by_text(driver, sso_text):
                        print(f"[account] Clicked SSO method: {sso_text}")
                        time.sleep(5.0)
                        # Check if SSO completed (no longer on login page)
                        post_sso_reason = _manual_gate_reason(driver)
                        if post_sso_reason == "manual_gate":
                            store.save(
                                current_domain,
                                use_email,
                                f"sso:{sso_text.lower()}",
                                current_url,
                                job_title,
                                notes=f"SSO ({sso_text}) login at {utc_now_iso()}",
                            )
                            print(
                                f"[account] SSO sign-in ({sso_text}) succeeded for {current_domain}"
                            )
                            sso_success = True
                            break
                        # SSO might have opened a popup/new page — check for Google account picker
                        sso_email = _find_first_visible(driver, email_selectors)
                        if sso_email is not None:
                            _fill_input(sso_email, use_email)
                            time.sleep(1.0)
                            sso_pass = _find_first_visible(driver, password_selectors)
                            if sso_pass is not None:
                                _fill_input(sso_pass, use_password)
                                time.sleep(0.5)
                            sso_btn = _find_first_visible(driver, submit_selectors)
                            if sso_btn:
                                sso_btn.click()
                            elif sso_pass:
                                sso_pass.send_keys(Keys.ENTER)
                            elif sso_email:
                                sso_email.send_keys(Keys.ENTER)
                            time.sleep(4.0)
                            post_sso = _manual_gate_reason(driver)
                            if post_sso == "manual_gate":
                                store.save(
                                    current_domain,
                                    use_email,
                                    use_password,
                                    current_url,
                                    job_title,
                                    notes=f"SSO ({sso_text}) login at {utc_now_iso()}",
                                )
                                print(
                                    f"[account] SSO ({sso_text}) + credentials succeeded for {current_domain}"
                                )
                                sso_success = True
                                break
                        # This SSO method didn't work, try going back for the next one
                        try:
                            driver.back()
                            time.sleep(1.5)
                        except Exception:
                            pass

                if sso_success:
                    return "success"

                # ── All methods exhausted -> skip ────────────────────────
                print(
                    f"[account] All auth methods failed for {current_domain} — skipping"
                )
                return "skip"
            else:
                print(f"[account] Login successful for {current_domain}")

        return "success"

    except Exception as exc:
        print(f"[account] Error during auto-login/signup for {current_domain}: {exc}")
        return "skip"


def _find_submit_button(driver: Any, reason: str = "") -> Any:
    """Find the most likely submit button by text content, for signup or login."""
    if not _SELENIUM_OK:
        return None

    if reason == "account_required":
        btn_texts = [
            "sign up",
            "create account",
            "register",
            "get started",
            "create",
            "join",
            "submit",
            "continue",
            "next",
        ]
    else:
        btn_texts = ["sign in", "log in", "login", "continue", "submit", "next"]

    for text in btn_texts:
        try:
            xpath = (
                f"//button[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', "
                f"'abcdefghijklmnopqrstuvwxyz'), '{text}')] | "
                f"//input[@type='submit' and contains(translate(@value, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', "
                f"'abcdefghijklmnopqrstuvwxyz'), '{text}')]"
            )
            for el in driver.find_elements(By.XPATH, xpath):
                if el.is_displayed():
                    return el
        except Exception:
            continue

    # Last resort: any visible <button> on the page
    try:
        for btn in driver.find_elements(By.TAG_NAME, "button"):
            if btn.is_displayed() and btn.text.strip():
                btn_text = btn.text.strip().lower()
                if any(
                    kw in btn_text
                    for kw in (
                        "sign",
                        "create",
                        "register",
                        "log",
                        "submit",
                        "continue",
                    )
                ):
                    return btn
    except Exception:
        pass

    return None


def _detect_form_errors(driver: Any) -> str:
    """Check the page for visible validation error messages. Returns error text or empty string."""
    if not _SELENIUM_OK:
        return ""

    error_selectors = [
        ".error",
        ".error-message",
        ".form-error",
        ".field-error",
        ".alert-danger",
        ".alert-error",
        ".invalid-feedback",
        "[class*='error']",
        "[class*='Error']",
        "[role='alert']",
        ".flash-error",
        ".notice-error",
        ".validation-error",
        ".form-errors",
        ".help-block.text-danger",
    ]
    errors = []
    for sel in error_selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed() and el.text.strip():
                    errors.append(el.text.strip())
        except Exception:
            continue

    return " | ".join(errors)[:500] if errors else ""


def _navigate_to_signup_form(driver: Any) -> bool:
    """
    Click through to the signup form. Tries multiple strategies:
    1. Click signup tab/link on a tabbed login/signup page
    2. Click a "Create Account" / "Sign Up" CTA button
    3. Click a signup link in the page
    """
    if not _SELENIUM_OK:
        return False

    # Strategy 1: Click signup tabs (pages with login/signup tab switcher)
    signup_tab_selectors = [
        "a[href*='sign_up']",
        "a[href*='signup']",
        "a[href*='register']",
        "a[href*='create-account']",
        "a[href*='create_account']",
        "[data-tab*='signup']",
        "[data-tab*='register']",
        "[data-tab*='create']",
        "[role='tab'][aria-controls*='sign']",
        "[role='tab'][aria-controls*='register']",
        "li[class*='signup'] a",
        "li[class*='register'] a",
        "button[class*='signup-tab']",
        "button[class*='register-tab']",
    ]
    for sel in signup_tab_selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed():
                    el.click()
                    print(f"[account] Clicked signup tab: {sel}")
                    time.sleep(1.5)
                    return True
        except Exception:
            continue

    # Strategy 2: Click CTA buttons with signup text
    for btn_text in [
        "Continue with Email",
        "Continue with email",
        "Sign Up",
        "Create Account",
        "Register",
        "Get Started",
        "Join Now",
        "Sign Up Free",
        "Create Your Account",
        "Don't have an account? Sign up",
        "Create a free account",
        "Start for free",
        "Join for free",
        "New Account",
        "Sign up with Email",
    ]:
        if _click_button_by_text(driver, btn_text):
            time.sleep(1.5)
            return True

    # Strategy 3: Find any link that looks like signup
    try:
        links = driver.find_elements(By.TAG_NAME, "a")
        for link in links:
            if not link.is_displayed():
                continue
            href = (link.get_attribute("href") or "").lower()
            link_text = link.text.strip().lower()
            if any(kw in href for kw in ("signup", "sign_up", "register", "create")):
                link.click()
                print(f"[account] Clicked signup link: {link_text[:30]}")
                time.sleep(1.5)
                return True
            if any(
                kw in link_text
                for kw in ("sign up", "create account", "register", "don't have")
            ):
                link.click()
                print(f"[account] Clicked signup link by text: {link_text[:30]}")
                time.sleep(1.5)
                return True
    except Exception:
        pass

    # Strategy 4: Try navigating directly to common signup URLs
    try:
        current_url = driver.current_url
        parsed = urlparse(current_url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        for signup_path in (
            "/signup",
            "/sign_up",
            "/register",
            "/create-account",
            "/join",
        ):
            try:
                test_url = base + signup_path
                driver.get(test_url)
                time.sleep(2.0)
                # Check if we landed on a real signup page (not 404/redirect to home)
                new_url = driver.current_url.lower()
                page_text = _page_text(driver)
                if any(sig in new_url for sig in _SIGNUP_URL_SIGNALS):
                    print(f"[account] Navigated directly to signup URL: {test_url}")
                    return True
                if _has_password_field(driver) and any(
                    sig in page_text for sig in _SIGNUP_SIGNALS
                ):
                    print(f"[account] Found signup form at: {test_url}")
                    return True
            except Exception:
                continue
        # None of the direct URLs worked — go back to original page
        driver.get(current_url)
        time.sleep(1.5)
    except Exception:
        pass

    return False


def _navigate_to_sign_in(driver: Any) -> bool:
    """
    When we have stored credentials and need to LOGIN, navigate from whatever
    page we're on (could be signup, landing, etc.) to the sign-in form.
    Tries multiple strategies: clicking Sign In links/buttons, login hrefs,
    and falls back to _navigate_to_login_form.
    """
    if not _SELENIUM_OK or driver is None:
        return False

    # Check if we're on a signup/landing page that needs navigation
    try:
        cur_url_low = driver.current_url.lower()
    except Exception:
        cur_url_low = ""
    on_signup_page = any(
        sig in cur_url_low
        for sig in ("signup", "sign_up", "register", "create", "join")
    )

    if not on_signup_page:
        # Already on a login-ish page, no extra navigation needed
        return True

    print(f"[account] On signup/landing page — navigating to Sign In...")

    # Strategy 1: Click visible "Sign in" / "Log in" buttons and links by text
    for btn_text in [
        "Sign in",
        "Sign In",
        "Log in",
        "Log In",
        "Login",
        "Already have an account",
        "Do you already have an account",
        "Already have an account? Sign in",
        "Already have an account? Log in",
    ]:
        if _click_button_by_text(driver, btn_text):
            print(f"[account] Navigated to login via: {btn_text}")
            time.sleep(2.0)
            return True

    # Strategy 2: Click <a> tags with login/sign_in hrefs
    for sel in [
        "a[href*='sign_in']",
        "a[href*='signin']",
        "a[href*='login']",
        "a[href*='log_in']",
        "a[href*='users/sign_in']",
        "a[href*='session']",
    ]:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed():
                    el.click()
                    print(f"[account] Navigated to login via link: {sel}")
                    time.sleep(2.0)
                    return True
        except Exception:
            continue

    # Strategy 3: Fallback to _navigate_to_login_form
    result = _navigate_to_login_form(driver)
    if result:
        time.sleep(1.0)
    return result


def _navigate_to_login_form(driver: Any) -> bool:
    """Click through to the login form."""
    if not _SELENIUM_OK:
        return False

    # Try login tabs first
    login_tab_selectors = [
        "a[href*='sign_in']",
        "a[href*='signin']",
        "a[href*='login']",
        "[data-tab*='login']",
        "[data-tab*='signin']",
        "[role='tab'][aria-controls*='login']",
    ]
    for sel in login_tab_selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed():
                    el.click()
                    print(f"[account] Clicked login tab: {sel}")
                    time.sleep(1.5)
                    return True
        except Exception:
            continue

    for btn_text in [
        "Sign In",
        "Log In",
        "Login",
        "Continue",
        "Already have an account",
    ]:
        if _click_button_by_text(driver, btn_text):
            time.sleep(1.5)
            return True

    return False


def _click_button_by_text(driver: Any, text: str) -> bool:
    """Click a button/link/element containing the given text. Handles modern UI."""
    if not _SELENIUM_OK:
        return False
    text_lower = text.lower()

    # Strategy 1: XPath on standard elements (button, a, input)
    try:
        xpath = (
            f"//button[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{text_lower}')] | "
            f"//a[contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{text_lower}')] | "
            f"//input[@type='submit' and contains(translate(@value, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{text_lower}')]"
        )
        elements = driver.find_elements(By.XPATH, xpath)
        for el in elements:
            if el.is_displayed():
                el.click()
                print(f"[account] Clicked: {text}")
                return True
    except Exception:
        pass

    # Strategy 2: Any clickable element (div, span, label) with role=button or tabindex
    try:
        xpath2 = (
            f"//*[(@role='button' or @tabindex or @class) and "
            f"contains(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{text_lower}')]"
        )
        elements = driver.find_elements(By.XPATH, xpath2)
        for el in elements:
            if el.is_displayed() and len(el.text.strip()) < 80:
                el.click()
                print(f"[account] Clicked (role/tabindex): {text}")
                return True
    except Exception:
        pass

    # Strategy 3: CSS link/tab selectors commonly used for "Sign Up" tabs
    try:
        for sel in [
            f"a[href*='sign_up']",
            f"a[href*='signup']",
            f"a[href*='register']",
            f"a[href*='create']",
            f"a[href*='join']",
            f"[data-tab*='sign'], [data-tab*='register']",
            f"[class*='tab'][class*='sign'], [class*='tab'][class*='register']",
        ]:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed():
                    el.click()
                    print(f"[account] Clicked (CSS): {sel}")
                    return True
    except Exception:
        pass

    return False


def _fill_signup_extras(driver: Any) -> None:
    """Fill common signup fields: name, phone, DOB, and any other visible fields."""
    if not _SELENIUM_OK:
        return

    # ── Name fields by name/id/placeholder attribute ──
    name_map = {
        "first_name": "Shivam",
        "firstname": "Shivam",
        "first": "Shivam",
        "fname": "Shivam",
        "given_name": "Shivam",
        "givenname": "Shivam",
        "last_name": "Sharma",
        "lastname": "Sharma",
        "last": "Sharma",
        "lname": "Sharma",
        "surname": "Sharma",
        "family_name": "Sharma",
        "familyname": "Sharma",
        "name": "Your Name",
        "full_name": "Your Name",
        "fullname": "Your Name",
        "display_name": "Your Name",
        "displayname": "Your Name",
        "phone": "",
        "phone_number": "",
        "phonenumber": "",
        "mobile": "",
        "tel": "",
    }
    for key, value in name_map.items():
        for selector in [
            f"input[name='{key}']",
            f"input[name='{key.replace('_', '')}']",
            f"input[id='{key}']",
            f"input[id='{key.replace('_', '')}']",
            f"input[id*='{key}']",
            f"input[id*='{key.replace('_', '')}']",
            f"input[autocomplete='{key.replace('_', '-')}']",
        ]:
            try:
                elements = driver.find_elements(By.CSS_SELECTOR, selector)
                for el in elements:
                    if (
                        el.is_displayed()
                        and not (el.get_attribute("value") or "").strip()
                    ):
                        _fill_input(el, value)
                        print(f"[account] Filled signup field [{key}]: {value[:20]}")
                        break
            except Exception:
                continue

    # ── Label-based detection: find fields by their visible <label> text ──
    label_value_map = {
        "first name": "Shivam",
        "given name": "Shivam",
        "last name": "Sharma",
        "family name": "Sharma",
        "surname": "Sharma",
        "full name": "Your Name",
        "your name": "Your Name",
        "display name": "Your Name",
        "name": "Your Name",
        "phone": "",
        "mobile": "",
        "phone number": "",
    }
    try:
        labels = driver.find_elements(By.TAG_NAME, "label")
        for label in labels:
            if not label.is_displayed():
                continue
            label_text = label.text.strip().lower()
            for key, value in label_value_map.items():
                if key in label_text:
                    for_id = label.get_attribute("for")
                    target = None
                    if for_id:
                        try:
                            target = driver.find_element(By.ID, for_id)
                        except Exception:
                            pass
                    if target is None:
                        # Try finding input inside the label's parent
                        try:
                            parent = label.find_element(By.XPATH, "./..")
                            target = parent.find_element(
                                By.CSS_SELECTOR, "input, textarea"
                            )
                        except Exception:
                            pass
                    if (
                        target
                        and target.is_displayed()
                        and not (target.get_attribute("value") or "").strip()
                    ):
                        _fill_input(target, value)
                        print(
                            f"[account] Filled by label [{label_text[:25]}]: {value[:20]}"
                        )
                    break
    except Exception:
        pass

    # ── Placeholder-based detection for remaining empty fields ──
    placeholder_map = {
        "first name": "Shivam",
        "last name": "Sharma",
        "full name": "Your Name",
        "your name": "Your Name",
        "phone": "",
        "mobile": "",
        "display name": "Your Name",
    }
    try:
        for inp in driver.find_elements(
            By.CSS_SELECTOR,
            "input:not([type='hidden']):not([type='password']):not([type='email']):not([type='checkbox']):not([type='radio']):not([type='submit'])",
        ):
            if not inp.is_displayed() or (inp.get_attribute("value") or "").strip():
                continue
            ph = (inp.get_attribute("placeholder") or "").lower()
            aria = (inp.get_attribute("aria-label") or "").lower()
            combined = f"{ph} {aria}"
            for key, value in placeholder_map.items():
                if key in combined:
                    _fill_input(inp, value)
                    print(
                        f"[account] Filled by placeholder [{ph or aria}]: {value[:20]}"
                    )
                    break
    except Exception:
        pass

    # ── Select dropdowns (country, timezone, etc.) ──
    try:
        for sel_el in driver.find_elements(By.TAG_NAME, "select"):
            if not sel_el.is_displayed():
                continue
            sel_name = (
                sel_el.get_attribute("name") or sel_el.get_attribute("id") or ""
            ).lower()
            sel_label = ""
            try:
                lbl = driver.find_element(
                    By.CSS_SELECTOR, f"label[for='{sel_el.get_attribute('id')}']"
                )
                sel_label = lbl.text.strip().lower()
            except Exception:
                pass
            combined = f"{sel_name} {sel_label}"

            select = None
            try:
                from selenium.webdriver.support.ui import Select as SeleniumSelect

                select = SeleniumSelect(sel_el)
            except Exception:
                continue

            if any(kw in combined for kw in ("country", "nation", "location")):
                _select_option_fuzzy(select, ["united states", "us", "usa"])
            elif any(kw in combined for kw in ("timezone", "time zone")):
                _select_option_fuzzy(
                    select,
                    ["arizona", "mountain", "us/arizona", "america/phoenix", "mst"],
                )
    except Exception:
        pass


def _select_option_fuzzy(select: Any, preferences: list[str]) -> bool:
    """Select a dropdown option matching any of the preference strings (case-insensitive)."""
    try:
        for opt in select.options:
            opt_text = opt.text.strip().lower()
            opt_val = (opt.get_attribute("value") or "").lower()
            for pref in preferences:
                if pref in opt_text or pref in opt_val:
                    select.select_by_visible_text(opt.text.strip())
                    print(f"[account] Selected dropdown: {opt.text.strip()[:40]}")
                    return True
    except Exception:
        pass
    return False


def _check_terms_checkboxes(driver: Any) -> None:
    """Check any terms/agreement checkboxes on the page."""
    if not _SELENIUM_OK:
        return

    # Standard checkbox selectors
    for selector in [
        "input[type='checkbox'][name*='terms']",
        "input[type='checkbox'][name*='agree']",
        "input[type='checkbox'][name*='consent']",
        "input[type='checkbox'][name*='accept']",
        "input[type='checkbox'][id*='terms']",
        "input[type='checkbox'][id*='agree']",
        "input[type='checkbox'][id*='tos']",
        "input[type='checkbox'][id*='privacy']",
        "input[type='checkbox'][id*='policy']",
        "input[type='checkbox'][name*='policy']",
        "input[type='checkbox'][name*='newsletter']",
        "input[type='checkbox'][name*='subscribe']",
    ]:
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
            for el in elements:
                if el.is_displayed() and not el.is_selected():
                    try:
                        el.click()
                    except Exception:
                        # Element might be covered — try clicking its label instead
                        el_id = el.get_attribute("id")
                        if el_id:
                            try:
                                lbl = driver.find_element(
                                    By.CSS_SELECTOR, f"label[for='{el_id}']"
                                )
                                lbl.click()
                            except Exception:
                                driver.execute_script("arguments[0].click();", el)
                        else:
                            driver.execute_script("arguments[0].click();", el)
                    print("[account] Checked checkbox")
                    time.sleep(0.2)
        except Exception:
            continue

    # Also try clicking any unchecked checkbox that's near terms/policy text
    try:
        all_checkboxes = driver.find_elements(By.CSS_SELECTOR, "input[type='checkbox']")
        for cb in all_checkboxes:
            if not cb.is_displayed() or cb.is_selected():
                continue
            # Check if nearby text mentions terms/policy
            try:
                parent = cb.find_element(By.XPATH, "./..")
                parent_text = parent.text.strip().lower()
                if any(
                    kw in parent_text
                    for kw in (
                        "agree",
                        "terms",
                        "privacy",
                        "policy",
                        "accept",
                        "consent",
                        "i have read",
                    )
                ):
                    try:
                        cb.click()
                    except Exception:
                        driver.execute_script("arguments[0].click();", cb)
                    print(f"[account] Checked terms checkbox (by context)")
                    time.sleep(0.2)
            except Exception:
                continue
    except Exception:
        pass


# ── External Login Gate Handler ───────────────────────────────────────────────


def handle_external_login_gate(
    driver: Any,
    job_url: str = "",
    job_title: str = "",
    job_company: str = "",
) -> str:
    """
    Handle external login/signup gates.
    Delegates to try_auto_login_or_signup for actual form filling.
    """
    return try_auto_login_or_signup(
        driver,
        job_url=job_url,
        job_title=job_title,
        job_company=job_company,
    )


# ── Gmail OTP Reader ─────────────────────────────────────────────────────────


def gmail_imap_available(verbose: bool = False) -> bool:
    """True when Gmail IMAP can be attempted right now (user 2026-09-10).

    False when no app password is configured OR a previous AUTH failure
    proved the credentials bad this run. OTP walls check this FIRST and
    fail fast (skip the job) instead of burning 90s+ per turn. When False
    because of bad credentials, prints the one-line fix exactly once.
    """
    try:
        if globals().get("_GMAIL_IMAP_DEAD"):
            return False
    except Exception:
        pass
    if not os.environ.get("GMAIL_APP_PASSWORD", "").strip():
        if verbose:
            print(
                "[gmail] No GMAIL_APP_PASSWORD — OTP walls will be skipped. "
                "Set a 16-char App Password to enable email-code solving."
            )
        return False
    return True


def read_gmail_otp(
    timeout: float = 90.0, email_addr: str = "", company_hint: str = ""
) -> str | None:
    """
    Connect to Gmail via IMAP and read the most recent OTP/verification code.

    If *company_hint* is provided, only emails whose sender name, sender address,
    or subject contains the company name (case-insensitive) will be considered.
    This prevents picking up an OTP from an unrelated company.

    Requires GMAIL_APP_PASSWORD environment variable set to a Google App Password.
    Regular Gmail password will NOT work (Google blocks it).

    Returns the OTP code as a string, or None if not found.
    """
    # User 2026-09-10: fail FAST and ONCE on bad credentials. A wrong
    # app password used to burn 90s per OTP wall (poll loop after a dead
    # login) across every turn. Cache the AUTH failure process-wide.
    global _GMAIL_IMAP_DEAD
    try:
        if _GMAIL_IMAP_DEAD:
            return None
    except NameError:
        pass
    if not gmail_imap_available(verbose=True):
        return None
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        print(
            "\n" + "=" * 70 + "\n"
            "[GMAIL OTP] GMAIL_APP_PASSWORD environment variable not set.\n"
            "\n"
            "To enable automatic OTP reading:\n"
            "  1. Go to https://myaccount.google.com/apppasswords\n"
            "  2. Create a new App Password (select 'Mail' and 'Windows Computer')\n"
            "  3. Copy the 16-character password\n"
            "  4. Set it:  set GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx\n"
            "     (or add to your .env file)\n"
            "\n"
            "For now, enter the OTP code manually in the browser.\n" + "=" * 70
        )
        return None

    use_email = email_addr or DEFAULT_EMAIL
    print(f"[gmail] Connecting to Gmail IMAP for {use_email}...")
    if company_hint:
        print(f"[gmail] Filtering emails by company hint: {company_hint!r}")

    try:
        mail = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT)
        mail.login(use_email, app_password)
        mail.select("INBOX")
    except imaplib.IMAP4.error as exc:
        print(f"[gmail] IMAP login failed: {exc}")
        print(
            "[gmail] Make sure you're using an App Password, not your regular Gmail password."
        )
        # User 2026-09-10: bad credentials stay bad all run — cache it so
        # later OTP walls skip IMAP instantly instead of burning 90s each.
        # Fix: set a VALID 16-char App Password in GMAIL_APP_PASSWORD.
        if "AUTHENTICATIONFAILED" in str(exc).upper():
            globals()["_GMAIL_IMAP_DEAD"] = True
            print(
                "[gmail] Cached: IMAP disabled for this run "
                "(OTP walls will skip Gmail polling)."
            )
        return None
    except Exception as exc:
        print(f"[gmail] Connection error: {exc}")
        return None

    # Poll for OTP email
    start = time.time()
    otp_code = None

    while time.time() - start < timeout:
        try:
            # Search for recent emails (last 5 minutes)
            status, messages = mail.search(None, "UNSEEN")
            if status != "OK" or not messages[0]:
                status, messages = mail.search(None, "ALL")

            if status != "OK" or not messages[0]:
                time.sleep(5.0)
                continue

            msg_ids = messages[0].split()
            _recent_ids = list(reversed(msg_ids[-12:]))
            _scanned: list[tuple[bool, str, str, str]] = []
            for msg_id in _recent_ids:
                status, msg_data = mail.fetch(msg_id, "(RFC822)")
                if status != "OK":
                    continue
                raw_email = msg_data[0][1]
                msg = email_mod.message_from_bytes(raw_email)
                from_addr = msg.get("From", "") or ""
                subject = msg.get("Subject", "") or ""
                body = _extract_email_body(msg)
                _scanned.append(
                    (
                        (
                            _is_sms_gateway_sender(from_addr)
                            or _is_sms_forward_subject(subject)
                        ),
                        from_addr,
                        subject,
                        body,
                    )
                )
            # SMS-gateway messages first, then others.
            _ordered = [e for e in _scanned if e[0]] + [e for e in _scanned if not e[0]]

            # If company_hint is provided, separate matching vs non-matching
            if company_hint:
                _company_lower = company_hint.lower().strip()

                # Extract just the company name from "Company Name <noreply@company.com>"
                def _matches_company(from_addr: str, subject: str) -> bool:
                    combined = f"{from_addr} {subject}".lower()
                    return _company_lower in combined

                _matching = [e for e in _ordered if _matches_company(e[1], e[2])]
                _non_matching = [
                    e for e in _ordered if not _matches_company(e[1], e[2])
                ]

                # Try company-matching emails first
                for _is_sms, _frm, _subj, _body in _matching:
                    full_text = f"{_subj} {_body}"
                    _code = _extract_otp_from_text(full_text)
                    if _code:
                        otp_code = _code
                        _src = "SMS-gateway " if _is_sms else ""
                        print(
                            f"[gmail] Found OTP code: {otp_code} "
                            f"({_src}from: {_frm[:80]}, subj: {_subj[:80]})"
                        )
                        break

                # Fall back to non-matching only if no matching found
                if not otp_code:
                    for _is_sms, _frm, _subj, _body in _non_matching:
                        full_text = f"{_subj} {_body}"
                        _code = _extract_otp_from_text(full_text)
                        if _code:
                            otp_code = _code
                            _src = "SMS-gateway " if _is_sms else ""
                            print(
                                f"[gmail] Found OTP code (no company match): {otp_code} "
                                f"({_src}from: {_frm[:80]}, subj: {_subj[:80]})"
                            )
                            break
            else:
                for _is_sms, _frm, _subj, _body in _ordered:
                    full_text = f"{_subj} {_body}"
                    _code = _extract_otp_from_text(full_text)
                    if _code:
                        otp_code = _code
                        _src = "SMS-gateway " if _is_sms else ""
                        print(
                            f"[gmail] Found OTP code: {otp_code} "
                            f"({_src}from: {_frm[:60] or _subj[:60]})"
                        )
                        break

            if otp_code:
                break

            print(
                f"[gmail] No OTP found yet, checking again in 5s... ({int(timeout - (time.time() - start))}s left)"
            )
            time.sleep(5.0)

        except Exception as exc:
            print(f"[gmail] Error reading emails: {exc}")
            time.sleep(5.0)

    try:
        mail.logout()
    except Exception:
        pass

    if not otp_code:
        print("[gmail] Could not find OTP code in emails. Enter it manually.")

    return otp_code


def _extract_email_body(msg: Any) -> str:
    """Extract text body from an email message."""
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            if content_type == "text/plain":
                try:
                    body += part.get_payload(decode=True).decode(
                        "utf-8", errors="replace"
                    )
                except Exception:
                    pass
            elif content_type == "text/html" and not body:
                try:
                    html = part.get_payload(decode=True).decode(
                        "utf-8", errors="replace"
                    )
                    # Simple HTML tag stripping
                    body += re.sub(r"<[^>]+>", " ", html)
                except Exception:
                    pass
    else:
        try:
            body = msg.get_payload(decode=True).decode("utf-8", errors="replace")
        except Exception:
            pass
    return body


def _extract_otp_from_text(text: str) -> str | None:
    """Extract OTP/verification code from email text."""
    # Common OTP patterns:
    # "Your verification code is: 123456"
    # "Code: 123456"
    # "OTP: 123456"
    # "Enter 123456 to verify"
    # "your code is 123456"
    patterns = [
        r"(?:verification|security|confirmation|auth)\s*code\s*(?:is\s*:?\s*|:\s*)(\d{4,8})",
        r"(?:your|the)\s*code\s*(?:is\s*:?\s*|:\s*)(\d{4,8})",
        r"(?:otp|one.?time.?password)\s*(?:is\s*:?\s*|:\s*)(\d{4,8})",
        r"(?:enter|use)\s*(?:the\s*)?(?:code\s*)?(\d{4,8})\s*(?:to|for|in)",
        r"code\s*:\s*(\d{4,8})",
        r"(?:^|\s)(\d{6})(?:\s|$)",  # Standalone 6-digit number
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)
    return None


# ── OTP Page Filling ──────────────────────────────────────────────────────────


def fill_otp_on_page(driver: Any, otp_code: str) -> bool:
    """Find OTP input field(s) on the page and type the code.

    Robust general OTP-fill for external apply pages. Strategies, in order:
      1. Single OTP input — exhaustive selector set covering name/id/aria/
         placeholder/autocomplete/inputmode patterns.
      2. Segmented digit boxes — 4-8 `input[maxlength="1"]` siblings (modern
         React OTP components like react-otp-input, mui-otp-input).
      3. Currently-focused input (some pages auto-focus the OTP field).
      4. Any visible numeric input with maxlength matching the code length.
      5. Any short visible text input near the words "code"/"OTP"/"verification".
    """
    # Reset to top-level page — caller may be inside an iframe
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    if not _SELENIUM_OK or driver is None or not otp_code:
        return False

    print(f"[account] Attempting to fill OTP: {otp_code}")
    _otp_len = len(otp_code)

    def _try_submit():
        """Click a verify-style button (or press Enter) to submit the OTP."""
        for btn_text in (
            "Verify",
            "Submit",
            "Confirm",
            "Continue",
            "Sign in",
            "Log in",
            "Send",
            "Next",
            "Done",
        ):
            try:
                if _click_button_by_text(driver, btn_text):
                    return True
            except Exception:
                continue
        return False

    # Strategy 1: Single OTP input field — broad selector set.
    otp_selectors = [
        (By.CSS_SELECTOR, "input[autocomplete='one-time-code']"),
        (By.CSS_SELECTOR, "input[name*='otp' i]"),
        (By.CSS_SELECTOR, "input[name*='code' i]"),
        (By.CSS_SELECTOR, "input[name*='verification' i]"),
        (By.CSS_SELECTOR, "input[name*='token' i]"),
        (By.CSS_SELECTOR, "input[name*='confirm' i]"),
        (By.CSS_SELECTOR, "input[id*='otp' i]"),
        (By.CSS_SELECTOR, "input[id*='code' i]"),
        (By.CSS_SELECTOR, "input[id*='verification' i]"),
        (By.CSS_SELECTOR, "input[id*='confirm' i]"),
        (By.CSS_SELECTOR, "input[aria-label*='code' i]"),
        (By.CSS_SELECTOR, "input[aria-label*='verification' i]"),
        (By.CSS_SELECTOR, "input[aria-label*='otp' i]"),
        (By.CSS_SELECTOR, "input[placeholder*='code' i]"),
        (By.CSS_SELECTOR, "input[placeholder*='verification' i]"),
        (By.CSS_SELECTOR, "input[placeholder*='otp' i]"),
        (By.CSS_SELECTOR, "input[data-testid*='otp' i]"),
        (By.CSS_SELECTOR, "input[data-testid*='code' i]"),
        (By.CSS_SELECTOR, "input[inputmode='numeric']"),
    ]

    field = _find_first_visible(driver, otp_selectors)
    if field is not None:
        _fill_input(field, otp_code)
        time.sleep(0.5)
        # Try a real submit button first, fall back to Enter.
        if not _try_submit():
            try:
                field.send_keys(Keys.ENTER)
            except Exception:
                pass
        print(f"[account] Filled OTP via selector match and submitted")
        return True

    # Strategy 2: Multiple single-digit inputs (react-otp-input, mui-otp-input).
    try:
        digit_inputs = driver.find_elements(By.CSS_SELECTOR, "input[maxlength='1']")
        visible_digits = [el for el in digit_inputs if el.is_displayed()]
        if 4 <= len(visible_digits) <= 8:
            for i, digit in enumerate(otp_code[: len(visible_digits)]):
                try:
                    visible_digits[i].clear()
                except Exception:
                    pass
                visible_digits[i].send_keys(digit)
                time.sleep(0.1)
            print(f"[account] Filled {len(visible_digits)}-digit segmented OTP")
            time.sleep(0.5)
            _try_submit()
            return True
    except Exception:
        pass

    # Strategy 3: Currently-focused input — some pages auto-focus OTP field.
    try:
        focused = driver.switch_to.active_element
        if focused and focused.tag_name.lower() == "input":
            _fill_input(focused, otp_code)
            if not _try_submit():
                try:
                    focused.send_keys(Keys.ENTER)
                except Exception:
                    pass
            print("[account] Filled OTP in focused input")
            return True
    except Exception:
        pass

    # Strategy 4: Any visible numeric/tel input whose maxlength matches code.
    try:
        cand = driver.find_elements(
            By.CSS_SELECTOR,
            "input[type='tel'], input[type='number'], input[type='text']",
        )
        for el in cand:
            try:
                if not el.is_displayed():
                    continue
                _ml = el.get_attribute("maxlength") or ""
                _ml_int = int(_ml) if _ml.isdigit() else 0
                if _ml_int and _ml_int == _otp_len:
                    _fill_input(el, otp_code)
                    time.sleep(0.5)
                    if not _try_submit():
                        try:
                            el.send_keys(Keys.ENTER)
                        except Exception:
                            pass
                    print(
                        f"[account] Filled OTP in maxlength-matched input ({_ml_int})"
                    )
                    return True
            except Exception:
                continue
    except Exception:
        pass

    # Strategy 5: Find any short text input whose nearby DOM mentions code/OTP.
    try:
        ok = driver.execute_script(
            r"""
            var code = arguments[0];
            function vis(el) {
                var r = el.getBoundingClientRect();
                if (r.width < 20 || r.height < 15) return false;
                var s = window.getComputedStyle(el);
                return s.display !== 'none' && s.visibility !== 'hidden';
            }
            var inputs = document.querySelectorAll('input[type="text"], input[type="tel"], input[type="number"], input:not([type])');
            for (var i = 0; i < inputs.length; i++) {
                var el = inputs[i];
                if (!vis(el)) continue;
                var ctx = (el.closest('form, section, div, label') || el).innerText || '';
                ctx = ctx.toLowerCase();
                if (ctx.indexOf('code') !== -1 || ctx.indexOf('otp') !== -1
                    || ctx.indexOf('verification') !== -1 || ctx.indexOf('verify') !== -1) {
                    el.focus();
                    el.value = code;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                    return true;
                }
            }
            return false;
        """,
            otp_code,
        )
        if ok:
            time.sleep(0.4)
            _try_submit()
            print("[account] Filled OTP via context-text scan")
            return True
    except Exception:
        pass

    print("[account] Could not find OTP input field on page")
    return False


def read_verification_email(
    timeout: float = 90.0, company_hint: str = ""
) -> str | None:
    """
    Read and return the FULL content of the most recent verification email from
    the company being applied to. Unlike read_gmail_otp which only extracts the
    numeric code, this returns the actual email (from, subject, body) so Gemini
    can decide whether it's a code, a link, a confirm button, etc.

    Returns a formatted string with email details, or None if not found.
    """
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        print("\n[gmail] GMAIL_APP_PASSWORD not set — cannot read emails.\n")
        return None

    use_email = DEFAULT_EMAIL
    print(f"[gmail] Connecting to Gmail IMAP for verification email...")
    if company_hint:
        print(f"[gmail] Looking for verification from: {company_hint!r}")

    try:
        mail = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT)
        mail.login(use_email, app_password)
        mail.select("INBOX")
    except Exception as exc:
        print(f"[gmail] Connection/login error: {exc}")
        return None

    _company_lower = company_hint.strip().lower() if company_hint else ""
    result = None
    start = time.time()

    # Poll for verification email
    while time.time() - start < timeout:
        try:
            status, messages = mail.search(None, "UNSEEN")
            if status != "OK" or not messages[0]:
                status, messages = mail.search(None, "ALL")
            if status != "OK" or not messages[0]:
                time.sleep(5.0)
                continue

            msg_ids = messages[0].split()
            _recent_ids = list(reversed(msg_ids[-15:]))

            for msg_id in _recent_ids:
                status, msg_data = mail.fetch(msg_id, "(RFC822)")
                if status != "OK":
                    continue
                raw_email = msg_data[0][1]
                msg = email_mod.message_from_bytes(raw_email)
                from_addr = msg.get("From", "") or ""
                subject = msg.get("Subject", "") or ""
                body = _extract_email_body(msg)

                # Check if this looks like a verification/OTP email
                full_text = f"{subject} {body}".lower()
                _is_verify = any(
                    kw in full_text
                    for kw in (
                        "verification",
                        "otp",
                        "one-time",
                        "one time",
                        "confirmation",
                        "confirm",
                        "verify",
                        "code",
                        "magic link",
                        "sign in link",
                        "secure link",
                    )
                )

                if not _is_verify:
                    continue

                # If company hint provided, check for match
                if _company_lower:
                    combined = f"{from_addr} {subject}".lower()
                    if _company_lower not in combined:
                        continue

                result = (
                    f"From: {from_addr}\n"
                    f"Subject: {subject}\n"
                    f"Body:\n{body.strip()[:2000]}"
                )
                print(f"[gmail] Found verification email from: {from_addr[:60]}")
                print(f"[gmail] Subject: {subject[:80]}")
                break

            if result:
                break
            time.sleep(5.0)

        except Exception as exc:
            print(f"[gmail] Error reading emails: {exc}")
            time.sleep(5.0)

    try:
        mail.logout()
    except Exception:
        pass

    if not result:
        print("[gmail] No verification email found in inbox.")

    return result


# ── Google 2-Step Verification Handler ────────────────────────────────────────

_GOOGLE_2SV_URL_SIGNALS = (
    "accounts.google.com/signin/challenge",
    "accounts.google.com/signin/v2/challenge",
    "accounts.google.com/signin/selectchallenge",
    "accounts.google.com/v3/signin/challenge",
)

_GOOGLE_2SV_BODY_SIGNALS = (
    "2-step verification",
    "2 step verification",
    "two-step verification",
    "verify it's you",
    "verify its you",
    "enter the code",
    "enter verification code",
    "tap yes on your phone",
    "open the gmail app",
    "we sent a verification code",
    "we sent a code",
    "get a verification code at",
    "try another way",
    "use another way",
)


def _on_google_oauth_window(driver: Any) -> bool:
    try:
        return "accounts.google.com" in (driver.current_url or "").lower()
    except Exception:
        return False


def _google_2sv_page_detected(driver: Any) -> bool:
    if not _SELENIUM_OK or driver is None:
        return False
    try:
        url = (driver.current_url or "").lower()
    except Exception:
        url = ""
    if any(sig in url for sig in _GOOGLE_2SV_URL_SIGNALS):
        return True
    if "accounts.google.com" not in url:
        return False
    try:
        body = driver.find_element(By.TAG_NAME, "body").text.lower()
    except Exception:
        return False
    return any(sig in body for sig in _GOOGLE_2SV_BODY_SIGNALS)


def attach_to_google_oauth_window(driver: Any) -> str | None:
    """Switch into the Google OAuth window/tab if one is open.

    Returns the previous window handle so the caller can hop back, or None
    if we were already on the Google window, or no Google window exists.
    """
    if not _SELENIUM_OK or driver is None:
        return None
    try:
        prev = driver.current_window_handle
    except Exception:
        return None
    if _on_google_oauth_window(driver):
        return None
    try:
        for h in list(driver.window_handles):
            if h == prev:
                continue
            try:
                driver.switch_to.window(h)
            except Exception:
                continue
            if _on_google_oauth_window(driver):
                return prev
    except Exception:
        pass
    try:
        driver.switch_to.window(prev)
    except Exception:
        pass
    return None


def _click_text_link(driver: Any, candidates: list[str]) -> bool:
    """Click the first visible button/link/role-button whose text contains any candidate."""
    if not _SELENIUM_OK or driver is None:
        return False
    for cand in candidates:
        try:
            target = driver.execute_script(
                """
                var needle = arguments[0].toLowerCase();
                var nodes = document.querySelectorAll(
                    'button, a, div[role=\"button\"], span[role=\"button\"], '
                    + 'li[role=\"link\"], div[role=\"link\"]'
                );
                for (var i = 0; i < nodes.length; i++) {
                    var n = nodes[i];
                    var txt = (n.innerText || n.textContent || '').trim().toLowerCase();
                    if (!txt || txt.length > 200) continue;
                    if (txt.indexOf(needle) === -1) continue;
                    var r = n.getBoundingClientRect();
                    if (r.width < 2 || r.height < 2) continue;
                    return n;
                }
                return null;
                """,
                cand,
            )
            if target is None:
                continue
            try:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", target
                )
            except Exception:
                pass
            try:
                target.click()
                return True
            except Exception:
                try:
                    driver.execute_script("arguments[0].click();", target)
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


def _read_google_verification_code_from_gmail(
    target_email: str,
    timeout: float = 120.0,
) -> str | None:
    """Poll Gmail via IMAP for a fresh Google verification code email.

    Restricts the search to accounts.google.com / no-reply@google.com so we
    don't accidentally grab a stale code from a different site.
    """
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        print(
            "[google-2sv] GMAIL_APP_PASSWORD not set — cannot read 2SV code automatically"
        )
        return None
    print(f"[google-2sv] Polling {target_email} for Google verification code...")
    try:
        mail = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT)
        mail.login(target_email, app_password)
        mail.select("INBOX")
    except Exception as exc:
        print(f"[google-2sv] IMAP login failed: {exc}")
        return None

    start = time.time()
    code: str | None = None
    seen_uids: set = set()
    google_filters = (
        '(UNSEEN FROM "accounts.google.com")',
        '(UNSEEN FROM "no-reply@google.com")',
        '(FROM "accounts.google.com")',
        '(FROM "no-reply@google.com")',
    )

    while time.time() - start < timeout:
        try:
            ids: list[bytes] = []
            for criteria in google_filters:
                status, data = mail.search(None, criteria)
                if status == "OK" and data and data[0]:
                    ids = data[0].split()[-5:]
                    if ids:
                        break
            for mid in reversed(ids):
                if mid in seen_uids:
                    continue
                seen_uids.add(mid)
                status, msg_data = mail.fetch(mid, "(RFC822)")
                if status != "OK":
                    continue
                msg = email_mod.message_from_bytes(msg_data[0][1])
                subject = msg.get("Subject", "") or ""
                body = _extract_email_body(msg)
                cand = _extract_otp_from_text(f"{subject}\n{body}")
                if cand and len(cand) == 6:
                    code = cand
                    print(
                        f"[google-2sv] Found Google 2SV code: {code} (subject: {subject[:70]})"
                    )
                    break
            if code:
                break
            print(
                f"[google-2sv] No Google code yet, waiting 5s... ({int(timeout - (time.time() - start))}s left)"
            )
            time.sleep(5.0)
        except Exception as exc:
            print(f"[google-2sv] Poll error: {exc}")
            time.sleep(5.0)

    try:
        mail.logout()
    except Exception:
        pass
    if not code:
        print("[google-2sv] No Google verification code email arrived in time")
    return code


def complete_google_account_signin(driver: Any, timeout: float = 60.0) -> str:
    """Drive an accounts.google.com sign-in page to completion.

    Google's auth UI is one-field-per-page (account chooser → email →
    password → 2SV challenge), which the generic site form-filler cannot
    handle. Use the configured application email and the signed-in browser
    session. Google password challenges require manual sign-in.

    Returns "success" (left accounts.google.com), "failed", or
    "not_google" (was never on a Google auth page).
    """
    g_email = DEFAULT_EMAIL
    g_password = ""
    try:
        if "accounts.google.com" not in (driver.current_url or "").lower():
            return "not_google"
    except Exception:
        return "not_google"
    deadline = time.time() + timeout
    password_tried = False
    email_tried = False
    while time.time() < deadline:
        try:
            url = (driver.current_url or "").lower()
        except Exception:
            return "failed"
        if "accounts.google.com" not in url:
            print("[google-signin] left accounts.google.com — OAuth complete")
            return "success"
        if _google_2sv_page_detected(driver):
            r = handle_google_2sv(driver, g_email, timeout=150.0)
            if r in ("success", "no_2sv"):
                time.sleep(2.0)
                continue
            return "failed"
        try:
            step = driver.execute_script(
                r"""
                function vis(el){ if(!el) return false;
                    var r = el.getBoundingClientRect();
                    var s = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 &&
                        s.display !== 'none' && s.visibility !== 'hidden'; }
                var want = (arguments[0] || '').toLowerCase();
                var lis = document.querySelectorAll('[data-identifier], li');
                for (var i = 0; i < lis.length; i++){
                    var t = ((lis[i].getAttribute('data-identifier') || '')
                        + ' ' + (lis[i].textContent || '')).toLowerCase();
                    if (want && t.indexOf(want) !== -1 && vis(lis[i])){
                        lis[i].click(); return 'chose_account'; }
                }
                var pw = document.querySelector(
                    'input[name=Passwd], input[type=password]');
                if (vis(pw)) return 'password';
                var em = document.querySelector(
                    'input[type=email]#identifierId, input[type=email]');
                if (vis(em)) return 'email';
                return '';
            """,
                g_email,
            )
        except Exception:
            step = ""
        if step == "chose_account":
            print(f"[google-signin] picked account {g_email} from chooser")
            time.sleep(2.5)
            continue
        if step == "email":
            if email_tried:
                # Email page re-shown after submit → unknown account.
                print("[google-signin] email page re-shown — giving up")
                return "failed"
            email_tried = True
            try:
                el = driver.execute_script(
                    "return document.querySelector("
                    "'input[type=email]#identifierId, input[type=email]');"
                )
                el.clear()
                el.send_keys(g_email)
                el.send_keys("\n")
                print(f"[google-signin] submitted email {g_email}")
            except Exception as exc:
                print(f"[google-signin] email entry failed: {exc}")
                return "failed"
            time.sleep(3.0)
            continue
        if step == "password":
            if not g_password:
                print(
                    "[google-signin] GOOGLE_SIGNIN_PASSWORD not set — "
                    "cannot complete password page"
                )
                return "failed"
            if password_tried:
                # Password page re-shown after submit → wrong password.
                print(
                    "[google-signin] password page re-shown — wrong "
                    "password or extra challenge; giving up"
                )
                return "failed"
            password_tried = True
            try:
                el = driver.execute_script(
                    "return document.querySelector("
                    "'input[name=Passwd], input[type=password]');"
                )
                el.clear()
                el.send_keys(g_password)
                el.send_keys("\n")
                print("[google-signin] submitted password")
            except Exception as exc:
                print(f"[google-signin] password entry failed: {exc}")
                return "failed"
            time.sleep(3.5)
            continue
        time.sleep(1.0)
    print("[google-signin] timed out on accounts.google.com")
    return "failed"


def handle_google_2sv(
    driver: Any,
    target_email: str = "",
    timeout: float = 150.0,
) -> str:
    """Best-effort completion of Google 2-Step Verification.

    Strategy (in order):
      1. "Yes, it's me" confirmation page  → click Yes.
      2. Method-picker page                → open "Try another way" if
         needed, then pick the email-OTP option.
      3. Code-entry page                   → poll Gmail for the 6-digit
         code from accounts.google.com, fill it, submit.

    Returns:
      "success" - 2SV cleared
      "skip"    - method requires human input (phone tap, authenticator app)
                  or the email code never arrived
      "no_2sv"  - no 2SV page was ever detected
    """
    if not _SELENIUM_OK or driver is None:
        return "no_2sv"

    prev_handle = attach_to_google_oauth_window(driver)

    try:
        if not _google_2sv_page_detected(driver):
            return "no_2sv"

        print("[google-2sv] 2-Step Verification page detected")
        use_email = target_email or DEFAULT_EMAIL
        end_by = time.time() + timeout

        otp_selectors = [
            (By.CSS_SELECTOR, "input[autocomplete='one-time-code']"),
            (By.CSS_SELECTOR, "input[name='Pin']"),
            (By.CSS_SELECTOR, "input[name='code']"),
            (By.CSS_SELECTOR, "input[name='totpPin']"),
            (By.CSS_SELECTOR, "input[type='tel']"),
            (By.CSS_SELECTOR, "input[id*='code' i]"),
            (By.CSS_SELECTOR, "input[aria-label*='code' i]"),
        ]
        email_method_phrases = [
            "get a verification code at",
            "get a verification code by email",
            "send a verification email",
            "confirm your recovery email",
            "verification code by email",
            "code at your recovery email",
        ]

        for _round in range(6):
            if time.time() >= end_by:
                break

            # 1. "Yes, it's me" confirmation.
            for txt in (
                "yes, it's me",
                "yes, its me",
                "yes, that was me",
                "yes, it was me",
            ):
                if _click_text_link(driver, [txt]):
                    print(f"[google-2sv] Clicked confirmation: {txt!r}")
                    time.sleep(3.0)
                    break
            if not _google_2sv_page_detected(driver):
                break

            # 2. If the code field is already on the page, fall through to fill.
            otp_input = _find_first_visible(driver, otp_selectors)
            if otp_input is None:
                if _click_text_link(driver, email_method_phrases):
                    print("[google-2sv] Selected email-based verification method")
                    time.sleep(3.0)
                    continue
                if _click_text_link(
                    driver, ["try another way", "use another way", "more options"]
                ):
                    print("[google-2sv] Opened method picker")
                    time.sleep(2.5)
                    continue
                print("[google-2sv] No automatable option on this page — skipping")
                return "skip"

            # 3. Code-entry page — poll Gmail, fill, submit.
            remaining = max(30.0, end_by - time.time())
            code = _read_google_verification_code_from_gmail(
                use_email, timeout=min(remaining, 120.0)
            )
            if not code:
                return "skip"
            try:
                otp_input.clear()
            except Exception:
                pass
            _fill_input(otp_input, code)
            time.sleep(0.5)
            if not _click_text_link(driver, ["next", "verify", "submit", "done"]):
                try:
                    otp_input.send_keys(Keys.ENTER)
                except Exception:
                    pass
            time.sleep(4.5)
            if not _google_2sv_page_detected(driver):
                print("[google-2sv] Verification code accepted")
                break
            print("[google-2sv] Code did not clear page — bailing out")
            return "skip"

        if _google_2sv_page_detected(driver):
            return "skip"
        return "success"
    finally:
        # Hop back to the caller's window if the Google popup auto-closed
        # or we left it open by accident.
        try:
            if prev_handle and prev_handle in driver.window_handles:
                if not _on_google_oauth_window(driver):
                    driver.switch_to.window(prev_handle)
        except Exception:
            pass


# ── Email Confirmation Handler ────────────────────────────────────────────────


def _detect_email_confirmation_page(driver: Any) -> bool:
    """Check if the page is asking the user to confirm/verify their email."""
    if not _SELENIUM_OK or driver is None:
        return False
    try:
        body_text = driver.find_element(By.TAG_NAME, "body").text.lower()
    except Exception:
        return False

    confirm_signals = (
        "confirm your email",
        "verify your email",
        "confirm email address",
        "verify email address",
        "confirm your account",
        "you have to confirm your email",
        "check your email",
        "we sent you a confirmation",
        "we sent a confirmation",
        "verification email",
        "confirmation email",
        "confirm your email address before continuing",
        "resend the email",
        "resend confirmation",
        "click the link in your email",
        "click the link we sent",
        "activate your account",
    )
    return any(sig in body_text for sig in confirm_signals)


def read_gmail_confirmation(
    timeout: float = 180.0,
    company_hints: list[str] | None = None,
    initial_wait: float = 15.0,
    max_retries: int = 8,
) -> dict | None:
    """
    Read Gmail for a confirmation/verification email and extract:
    - Confirmation links (URLs to click)
    - Verification codes (numeric OTP)

    Waits for the email to arrive, then searches with retries.
    Uses company_hints (domain parts, company name) to find the right email.

    Returns dict: {"link": "https://...", "code": "123456"} or None.
    """
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        print(
            "\n" + "=" * 70 + "\n"
            "[gmail] GMAIL_APP_PASSWORD not set -- cannot read confirmation email.\n"
            "  Set it:  set GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx\n"
            "  Get one: https://myaccount.google.com/apppasswords\n" + "=" * 70
        )
        return None

    use_email = DEFAULT_EMAIL
    # Filter out short/generic hints that cause false matches (e.g. "app" matches "apply")
    _skip_hints = {
        "app",
        "www",
        "com",
        "org",
        "net",
        "job",
        "jobs",
        "the",
        "and",
        "for",
    }
    hints = [
        h.lower()
        for h in (company_hints or [])
        if len(h) >= 3 and h.lower() not in _skip_hints
    ]
    print(f"[gmail] Will check Gmail ({use_email}) for confirmation email")
    if hints:
        print(f"[gmail] Company hints for matching: {hints[:5]}")

    # ── Wait before first check so the email has time to arrive ──
    print(f"[gmail] Waiting {int(initial_wait)}s for the email to arrive...")
    time.sleep(initial_wait)

    try:
        mail = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT)
        mail.login(use_email, app_password)
        mail.select("INBOX")
    except Exception as exc:
        print(f"[gmail] IMAP login failed: {exc}")
        return None

    result = None
    retry_wait = 10.0  # seconds between retries, increases each time

    for attempt in range(1, max_retries + 1):
        elapsed = time.time()
        # Last-resort pass (user 2026-06-18): on the FINAL attempt, stop
        # requiring a subject-keyword or company-hint match. Many real
        # verification emails (magic links, ATS welcome mails) arrive from an
        # unexpected sender with a subject that contains none of our keywords,
        # so they scored 0 and were skipped — "local couldn't find the email".
        # On the last attempt we instead accept ANY recent email that actually
        # contains a confirmation link or OTP code, newest first.
        _last_resort = attempt == max_retries
        print(
            f"[gmail] Attempt {attempt}/{max_retries} -- searching inbox..."
            + ("  (LAST-RESORT: link/code in any recent email)" if _last_resort else "")
        )

        try:
            # Refresh inbox
            mail.noop()

            # Search UNSEEN first, then ALL recent
            status, messages = mail.search(None, "UNSEEN")
            if status != "OK" or not messages[0]:
                status, messages = mail.search(None, "ALL")
            if status != "OK" or not messages[0]:
                print(f"[gmail] Inbox empty or unreadable")
            else:
                msg_ids = messages[0].split()
                # Check last 15 emails (most recent first)
                for msg_id in reversed(msg_ids[-15:]):
                    # Per-email try/except so one malformed message doesn't
                    # abort the whole batch (the prior "'int' object has no
                    # attribute 'decode'" we saw came from a single bad
                    # email and killed the entire retry attempt).
                    try:
                        status, msg_data = mail.fetch(msg_id, "(RFC822)")
                        if status != "OK":
                            continue

                        # IMAP fetch can return weird shapes when a message
                        # has flag-only responses mixed in: skip anything
                        # that isn't a (header, bytes) tuple.
                        raw_email = None
                        for _part in msg_data:
                            if (
                                isinstance(_part, tuple)
                                and len(_part) >= 2
                                and isinstance(_part[1], (bytes, bytearray))
                            ):
                                raw_email = bytes(_part[1])
                                break
                        if raw_email is None:
                            continue

                        msg = email_mod.message_from_bytes(raw_email)
                    except Exception as _fexc:
                        # Single-message parse failure — log and move on.
                        print(f"[gmail]   Skipped malformed message: {_fexc}")
                        continue
                    subject = msg.get("Subject", "") or ""
                    sender = msg.get("From", "") or ""
                    subject_low = subject.lower()
                    sender_low = sender.lower()

                    # ── Match by company hints in sender or subject ──
                    hint_match = False
                    if hints:
                        combined = f"{sender_low} {subject_low}"
                        hint_match = any(h in combined for h in hints)

                    # ── Match by confirmation keywords in subject ──
                    keyword_match = any(
                        kw in subject_low
                        for kw in (
                            "confirm",
                            "verify",
                            "verification",
                            "verif",
                            "activate",
                            "activation",
                            "activat",
                            "account confirmation",
                            "email confirmation",
                            "confirm your",
                            "verify your",
                            "action required",
                            "one-time",
                            "otp",
                            "security code",
                            "login code",
                            "sign in",
                            "magic link",
                            "login link",
                        )
                    )

                    # ── Score this email — higher score = better match ──
                    score = 0
                    if hint_match:
                        score += 2
                        # Bonus if hint matches sender domain/name (not just subject)
                        if any(h in sender_low for h in hints):
                            score += 3
                    if keyword_match:
                        score += 2

                    # Skip emails with no relevance at all — EXCEPT on the
                    # last-resort pass, where we still extract link/code below
                    # and accept the email if one is present.
                    if score == 0 and not _last_resort:
                        continue

                    print(
                        f"[gmail] Checking email (score={score}): '{subject[:60]}' from {sender[:40]}"
                    )

                    body = _extract_email_body(msg)
                    html_body = ""
                    if msg.is_multipart():
                        for part in msg.walk():
                            if part.get_content_type() == "text/html":
                                try:
                                    html_body = part.get_payload(decode=True).decode(
                                        "utf-8", errors="replace"
                                    )
                                except Exception:
                                    pass
                    else:
                        try:
                            payload = msg.get_payload(decode=True).decode(
                                "utf-8", errors="replace"
                            )
                            if "<html" in payload.lower() or "<a " in payload.lower():
                                html_body = payload
                        except Exception:
                            pass

                    full_text = f"{subject_low} {body}"

                    # Extract confirmation link from HTML
                    confirm_link = _extract_confirmation_link(html_body or body)
                    # Extract OTP code
                    otp_code = _extract_otp_from_text(full_text)

                    if confirm_link or otp_code:
                        score += 3

                    # Must have meaningful match: company hint in sender + keyword/link/code
                    # Reject emails that only match by a generic keyword (no company hint)
                    if not hint_match and not (confirm_link or otp_code):
                        print(f"[gmail]   Skipped — no company match and no link/code")
                        continue

                    if not (confirm_link or otp_code or keyword_match):
                        print(f"[gmail]   Skipped — no link, code, or keyword match")
                        continue

                    # Extract ALL links from the email for Gemini
                    all_links = []
                    try:
                        all_href = re.findall(
                            r'href=["\']?(https?://[^"\'>\s]+)', html_body or body
                        )
                        all_links = list(
                            dict.fromkeys(all_href)
                        )  # dedupe, preserve order
                    except Exception:
                        pass

                    candidate = {
                        "link": confirm_link,
                        "code": otp_code,
                        "subject": subject,
                        "from": sender,
                        "body": body,
                        "all_links": all_links,
                        "_score": score,
                    }

                    # Keep the best scoring match
                    if result is None or score > result.get("_score", 0):
                        result = candidate
                        print(f"[gmail] *** Best match so far (score={score}) ***")
                        print(f"[gmail]   Subject: {subject[:80]}")
                        print(f"[gmail]   From: {sender[:60]}")
                        if confirm_link:
                            print(f"[gmail]   Link: {confirm_link[:120]}")
                        if otp_code:
                            print(f"[gmail]   Code: {otp_code}")

                    # If perfect match (company in sender + keyword + link/code), stop
                    if score >= 7:
                        break

            if result:
                break

            # ── Wait before next retry (increasing delay) ──
            wait = min(retry_wait, 30.0)
            print(f"[gmail] Not found yet -- waiting {int(wait)}s before retry...")
            time.sleep(wait)
            retry_wait += 5.0  # increase wait: 10, 15, 20, 25, 30, 30...

        except Exception as exc:
            print(f"[gmail] Error reading emails: {exc}")
            time.sleep(10.0)

    try:
        mail.logout()
    except Exception:
        pass

    if not result:
        print("[gmail] Could not find confirmation email after all retries")
    else:
        result.pop("_score", None)  # Clean up internal scoring field
    return result


def read_recent_emails(n: int = 3, initial_wait: float = 0.0) -> list[dict]:
    """Return the most recent `n` inbox emails as dicts, NEWEST FIRST, with NO
    keyword/company filtering — for the Gemini-driven verification flow (user
    2026-06-18: "provide gemini the most recent 3 email content ... gemini will
    look and do the web action"). Each dict:
        {subject, from, date, body, all_links, code}
    `code` is a best-effort locally-extracted OTP (may be ""); Gemini makes the
    final call. Returns [] on any connection error.
    """
    app_password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    if not app_password:
        print("[gmail] GMAIL_APP_PASSWORD not set -- cannot read recent emails.")
        return []
    if initial_wait > 0:
        print(f"[gmail] Waiting {int(initial_wait)}s for new mail to arrive...")
        time.sleep(initial_wait)
    try:
        mail = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, GMAIL_IMAP_PORT)
        mail.login(DEFAULT_EMAIL, app_password)
        mail.select("INBOX")
    except Exception as exc:
        print(f"[gmail] IMAP login failed: {exc}")
        return []
    out: list[dict] = []
    try:
        mail.noop()
        status, messages = mail.search(None, "ALL")
        if status == "OK" and messages and messages[0]:
            msg_ids = messages[0].split()
            for msg_id in reversed(msg_ids[-max(1, n) :]):
                try:
                    status, msg_data = mail.fetch(msg_id, "(RFC822)")
                    if status != "OK":
                        continue
                    raw_email = None
                    for _part in msg_data:
                        if (
                            isinstance(_part, tuple)
                            and len(_part) >= 2
                            and isinstance(_part[1], (bytes, bytearray))
                        ):
                            raw_email = bytes(_part[1])
                            break
                    if raw_email is None:
                        continue
                    msg = email_mod.message_from_bytes(raw_email)
                except Exception as _fexc:
                    print(f"[gmail]   Skipped malformed message: {_fexc}")
                    continue
                subject = msg.get("Subject", "") or ""
                sender = msg.get("From", "") or ""
                date = msg.get("Date", "") or ""
                body = _extract_email_body(msg)
                html_body = ""
                try:
                    if msg.is_multipart():
                        for part in msg.walk():
                            if part.get_content_type() == "text/html":
                                html_body = (
                                    part.get_payload(decode=True) or b""
                                ).decode("utf-8", errors="replace")
                                break
                    else:
                        payload = (msg.get_payload(decode=True) or b"").decode(
                            "utf-8", errors="replace"
                        )
                        if "<html" in payload.lower() or "<a " in payload.lower():
                            html_body = payload
                except Exception:
                    pass
                all_links = []
                try:
                    hrefs = re.findall(
                        r'href=["\']?(https?://[^"\'>\s]+)', html_body or body
                    )
                    all_links = list(dict.fromkeys(hrefs))
                except Exception:
                    pass
                out.append(
                    {
                        "subject": subject,
                        "from": sender,
                        "date": date,
                        "body": body,
                        "all_links": all_links,
                        "code": _extract_otp_from_text(f"{subject.lower()} {body}"),
                    }
                )
    except Exception as exc:
        print(f"[gmail] read_recent_emails error: {exc}")
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    print(f"[gmail] Fetched {len(out)} recent email(s) for verification.")
    return out


def _extract_confirmation_link(text: str) -> str:
    """Extract a confirmation/verification URL from email HTML or text."""
    if not text:
        return ""

    # Look for links with confirmation keywords in HTML href attributes
    href_patterns = [
        r'href=["\']?(https?://[^"\'>\s]*(?:confirm|verify|activate|token|auth)[^"\'>\s]*)["\']?',
        r'href=["\']?(https?://[^"\'>\s]*(?:email|account|registration)[^"\'>\s]*(?:confirm|verify|activate|token)[^"\'>\s]*)["\']?',
    ]
    for pattern in href_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1)

    # Look for plain URLs with confirmation keywords
    url_patterns = [
        r"(https?://\S*(?:confirm|verify|activate|token)\S*)",
    ]
    for pattern in url_patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            url = match.group(1).rstrip(".,;)>\"'")
            return url

    return ""


def handle_email_confirmation(driver: Any, timeout: float = 180.0) -> str:
    """
    Detect and handle "confirm your email" pages.

    1. Detect confirmation message on page
    2. Click "resend" link if available
    3. Wait for email to arrive, then search Gmail with retries
    4. If link found -> open in driver
    5. If code found -> fill on page

    Returns: "success", "manual", or "not_needed"
    """
    if not _SELENIUM_OK or driver is None:
        return "not_needed"

    if not _detect_email_confirmation_page(driver):
        return "not_needed"

    print("[account] *** Email confirmation required ***")

    # ── Extract company/site hints for email matching ──
    site_keywords = _extract_site_identity(driver)
    current_domain = ""
    try:
        current_domain = domain_for_url(driver.current_url)
    except Exception:
        pass
    # Build company hints: domain parts + page keywords
    company_hints = list(site_keywords)
    if current_domain:
        # Add domain parts (e.g. "dataannotation" from "app.dataannotation.tech")
        parts = current_domain.replace(".", " ").split()
        company_hints.extend(parts)
    # Deduplicate
    seen = set()
    company_hints = [
        h for h in company_hints if h.lower() not in seen and not seen.add(h.lower())
    ]
    print(f"[account] Company hints for email search: {company_hints[:5]}")

    # ── Try clicking "resend" link ──
    resent = False
    for btn_text in [
        "resend",
        "Resend",
        "Resend email",
        "Resend confirmation",
        "resend the email",
        "Send again",
        "send again",
        "resend the email from this page",
    ]:
        if _click_button_by_text(driver, btn_text):
            print(f"[account] Clicked resend: {btn_text}")
            resent = True
            break
    if not resent:
        # Try clicking <a> with resend in href or text
        try:
            for el in driver.find_elements(By.TAG_NAME, "a"):
                if el.is_displayed():
                    el_text = (el.text or "").lower()
                    el_href = (el.get_attribute("href") or "").lower()
                    if "resend" in el_text or "resend" in el_href:
                        el.click()
                        print(f"[account] Clicked resend link: {el_text[:40]}")
                        resent = True
                        break
        except Exception:
            pass

    if resent:
        print("[account] Resend clicked -- email should arrive shortly")
    else:
        print("[account] No resend link found -- checking for existing email")

    # ── Read Gmail with wait + retries ──
    confirmation = read_gmail_confirmation(
        timeout=timeout,
        company_hints=company_hints,
        initial_wait=15.0 if resent else 5.0,  # wait longer if we just resent
        max_retries=8,
    )

    if not confirmation:
        print("[account] Could not find confirmation email -- skipping")
        return "skip"

    # Handle confirmation link
    if confirmation.get("link"):
        link = confirmation["link"]
        print(f"[account] Opening confirmation link in browser...")
        try:
            driver.get(link)
            time.sleep(5.0)
            print(f"[account] Confirmation link opened -- checking result...")

            # After clicking confirmation link, we might land on login page
            page_text = ""
            try:
                page_text = driver.find_element(By.TAG_NAME, "body").text.lower()
            except Exception:
                pass

            if any(
                w in page_text
                for w in (
                    "confirmed",
                    "verified",
                    "activated",
                    "success",
                    "thank you",
                    "welcome",
                )
            ):
                print(f"[account] Email confirmed successfully!")
                return "success"
            elif any(w in page_text for w in ("sign in", "log in", "login")):
                print(f"[account] Email confirmed -- now on login page")
                return "success"
            else:
                print(f"[account] Confirmation link opened -- page result unclear")
                return "success"  # Link was clicked, assume it worked
        except Exception as exc:
            print(f"[account] Error opening confirmation link: {exc}")
            return "skip"

    # Handle confirmation code
    if confirmation.get("code"):
        code = confirmation["code"]
        print(f"[account] Filling confirmation code: {code}")
        if fill_otp_on_page(driver, code):
            time.sleep(3.0)
            return "success"
        else:
            print(f"[account] Could not find input field for confirmation code")
            return "skip"

    return "skip"

#!/usr/bin/env python3
"""Secure portal-account credential handling (user-directed 2026-12-09).

Rules:
- Portal accounts are created with your-email@example.com.
- The main account-creation password is NEVER hardcoded. It is read at
  runtime from the AUTO_APPLY_PASSWORD environment variable (or
  AUTO_APPLY_NEW_ACCOUNT_PASSWORD), a local untracked .env file, or the
  local applicant.json credentials.new_account_password field on the
  user's own machine. None of those values ship in the rectified ZIP.
- If a site's password criteria reject the main password, a compliant
  per-site password is generated (Gemini-browser-Auto candidate when the
  caller supplies one and it validates; otherwise a local rule-based
  generator using the `secrets` module) and stored in the existing
  credentials file (site_credentials.json here; credentials.txt is
  created when no credentials file exists). Stored passwords are reused
  on later visits to the same site before the main password.
- Password values are never logged; use mask_secret()/redact_secrets().
- If no main password is configured and no stored per-site password
  exists, account creation parks with a clear reason instead of guessing.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import string
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
APPLICATION_EMAIL = "your-email@example.com"

# Existing credentials files, in preference order. credentials.txt is the
# file created when none of these exist (user instruction 2026-12-09).
_CREDENTIAL_FILENAMES = ("site_credentials.json", "credentials.txt",
                         "site_credentials.txt")
PARK_REASON_NO_PASSWORD = (
    "account creation parked: no main password configured "
    "(set AUTO_APPLY_PASSWORD in a local .env on this machine)"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def site_key_for(url_or_host: str) -> str:
    host = (urlparse(str(url_or_host or "")).hostname
            or str(url_or_host or "")).lower().strip()
    return host[4:] if host.startswith("www.") else host


def mask_secret(value: str) -> str:
    return "***" if value else ""


def redact_secrets(text: str, secret_values) -> str:
    out = str(text or "")
    for secret in secret_values or ():
        if secret:
            out = out.replace(str(secret), "***")
    return out


# ── Main password source (never hardcoded) ───────────────────────────────

def _env_file_values(base_dir: Path) -> dict:
    values = {}
    env_path = Path(base_dir) / ".env"
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                values[key.strip()] = val.strip().strip("'\"")
    except OSError:
        pass
    return values


def configured_main_password(base_dir=None, environ=None) -> str:
    """Main account-creation password from env / local .env / local
    applicant.json. Returns '' when not configured (caller parks)."""
    base = Path(base_dir) if base_dir else BASE_DIR
    env = os.environ if environ is None else environ
    for name in ("AUTO_APPLY_PASSWORD", "AUTO_APPLY_NEW_ACCOUNT_PASSWORD"):
        value = str(env.get(name) or "").strip()
        if value:
            return value
    file_env = _env_file_values(base)
    for name in ("AUTO_APPLY_PASSWORD", "AUTO_APPLY_NEW_ACCOUNT_PASSWORD"):
        value = str(file_env.get(name) or "").strip()
        if value:
            return value
    try:
        data = json.loads((base / "applicant.json").read_text(encoding="utf-8"))
        value = str((data.get("credentials", {}) or {})
                    .get("new_account_password") or "").strip()
        if value:
            return value
    except (OSError, ValueError):
        pass
    return ""


# ── Credentials file (existing file wins; else create credentials.txt) ──

def credentials_file_path(base_dir=None) -> Path:
    base = Path(base_dir) if base_dir else BASE_DIR
    for name in _CREDENTIAL_FILENAMES:
        path = base / name
        if path.is_file():
            return path
    return base / "credentials.txt"


def _restrict_permissions(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # Windows: ACLs differ; best effort only.


def _read_json_store(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_txt_store(path: Path) -> dict:
    entries = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return entries
    for line in lines:
        parts = [p.strip() for p in line.strip().split("||")]
        if len(parts) >= 3 and parts[0]:
            entries[parts[0].lower()] = {
                "email": parts[1], "password": parts[2],
                "created_at": parts[3] if len(parts) > 3 else "",
            }
    return entries


def read_credentials_store(base_dir=None) -> dict:
    path = credentials_file_path(base_dir)
    if not path.is_file():
        return {}
    if path.suffix == ".json":
        return _read_json_store(path)
    return _read_txt_store(path)


def lookup_stored_password(site: str, base_dir=None,
                           email: str = APPLICATION_EMAIL) -> str:
    """Stored per-site password for the application email, or ''."""
    key = site_key_for(site)
    if not key:
        return ""
    store = read_credentials_store(base_dir)
    candidates = [key]
    parts = key.split(".")
    if len(parts) > 2:
        candidates.append(".".join(parts[1:]))
    for candidate in candidates:
        for stored_key, entry in store.items():
            if str(stored_key).lower() != candidate:
                continue
            if not isinstance(entry, dict):
                continue
            if str(entry.get("email") or "").strip().casefold() != email.casefold():
                continue
            password = str(entry.get("password") or "")
            if password and password != "google_oauth":
                return password
    return ""


def store_site_password(site: str, email: str, password: str,
                        base_dir=None, notes: str = "") -> Path:
    """Store a per-site password in the existing credentials file
    (credentials.txt created when none exists). Never logs the value."""
    base = Path(base_dir) if base_dir else BASE_DIR
    key = site_key_for(site)
    if not key or "@" not in str(email or "") or not password:
        raise ValueError("site, email and password are required")
    path = credentials_file_path(base)
    if path.suffix == ".json":
        store = _read_json_store(path) if path.is_file() else {}
        existing = store.get(key, {}) if isinstance(store.get(key), dict) else {}
        store[key] = {
            "email": str(email).strip(),
            "password": str(password),
            "job_url": existing.get("job_url", ""),
            "job_title": existing.get("job_title", ""),
            "created_at": existing.get("created_at") or _now_iso(),
            "updated_at": _now_iso(),
            "notes": notes or existing.get("notes", ""),
        }
        path.write_text(json.dumps(store, indent=2), encoding="utf-8")
    else:
        entries = _read_txt_store(path) if path.is_file() else {}
        created = (entries.get(key) or {}).get("created_at") or _now_iso()
        entries[key] = {"email": str(email).strip(),
                        "password": str(password), "created_at": created}
        lines = [f"{k} || {v['email']} || {v['password']} || {v['created_at']}"
                 for k, v in sorted(entries.items())]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _restrict_permissions(path)
    return path


# ── Password policy parsing / detection / generation ─────────────────────

_REJECTION_PATTERNS = (
    r"password[^.]{0,80}(too short|too long|at least|minimum|must contain|"
    r"must include|must be|does not meet|doesn't meet|not strong|weak|"
    r"invalid|requirements|at most|maximum|no more than)",
    r"(at least|minimum of)\s+\d+\s+characters",
    r"must contain[^.]{0,60}(uppercase|lowercase|number|digit|special|symbol)",
    r"password (requirements|criteria|policy)",
)


def password_policy_rejection(text: str) -> bool:
    low = str(text or "").lower()
    if "password" not in low and "characters" not in low:
        return False
    return any(re.search(p, low) for p in _REJECTION_PATTERNS)


def _count_before(text: str, keywords) -> int:
    for kw in keywords:
        m = re.search(r"(\d+|one|two|three)\s+(?:\w+\s+){0,2}?" + kw, text)
        if m:
            word = m.group(1)
            return {"one": 1, "two": 2, "three": 3}.get(word) or int(word)
        if kw in text:
            return 1
    return 0


def parse_password_policy(text: str) -> dict:
    """Extract stated password criteria from page/error text."""
    low = str(text or "").lower()
    policy = {"min_length": 12, "max_length": 0, "upper": 1, "lower": 1,
              "digit": 1, "symbol": 1, "allow_symbol": True}
    m = re.search(r"(?:at least|minimum(?: of)?|min\.?)\s*(\d+)\s*(?:characters|chars)?", low)
    if m:
        policy["min_length"] = max(8, int(m.group(1)))
    m = re.search(r"(?:at most|maximum(?: of)?|max\.?|no more than)\s*(\d+)\s*(?:characters|chars)?", low)
    if m:
        policy["max_length"] = int(m.group(1))
    if re.search(r"no special|no symbol|letters and numbers only|alphanumeric only", low):
        policy["symbol"] = 0
        policy["allow_symbol"] = False
    else:
        policy["symbol"] = max(1, _count_before(
            low, (r"special characters?", r"symbols?", r"special")))
    policy["upper"] = max(1, _count_before(low, (r"uppercase", r"upper-case", r"capital")))
    policy["lower"] = max(1, _count_before(low, (r"lowercase", r"lower-case")))
    policy["digit"] = max(1, _count_before(low, (r"digits?", r"numbers?")))
    if policy["max_length"] and policy["min_length"] > policy["max_length"]:
        policy["min_length"] = policy["max_length"]
    return policy


def password_meets_policy(password: str, policy: dict) -> bool:
    pw = str(password or "")
    if len(pw) < policy.get("min_length", 12):
        return False
    if policy.get("max_length") and len(pw) > policy["max_length"]:
        return False
    if sum(c.isupper() for c in pw) < policy.get("upper", 0):
        return False
    if sum(c.islower() for c in pw) < policy.get("lower", 0):
        return False
    if sum(c.isdigit() for c in pw) < policy.get("digit", 0):
        return False
    symbols = sum(not c.isalnum() for c in pw)
    if symbols < policy.get("symbol", 0):
        return False
    if not policy.get("allow_symbol", True) and symbols:
        return False
    return True


_SYMBOL_POOL = "!@#$%^&*_-+="
_AMBIGUOUS = set("lI1O0")


def generate_compliant_password(policy: dict) -> str:
    """Local rule-based generator (secrets module) satisfying the policy.
    Used when no valid Gemini candidate is available, so the run never
    stalls waiting on Gemini."""
    length = max(policy.get("min_length", 12), 16)
    if policy.get("max_length"):
        length = min(length, policy["max_length"])
    pools = {
        "upper": "".join(c for c in string.ascii_uppercase if c not in _AMBIGUOUS),
        "lower": "".join(c for c in string.ascii_lowercase if c not in _AMBIGUOUS),
        "digit": "".join(c for c in string.digits if c not in _AMBIGUOUS),
        "symbol": _SYMBOL_POOL if policy.get("allow_symbol", True) else "",
    }
    chars = []
    for kind in ("upper", "lower", "digit", "symbol"):
        for _ in range(policy.get(kind, 0)):
            if pools[kind]:
                chars.append(secrets.choice(pools[kind]))
    fill_pool = pools["upper"] + pools["lower"] + pools["digit"] + pools["symbol"]
    while len(chars) < length:
        chars.append(secrets.choice(fill_pool))
    chars = chars[:length] if len(chars) > length else chars
    # Shuffle securely (Fisher-Yates with secrets).
    for i in range(len(chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        chars[i], chars[j] = chars[j], chars[i]
    password = "".join(chars)
    if not password_meets_policy(password, policy):  # pragma: no cover
        return generate_compliant_password(policy)
    return password


def gemini_password_prompt(site: str, policy: dict) -> str:
    """Prompt for Gemini web (Auto mode). Contains no email/password."""
    return (
        "Create ONE strong password for a job-portal account on "
        f"{site_key_for(site) or 'the site'} meeting exactly these rules: "
        f"length at least {policy.get('min_length', 12)}"
        + (f" and at most {policy['max_length']}" if policy.get("max_length") else "")
        + f", at least {policy.get('upper', 1)} uppercase, "
        f"{policy.get('lower', 1)} lowercase, {policy.get('digit', 1)} digit(s)"
        + (f", {policy.get('symbol', 1)} special character(s) from {_SYMBOL_POOL}"
           if policy.get("allow_symbol", True) else ", no special characters")
        + ". Reply with only the password on one line, nothing else."
    )


def parse_gemini_password_response(text: str, policy: dict) -> str:
    """Return the Gemini candidate only if it meets the policy."""
    for line in str(text or "").splitlines():
        candidate = line.strip().strip("`'\"")
        if candidate and " " not in candidate and \
                password_meets_policy(candidate, policy):
            return candidate
    return ""


# ── Resolution: stored -> main -> generated+stored -> park ───────────────

def resolve_account_password(site: str, base_dir=None, environ=None,
                             policy_text: str = "",
                             gemini_candidate: str = "",
                             email: str = APPLICATION_EMAIL) -> dict:
    """Decide the password for a portal account.

    Returns {status, password, source, reason} where status is one of
    'stored', 'main', 'generated', 'park'. The password value must never
    be logged by callers.
    """
    stored = lookup_stored_password(site, base_dir, email)
    if stored:
        return {"status": "stored", "password": stored,
                "source": "credentials_file", "reason": ""}
    main = configured_main_password(base_dir, environ)
    policy = parse_password_policy(policy_text) if policy_text else None
    if main and (policy is None or password_meets_policy(main, policy)):
        return {"status": "main", "password": main,
                "source": "configured_main", "reason": ""}
    if policy_text and password_policy_rejection(policy_text):
        # Site criteria rejected the main password (or none configured):
        # Gemini candidate if valid, else local generator; store per-site.
        policy = policy or parse_password_policy(policy_text)
        candidate = parse_gemini_password_response(gemini_candidate, policy) \
            if gemini_candidate else ""
        source = "gemini_generated" if candidate else "local_generated"
        password = candidate or generate_compliant_password(policy)
        store_site_password(site, email, password, base_dir,
                            notes="Generated: site password criteria "
                                  "rejected the main password")
        return {"status": "generated", "password": password,
                "source": source, "reason": ""}
    if main:
        # Policy text present but no rejection and main does not meet the
        # parsed policy: generate compliantly rather than fail signup.
        if policy is not None:
            password = generate_compliant_password(policy)
            store_site_password(site, email, password, base_dir,
                                notes="Generated: main password does not "
                                      "meet stated site criteria")
            return {"status": "generated", "password": password,
                    "source": "local_generated", "reason": ""}
        return {"status": "main", "password": main,
                "source": "configured_main", "reason": ""}
    return {"status": "park", "password": "", "source": "",
            "reason": PARK_REASON_NO_PASSWORD}

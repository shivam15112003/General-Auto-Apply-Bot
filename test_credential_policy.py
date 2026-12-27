#!/usr/bin/env python3
"""Credential-policy fixtures: no submissions, no account creation, no API.
Uses only fake passwords in temp dirs."""
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import credential_policy as cp

FAKE_MAIN = "FakeMain1!pass"
PASS = FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


def main():
    # Policy rejection detection
    check("rejection: too short", cp.password_policy_rejection(
        "Password is too short. Use at least 16 characters."))
    check("rejection: must contain", cp.password_policy_rejection(
        "Password must contain an uppercase letter and a special character."))
    check("rejection: requirements", cp.password_policy_rejection(
        "Your password does not meet the password requirements."))
    check("no rejection: wrong password login", not cp.password_policy_rejection(
        "Incorrect password. Please try again."))
    check("no rejection: unrelated", not cp.password_policy_rejection(
        "Please enter your email address."))

    # Policy parsing + generation meets varied criteria
    cases = [
        "at least 16 characters, one uppercase, one lowercase, one number, "
        "one special character",
        "minimum 20 characters, 2 uppercase, 2 digits, two special characters",
        "at least 10 characters, letters and numbers only, no special characters",
        "at least 12 characters and at most 16 characters, must contain "
        "uppercase, lowercase and a digit",
        "password must be at least 8 characters",
    ]
    for i, text in enumerate(cases):
        policy = cp.parse_password_policy(text)
        pw = cp.generate_compliant_password(policy)
        check(f"generation meets criteria {i+1}", cp.password_meets_policy(pw, policy))
    check("max length respected",
          len(cp.generate_compliant_password(
              cp.parse_password_policy(cases[3]))) <= 16)
    check("no-symbol policy has no symbols",
          all(c.isalnum() for c in cp.generate_compliant_password(
              cp.parse_password_policy(cases[2]))))

    # Gemini candidate validation
    policy = cp.parse_password_policy(cases[0])
    check("gemini candidate accepted when compliant",
          cp.parse_gemini_password_response("`FakeGemini1!passx`", policy)
          == "FakeGemini1!passx")
    check("gemini candidate rejected when non-compliant",
          cp.parse_gemini_password_response("short", policy) == "")
    prompt = cp.gemini_password_prompt("example.com", policy)
    check("gemini prompt has no email/password",
          cp.APPLICATION_EMAIL not in prompt and FAKE_MAIN not in prompt)

    # Masking
    check("mask", cp.mask_secret(FAKE_MAIN) == "***" and cp.mask_secret("") == "")
    check("redact", FAKE_MAIN not in cp.redact_secrets(
        f"using {FAKE_MAIN} now", [FAKE_MAIN]))

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        # No credentials file -> credentials.txt created on store
        check("default path is credentials.txt",
              cp.credentials_file_path(base).name == "credentials.txt")
        path = cp.store_site_password("https://www.example.com/signup",
                                      cp.APPLICATION_EMAIL, "StoredFake1!x", base)
        check("credentials.txt created", path.name == "credentials.txt" and path.is_file())
        check("lookup stored", cp.lookup_stored_password("example.com", base)
              == "StoredFake1!x")
        check("lookup other email misses",
              cp.lookup_stored_password("example.com", base, "other@x.com") == "")
        if os.name == "posix":
            check("restrictive permissions",
                  oct(path.stat().st_mode & 0o777) == "0o600")
        # Append second site, first preserved
        cp.store_site_password("other.example.org", cp.APPLICATION_EMAIL,
                               "SecondFake1!x", base)
        check("append preserves first",
              cp.lookup_stored_password("example.com", base) == "StoredFake1!x"
              and cp.lookup_stored_password("other.example.org", base)
              == "SecondFake1!x")

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        # Existing site_credentials.json wins over creating credentials.txt
        (base / "site_credentials.json").write_text("{}", encoding="utf-8")
        path = cp.store_site_password("portal.example.com",
                                      cp.APPLICATION_EMAIL, "JsonFake1!x", base)
        check("existing json store used", path.name == "site_credentials.json"
              and not (base / "credentials.txt").exists())
        data = json.loads(path.read_text())
        entry = data["portal.example.com"]
        check("json entry has site/email/date",
              entry["email"] == cp.APPLICATION_EMAIL and entry["created_at"])
        check("json lookup", cp.lookup_stored_password(
            "portal.example.com", base) == "JsonFake1!x")

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        (base / "applicant.json").write_text(json.dumps(
            {"profile": {"email": cp.APPLICATION_EMAIL},
             "credentials": {"new_account_password": ""}}), encoding="utf-8")
        # Missing main password -> park, no invention
        result = cp.resolve_account_password("new.example.com", base, environ={})
        check("missing password parks", result["status"] == "park"
              and result["password"] == "" and "AUTO_APPLY_PASSWORD" in result["reason"])
        # Main from env
        result = cp.resolve_account_password(
            "new.example.com", base, environ={"AUTO_APPLY_PASSWORD": FAKE_MAIN})
        check("main from env", result["status"] == "main"
              and result["password"] == FAKE_MAIN)
        # Main from local .env
        (base / ".env").write_text(f"AUTO_APPLY_PASSWORD={FAKE_MAIN}\n",
                                   encoding="utf-8")
        check("main from local .env",
              cp.configured_main_password(base, environ={}) == FAKE_MAIN)
        # Policy rejection -> generated + stored + reused
        result = cp.resolve_account_password(
            "strict.example.com", base, environ={"AUTO_APPLY_PASSWORD": "weak"},
            policy_text="Password is too short. Use at least 20 characters, "
                        "one uppercase, one number, two special characters.")
        check("rejection generates compliant", result["status"] == "generated"
              and cp.password_meets_policy(
                  result["password"],
                  cp.parse_password_policy(
                      "at least 20 characters, one uppercase, one number, "
                      "two special characters")))
        again = cp.resolve_account_password(
            "strict.example.com", base, environ={"AUTO_APPLY_PASSWORD": FAKE_MAIN})
        check("generated reused before main", again["status"] == "stored"
              and again["password"] == result["password"])
        # Gemini candidate path
        result = cp.resolve_account_password(
            "gem.example.com", base, environ={"AUTO_APPLY_PASSWORD": "weak"},
            policy_text="Password must contain at least 16 characters and "
                        "a special character.",
            gemini_candidate="FakeGemini1!passx")
        check("gemini candidate used + stored", result["source"] == "gemini_generated"
              and cp.lookup_stored_password("gem.example.com", base)
              == "FakeGemini1!passx")

    # Zip exclusion verification (build_zip rules)
    import build_zip
    for name in ("credentials.txt", "site_credentials.json",
                 "site_credentials.txt", "site_passwords.docx", ".env",
                 ".env.local", "gemini_api_key.txt", "run.log"):
        check(f"zip excludes {name}",
              not build_zip.included(build_zip.BASE / name))
    check("zip includes credential_policy.py",
          build_zip.included(build_zip.BASE / "credential_policy.py"))
    zip_path = build_zip.BASE / build_zip.OUT.name
    if zip_path.is_file():
        names = zipfile.ZipFile(zip_path).namelist()
        bad = [n for n in names if Path(n).name in build_zip.EXCLUDE_FILES]
        check("built zip has no credential files", not bad)

    print(f"test_credential_policy: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Build the standalone rectified ZIP with explicit, verified exclusions.

Excluded always: venv, browser profiles/runtime, __pycache__, *.log,
apply_report.md (run output, regenerated), credentials/API key files,
discovery run artifacts. Included deliberately: state/ history snapshot
(dedupe + daily cap standalone), applicant.json + base resumes (private).
"""
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT = BASE / "General_Auto_Apply_Bot_Browser_First_RECTIFIED.zip"

EXCLUDE_DIRS = {".venv", ".browser-runtime", "__pycache__", ".git",
                "captcha_debug"}
EXCLUDE_FILES = {
    OUT.name, "General_Auto_Apply_Bot_Browser_First.zip",
    "apply_report.md", "gemini_api_key.txt",
    "site_credentials.json", "site_credentials.txt", "credentials.txt",
    "site_passwords.docx", "gemini_discovered_jobs.json",
    "discovery_prompt_last.txt", ".env",
}
EXCLUDE_SUFFIXES = (".log", ".pyc")


def included(path: Path) -> bool:
    rel = path.relative_to(BASE)
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return False
    if path.name in EXCLUDE_FILES:
        return False
    if path.name.startswith(".env.") and path.name != ".env.example":
        return False
    if path.suffix.lower() in EXCLUDE_SUFFIXES:
        return False
    return path.is_file()


def main():
    files = sorted(p for p in BASE.rglob("*") if included(p))
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, p.relative_to(BASE).as_posix())
    with zipfile.ZipFile(OUT) as z:
        names = z.namelist()
    bad = [n for n in names
           if n.endswith(".log") or ".venv/" in n or ".browser-runtime/" in n
           or "__pycache__" in n or Path(n).name in EXCLUDE_FILES
           or Path(n).name.startswith(".env.") and Path(n).name != ".env.example"]
    print(f"zip: {OUT.name} files={len(names)}")
    print("exclusion violations:", bad or "none")
    for required in ("CHANGELOG.md", "headless_hardening.py",
                     "test_headless_hardening.py", "state/applied_history.json",
                     "state/manual_shelf.json", "test_headed_regressions.py",
                     "deterministic_gate.py", "dry_run_forms.py",
                     "credential_policy.py", "test_credential_policy.py"):
        print(f"  contains {required}:", required in names)
    assert not bad
    assert "state/applied_history.json" in names
    assert "CHANGELOG.md" in names


if __name__ == "__main__":
    main()

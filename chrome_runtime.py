"""User-space Chrome/ChromeDriver discovery (Linux server + Windows laptop).

CDP/JS is the primary browser-automation path. On this Linux server Chrome
for Testing + matching chromedriver live in .browser-runtime/ (no sudo, no
system install). Env overrides win:
  AUTO_APPLY_CHROME_BINARY, AUTO_APPLY_CHROMEDRIVER
OS-level input remains a headed-Windows fallback only (browser_input_policy).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
_RUNTIME = BASE / ".browser-runtime"


def _env_file(name: str) -> str | None:
    raw = os.environ.get(name, "").strip().strip('"')
    if not raw:
        return None
    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{name} does not point to a file: {path}")
    return str(path)


def chrome_binary() -> str | None:
    configured = _env_file("AUTO_APPLY_CHROME_BINARY")
    if configured:
        return configured
    for cand in (_RUNTIME / "chrome-linux64/chrome",
                 _RUNTIME / "chrome-win64/chrome.exe",
                 _RUNTIME / "chrome-mac-arm64/Google Chrome for Testing.app"
                 "/Contents/MacOS/Google Chrome for Testing"):
        if cand.is_file():
            return str(cand)
    return None


def chromedriver_binary() -> str | None:
    configured = _env_file("AUTO_APPLY_CHROMEDRIVER")
    if configured:
        return configured
    for cand in (_RUNTIME / "chromedriver-linux64/chromedriver",
                 _RUNTIME / "chromedriver-win64/chromedriver.exe",
                 _RUNTIME / "chromedriver-mac-arm64/chromedriver"):
        if cand.is_file():
            return str(cand)
    return None


def apply_runtime_options(opts, *, headless: bool = False):
    """Point ChromeOptions at the local binary; Linux/root-safe flags."""
    binary = chrome_binary()
    if binary:
        try:
            opts.binary_location = binary
        except Exception:
            pass
    args = list(getattr(opts, "arguments", []) or [])
    def add(arg):
        if arg not in args:
            opts.add_argument(arg)
            args.append(arg)
    if headless:
        # Portable headless flags (desktop viewport, no timer/renderer
        # throttling) — identical on Windows laptop and Linux server.
        try:
            from headless_hardening import apply_headless_flags
            apply_headless_flags(opts)
        except Exception:
            pass
    if sys.platform != "win32" or headless:
        # Root/container Linux Chrome cannot use the setuid sandbox; CDP/JS
        # automation does not need it. Headed Windows keeps its sandbox.
        add("--no-sandbox")
    add("--disable-dev-shm-usage")
    proxy = os.environ.get("AUTO_APPLY_PROXY_SERVER", "").strip()
    if proxy:
        add(f"--proxy-server={proxy}")
        # Server-only: the egress proxy terminates TLS with a cert Chrome
        # for Testing does not trust, so every ATS page stopped at
        # "Privacy error" (0 fields, dry run 2026-12-09). Only relax cert
        # checks when this explicit proxy env is set; on Shivam's Windows
        # machine (no such env) Chrome keeps full certificate validation.
        add("--ignore-certificate-errors")
    return opts


def chrome_service():
    driver = chromedriver_binary()
    if not driver:
        return None
    from selenium import webdriver
    return webdriver.ChromeService(executable_path=driver)

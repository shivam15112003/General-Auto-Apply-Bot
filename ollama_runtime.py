"""Reliable local Ollama discovery, startup, and readiness checks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib import request as urlrequest
from urllib.parse import urlparse, urlunparse

_START_PROCESS: subprocess.Popen | None = None


def ollama_model_name(model: str | None = None) -> str:
    """Return the single text model used by the root auto-apply runtime."""
    return (
        str(model or "").strip()
        or os.environ.get("OLLAMA_TEXT_MODEL", "").strip()
        or os.environ.get("OLLAMA_MODEL", "").strip()
        or "qwen2.5:7b"
    )


def ollama_client_host(host: str | None = None) -> str:
    raw = (host or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").strip()
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    hostname = parsed.hostname or "127.0.0.1"
    if hostname in ("0.0.0.0", "::", "[::]"):
        hostname = "127.0.0.1"
    port = parsed.port or 11434
    return urlunparse(
        (parsed.scheme or "http", f"{hostname}:{port}", "", "", "", "")
    ).rstrip("/")


def ollama_is_ready(host: str | None = None, timeout: float = 2.0) -> bool:
    try:
        req = urlrequest.Request(f"{ollama_client_host(host)}/api/tags", method="GET")
        with urlrequest.urlopen(req, timeout=max(0.2, float(timeout))) as response:
            return 200 <= int(getattr(response, "status", 200) or 200) < 300
    except Exception:
        return False


def ollama_installed_models(host: str | None = None, timeout: float = 3.0) -> set[str]:
    """Read installed model tags from the running Ollama API."""
    try:
        req = urlrequest.Request(f"{ollama_client_host(host)}/api/tags", method="GET")
        with urlrequest.urlopen(req, timeout=max(0.2, float(timeout))) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception:
        return set()
    found: set[str] = set()
    for item in payload.get("models", []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict):
            continue
        for key in ("name", "model"):
            value = str(item.get(key, "") or "").strip()
            if value:
                found.add(value)
    return found


def ollama_model_is_installed(model: str, host: str | None = None) -> bool:
    wanted = ollama_model_name(model).casefold()
    return wanted in {name.casefold() for name in ollama_installed_models(host)}


def find_ollama_executable() -> str | None:
    candidates = [
        os.environ.get("OLLAMA_EXE", ""),
        shutil.which("ollama") or "",
        str(
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Programs"
            / "Ollama"
            / "ollama.exe"
        ),
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Ollama" / "ollama.exe"),
        str(Path(os.environ.get("ProgramFiles", "")) / "Ollama" / "ollama.exe"),
    ]
    seen: set[str] = set()
    for candidate in candidates:
        candidate = str(candidate or "").strip().strip('"')
        if not candidate:
            continue
        key = os.path.normcase(os.path.abspath(candidate))
        if key in seen:
            continue
        seen.add(key)
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return None


def _startup_log_tail(path: Path, max_chars: int = 1200) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return " ".join(text[-max_chars:].split())
    except Exception:
        return ""


def ensure_ollama_running(
    *,
    host: str | None = None,
    timeout: float | None = None,
    log=print,
    label: str = "ollama",
) -> bool:
    """Start ``ollama serve`` once and wait until its HTTP API is ready."""
    global _START_PROCESS

    client_host = ollama_client_host(host)
    if ollama_is_ready(client_host, timeout=2.0):
        return True

    wait_seconds = float(
        timeout
        if timeout is not None
        else os.environ.get("AUTO_APPLY_OLLAMA_START_TIMEOUT", "45")
    )
    executable = find_ollama_executable()
    if not executable:
        log(
            f"[{label}] Ollama API is unavailable at {client_host} and ollama.exe "
            "was not found. Set OLLAMA_EXE or install Ollama."
        )
        return False

    if _START_PROCESS is not None and _START_PROCESS.poll() is None:
        log(
            f"[{label}] Ollama startup is already in progress; waiting for {client_host}..."
        )
    else:
        log(f"[{label}] API unavailable at {client_host}; starting: {executable} serve")
        log_path = Path(
            os.environ.get("AUTO_APPLY_OLLAMA_START_LOG", "")
            or (Path(__file__).resolve().parent / "ollama_startup.log")
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            stream = open(log_path, "ab", buffering=0)
            try:
                _START_PROCESS = subprocess.Popen(
                    [executable, "serve"],
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    cwd=str(Path(executable).parent),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            finally:
                stream.close()
        except Exception as exc:
            log(f"[{label}] Failed to launch Ollama: {exc}")
            return False

    deadline = time.monotonic() + max(1.0, wait_seconds)
    while time.monotonic() < deadline:
        if ollama_is_ready(client_host, timeout=1.5):
            pid = getattr(_START_PROCESS, "pid", "existing")
            log(f"[{label}] Ollama is ready at {client_host} (pid={pid}).")
            return True
        if _START_PROCESS is not None and _START_PROCESS.poll() is not None:
            break
        time.sleep(0.5)

    log_path = Path(
        os.environ.get("AUTO_APPLY_OLLAMA_START_LOG", "")
        or (Path(__file__).resolve().parent / "ollama_startup.log")
    )
    detail = _startup_log_tail(log_path)
    suffix = f" Last server output: {detail}" if detail else ""
    log(
        f"[{label}] Ollama did not become ready at {client_host} within "
        f"{wait_seconds:.0f}s.{suffix}"
    )
    return False


def ensure_ollama_model(
    model: str | None = None,
    *,
    host: str | None = None,
    timeout: float | None = None,
    log=print,
    label: str = "ollama",
) -> bool:
    """Ensure the configured model exists, pulling it only when missing."""
    wanted = ollama_model_name(model)
    if ollama_model_is_installed(wanted, host):
        log(f"[{label}] Model is installed: {wanted}")
        return True

    auto_pull = str(
        os.environ.get("AUTO_APPLY_OLLAMA_AUTO_PULL", "1")
    ).strip().lower() in ("1", "true", "yes", "on")
    if not auto_pull:
        log(
            f"[{label}] Required model is missing: {wanted}. "
            "AUTO_APPLY_OLLAMA_AUTO_PULL is disabled."
        )
        return False

    executable = find_ollama_executable()
    if not executable:
        log(
            f"[{label}] Cannot install model {wanted}: ollama.exe was not found. "
            "Install Ollama first or set OLLAMA_EXE."
        )
        return False

    pull_timeout = float(
        timeout
        if timeout is not None
        else os.environ.get("AUTO_APPLY_OLLAMA_PULL_TIMEOUT", "1800")
    )
    log(f"[{label}] Model {wanted} is missing; installing with ollama pull...")
    log_path = Path(
        os.environ.get("AUTO_APPLY_OLLAMA_START_LOG", "")
        or (Path(__file__).resolve().parent / "ollama_startup.log")
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(log_path, "ab", buffering=0) as stream:
            result = subprocess.run(
                [executable, "pull", wanted],
                stdin=subprocess.DEVNULL,
                stdout=stream,
                stderr=subprocess.STDOUT,
                cwd=str(Path(executable).parent),
                timeout=max(1.0, pull_timeout),
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except Exception as exc:
        log(f"[{label}] Failed to install model {wanted}: {exc}")
        return False
    if int(getattr(result, "returncode", 1) or 0) != 0:
        log(
            f"[{label}] ollama pull {wanted} exited with code {result.returncode}. "
            f"Log: {log_path}"
        )
        return False
    if not ollama_model_is_installed(wanted, host):
        log(f"[{label}] ollama pull completed but {wanted} is absent from /api/tags.")
        return False
    log(f"[{label}] Model installed successfully: {wanted}")
    return True


def ollama_enabled() -> bool:
    """Master switch for ALL Ollama use (user 2026-09-10).

    Default OFF: no daemon spawn, no 45s waits, no pulls — every caller
    degrades gracefully (vision fallbacks return "", cross-checks
    abstain). Set AUTO_APPLY_USE_OLLAMA=1 to opt back in.
    """
    try:
        return os.environ.get("AUTO_APPLY_USE_OLLAMA", "").strip() == "1"
    except Exception:
        return False


def ensure_ollama_ready(
    model: str | None = None,
    *,
    host: str | None = None,
    startup_timeout: float | None = None,
    pull_timeout: float | None = None,
    log=print,
    label: str = "ollama",
) -> bool:
    """Start the daemon, wait for HTTP readiness, then ensure its model."""
    wanted = ollama_model_name(model)
    if not ensure_ollama_running(
        host=host, timeout=startup_timeout, log=log, label=label
    ):
        return False
    return ensure_ollama_model(
        wanted, host=host, timeout=pull_timeout, log=log, label=label
    )

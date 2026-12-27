"""Pin a chromedriver binary that this machine is still allowed to run.

Windows Application Control (Smart App Control / WDAC) started blocking
freshly downloaded chromedriver binaries with::

    OSError: [WinError 4551] An Application Control policy has blocked this file

The file exists and is readable, so Selenium Manager / undetected-chromedriver
happily download the newest build, then die when they execute it. That made
the headless bot crash-loop at startup (2026-11-09).

This module scans the already-approved chromedriver copies on disk, copies the
best one to a stable local bin directory, pre-patches it for
undetected-chromedriver, and proves it executes before returning it. Callers
pass the path to ``uc.Chrome(driver_executable_path=...)`` or
``webdriver.ChromeService(executable_path=...)``. Auto-download remains the
last resort when nothing verifies.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

_RESOLVED = False
_RESOLVED_PATH: str | None = None


def chromedriver_executes(path: str, timeout: float = 15.0) -> bool:
    """True when *path* can actually be executed on this machine."""
    try:
        result = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def chrome_major_version() -> int | None:
    """Installed Chrome major version from the Application directory names."""
    roots = [
        Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files")
        / "Google"
        / "Chrome"
        / "Application",
        Path(os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)")
        / "Google"
        / "Chrome"
        / "Application",
        Path(os.environ.get("LOCALAPPDATA") or Path.home())
        / "Google"
        / "Chrome"
        / "Application",
    ]
    best: int | None = None
    for root in roots:
        try:
            for child in root.iterdir():
                match = re.fullmatch(r"(\d+)\.\d+\.\d+\.\d+", child.name)
                if not match:
                    continue
                # Chrome keeps chrome.exe beside the version folders and
                # chrome.dll inside them; either proves a real install.
                if not (
                    (child / "chrome.exe").is_file() or (child / "chrome.dll").is_file()
                ):
                    continue
                major = int(match.group(1))
                if best is None or major > best:
                    best = major
        except Exception:
            continue
    return best


def _version_key(path: str) -> tuple[int, ...]:
    try:
        source = Path(path).parent.name or Path(path).stem
        numbers = re.findall(r"\d+", source)
        return tuple(int(n) for n in numbers) if numbers else (0,)
    except Exception:
        return (0,)


def _prepatch(path: str) -> None:
    """Patch the driver here so uc never has to write to a just-executed EXE.

    uc patches a custom ``driver_executable_path`` in place with ``r+b``; if
    Windows still holds the binary from the verification probe, that write
    fails with PermissionError and the launch aborts.
    """
    try:
        from undetected_chromedriver import Patcher
    except Exception:
        return
    try:
        patcher = Patcher(executable_path=path)
        if patcher.is_binary_patched(path):
            return
        for _attempt in range(3):
            try:
                patcher.patch_exe()
                return
            except PermissionError:
                time.sleep(0.8)
    except Exception:
        pass


def _candidates() -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def add(path) -> None:
        try:
            resolved = str(Path(path).resolve())
        except Exception:
            return
        if resolved not in seen and Path(resolved).is_file():
            seen.add(resolved)
            found.append(resolved)

    env_path = os.environ.get("AUTO_APPLY_CHROMEDRIVER")
    if env_path:
        add(env_path)
    for path in (Path.home() / ".cache" / "selenium" / "chromedriver").glob(
        "**/chromedriver.exe"
    ):
        add(path)
    for root in (
        Path(os.environ.get("APPDATA") or Path.home()) / "undetected_chromedriver",
        Path.home() / ".local" / "share" / "undetected_chromedriver",
        Path.home() / ".undetected_chromedriver",
    ):
        for path in root.glob("*.exe"):
            add(path)
    return found


def resolve_standard_chromedriver() -> str | None:
    """Select a runnable Selenium cache entry without modifying the binary."""
    root = Path.home() / ".cache" / "selenium" / "chromedriver"
    major = chrome_major_version()
    candidates = sorted(root.glob("**/chromedriver.exe"), key=_version_key, reverse=True)
    for candidate in candidates:
        if major is not None and _version_key(candidate)[0] != major:
            continue
        if chromedriver_executes(candidate):
            return str(candidate)
    return None


def resolve_working_chromedriver(log=print) -> str | None:
    """Return a chromedriver path that executes here, or None when none does."""
    global _RESOLVED, _RESOLVED_PATH
    if _RESOLVED:
        return _RESOLVED_PATH
    _RESOLVED = True

    major = chrome_major_version()
    candidates = _candidates()

    def sort_key(path: str) -> tuple:
        version = _version_key(path)
        major_ok = 0 if (major and version and version[0] == major) else 1
        return (major_ok, tuple(-n for n in version))

    candidates.sort(key=sort_key)
    bin_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "job_tailor_bin"
    for source in candidates[:10]:
        source_path = Path(source)
        label = (
            source_path.parent.name
            if source_path.name.lower() == "chromedriver.exe"
            else source_path.stem
        )
        target = bin_dir / f"chromedriver-{label}.exe"
        try:
            bin_dir.mkdir(parents=True, exist_ok=True)
            if (
                not target.exists()
                or target.stat().st_size != source_path.stat().st_size
            ):
                shutil.copyfile(source_path, target)
            _prepatch(str(target))
            if chromedriver_executes(str(target)):
                log(
                    f"[driver] Pinned verified chromedriver: {target} (source {source})"
                )
                _RESOLVED_PATH = str(target)
                return _RESOLVED_PATH
            # The copy may be blocked where the original is approved.
            if chromedriver_executes(source):
                log(f"[driver] Pinned approved chromedriver: {source}")
                _RESOLVED_PATH = source
                return _RESOLVED_PATH
            log(f"[driver] chromedriver blocked by policy, skipping: {source}")
        except Exception as exc:
            log(f"[driver] chromedriver candidate failed ({source}): {exc}")
    log(
        "[driver] WARNING: no cached chromedriver verified; falling back to "
        "Selenium Manager download (Application Control may block it)."
    )
    return None


def chrome_service(path: str | None):
    """Selenium service pinned to *path*, or None to keep the default."""
    if not path:
        return None
    try:
        from selenium import webdriver

        return webdriver.ChromeService(executable_path=path)
    except Exception:
        return None

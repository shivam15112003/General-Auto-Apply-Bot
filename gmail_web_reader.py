"""Read employer verification mail from the signed-in Gmail web session.

The application browser profile is signed in to the application mailbox.
Verification codes and links are read from that Gmail web session without
using the separate personal account reserved for the Gemini browser
(user 2026-11-04: "it should be able to paste the verification step as well,
either link or code, from gmail").

That profile can only be open in one Chrome at a time, and the job
controller usually owns it. When it does, this module attaches to that
browser's DevTools endpoint, opens a *background* tab for the Gmail search,
reads the newest matching message, and closes the tab. Only when no signed-in
browser is running does it launch its own headless instance.
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
from application_identity import application_email, application_profile_dir

PROFILE_DIR = application_profile_dir()
SEARCH_ROOT = 'https://mail.google.com/mail/?' + urllib.parse.urlencode({'authuser': application_email()}) + '#search/'

_LOCK = threading.Lock()
_BROWSER: dict = {"proc": None, "port": None, "ws": None}

CODE_PATTERNS = (
    r"(?i)\b(?:security|verification|confirm(?:ation)?|one[- ]time|otp|passcode)"
    r"[^0-9]{0,40}\b([0-9]{4,8})\b",
    r"(?i)\b([0-9]{6})\b",
    r"(?i)\bcode[^A-Z0-9]{0,20}([A-Z0-9]{6,8})\b",
)
LINK_HINTS = (
    "verify",
    "verif",
    "confirm",
    "activat",
    "validate",
    "token",
    "security-code",
    "magic",
)
NON_VERIFICATION_HOSTS = (
    "google.com/maps",
    "mail.google.com",
    "google.com/search",
    "unsubscribe",
    "privacy",
    "twitter.com",
    "x.com/",
    "linkedin.com",
    "facebook.com",
    "instagram.com",
    "youtube.com",
)


def _chrome_path() -> str:
    for candidate in CHROME_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    raise RuntimeError("Chrome executable not found")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get_json(url: str, tries: int = 40):
    last = None
    for _ in range(tries):
        try:
            return json.load(urllib.request.urlopen(url, timeout=2))
        except Exception as exc:  # noqa: BLE001 - startup polling
            last = exc
            time.sleep(0.5)
    raise RuntimeError(f"Chrome debugging endpoint unavailable: {last}")


class _Cdp:
    def __init__(self, ws):
        self.ws = ws
        self._id = 0

    def send(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        self.ws.send(
            json.dumps({"id": self._id, "method": method, "params": params or {}})
        )
        while True:
            message = json.loads(self.ws.recv())
            if message.get("id") == self._id:
                return message

    def eval(self, expression: str):
        out = self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        result = out.get("result", {})
        if result.get("exceptionDetails"):
            return None
        return result.get("result", {}).get("value")

    def goto(self, url: str) -> None:
        self.send("Page.navigate", {"url": url})


def _signed_in_port() -> int | None:
    """DevTools port of an already-running Chrome on the signed-in profile."""
    try:
        import psutil
    except Exception:  # noqa: BLE001 - psutil is optional
        return None
    profile = str(PROFILE_DIR).lower()
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if "chrome" not in name:
                continue
            cmd = proc.info.get("cmdline") or []
        except Exception:  # noqa: BLE001 - process vanished
            continue
        text = " ".join(cmd)
        if profile not in text.lower():
            continue
        match = re.search(r"--remote-debugging-port=(\d+)", text)
        if not match:
            continue
        port = int(match.group(1))
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version", timeout=2
            ).read()
            return port
        except Exception:  # noqa: BLE001 - stale process entry
            continue
    return None


def _open_background_tab(port: int, url: str):
    """Create a background tab in the running browser and return its target."""
    import websocket

    info = json.load(
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5)
    )
    browser = _Cdp(
        websocket.create_connection(info["webSocketDebuggerUrl"], timeout=20)
    )
    created = browser.send("Target.createTarget", {"url": url, "background": True})
    target_id = (created.get("result") or {}).get("targetId")
    if not target_id:
        browser.ws.close()
        raise RuntimeError("could not open a Gmail tab")
    deadline = time.time() + 20
    target = None
    while time.time() < deadline:
        tabs = json.load(
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=5)
        )
        target = next((t for t in tabs if t.get("id") == target_id), None)
        if target and target.get("webSocketDebuggerUrl"):
            break
        time.sleep(0.3)
    if not target:
        browser.send("Target.closeTarget", {"targetId": target_id})
        browser.ws.close()
        raise RuntimeError("Gmail tab did not expose a DevTools endpoint")
    page = _Cdp(websocket.create_connection(target["webSocketDebuggerUrl"], timeout=60))
    return browser, page, target_id


def _start_browser(log=print) -> _Cdp:
    if _BROWSER["ws"] is not None:
        try:
            _BROWSER["ws"].eval("1+1")
            return _BROWSER["ws"]
        except Exception:  # noqa: BLE001 - dead handle
            _close_browser(log)
    port = _free_port()
    log(f"[gmail-web] launching signed-in Gmail browser on port {port}")
    proc = subprocess.Popen(
        [
            _chrome_path(),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-notifications",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={PROFILE_DIR}",
            "--window-size=1280,1400",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _get_json(f"http://127.0.0.1:{port}/json/version")
    tabs = _get_json(f"http://127.0.0.1:{port}/json")
    page = next(t for t in tabs if t.get("type") == "page")
    import websocket

    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=60)
    cdp = _Cdp(ws)
    _BROWSER.update(proc=proc, port=port, ws=cdp)
    return cdp


def _close_browser(log=print) -> None:
    cdp = _BROWSER.get("ws")
    if cdp is not None:
        try:
            cdp.ws.close()
        except Exception:  # noqa: BLE001 - already gone
            pass
    proc = _BROWSER.get("proc")
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:  # noqa: BLE001 - stubborn process
            proc.kill()
    _BROWSER.update(proc=None, port=None, ws=None)


def close() -> None:
    with _LOCK:
        _close_browser(lambda *_: None)


def extract_code(text: str) -> str | None:
    for pattern in CODE_PATTERNS:
        match = re.search(pattern, text or "")
        if match:
            return match.group(1)
    return None


def extract_link(text: str, html: str = "") -> str | None:
    """Pick the verification link, not a footer address or social icon."""
    links = re.findall(r"https?://[^\s\"'<>)\]]+", html or "")
    if not links:
        links = re.findall(r"https?://[^\s\"'<>)\]]+", text or "")
    strong: list[str] = []
    weak: list[str] = []
    for link in links:
        cleaned = link.rstrip(".,;")
        lowered = cleaned.lower()
        if any(host in lowered for host in NON_VERIFICATION_HOSTS):
            continue
        has_token = bool(
            re.search(r"[?&](?:token|code|key|t|auth|verification|confirm)=", lowered)
        )
        if has_token or any(hint in lowered for hint in LINK_HINTS):
            strong.append(cleaned)
        else:
            weak.append(cleaned)
    if strong:
        return strong[0]
    return weak[0] if weak else None


def _search_url(query: str) -> str:
    return SEARCH_ROOT + urllib.parse.quote(query, safe="")


def _wait_for_rows(cdp: _Cdp, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = cdp.eval(
            "(function(){var rows=document.querySelectorAll('tr.zA');"
            "const accounts=Array.from(document.querySelectorAll('a[aria-label*=\"Google Account\"],button[aria-label*=\"Google Account\"]')).map(e=>e.getAttribute('aria-label')||'').join(' ');"
            "return JSON.stringify({rows: rows.length, url: location.href,accounts});})()"
        )
        try:
            data = json.loads(state or "{}")
        except ValueError:
            data = {}
        if data.get("rows"):
            accounts = re.findall(r'[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}', str(data.get('accounts') or ''), re.I)
            if accounts:
                return application_email().casefold() in {email.casefold() for email in accounts}
        time.sleep(1.0)
    return False


VERIFY_WORDS = (
    "verification code",
    "security code",
    "verify",
    "verification",
    "confirm",
    "activat",
    "one-time",
    "one time",
    "otp",
    "passcode",
)
ACK_WORDS = (
    "thank you for your interest",
    "thank you for applying",
    "application received",
    "we received your application",
    "newsletter",
    "job alert",
    "unsubscribe",
)


def _score_row(text: str, company: str = "") -> int:
    lowered = (text or "").lower()
    score = 0
    for word in VERIFY_WORDS:
        if word in lowered:
            score += 3
    if company and company.lower() in lowered:
        score += 2
    for word in ACK_WORDS:
        if word in lowered:
            score -= 5
    return score


def _best_row(cdp: _Cdp, company: str = "") -> int:
    rows = cdp.eval(
        "(function(){var rows=Array.from(document.querySelectorAll('tr.zA')).slice(0,12);"
        "return JSON.stringify(rows.map(function(r,i){"
        "return {i:i, text:(r.innerText||'').replace(/\\s+/g,' ').slice(0,300)};}));})()"
    )
    try:
        parsed = json.loads(rows or "[]")
    except ValueError:
        parsed = []
    if not parsed:
        return 0
    scored = [
        (_score_row(row.get("text", ""), company), row.get("i", 0)) for row in parsed
    ]
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return scored[0][1]


def _read_newest_message(cdp: _Cdp, timeout: float, company: str = "") -> dict | None:
    if not _wait_for_rows(cdp, timeout):
        return None
    index = _best_row(cdp, company)
    clicked = cdp.eval(
        "(function(){var rows=document.querySelectorAll('tr.zA');"
        f"if(!rows[{index}]) return false; rows[{index}].click(); return true;}})()"
    )
    if not clicked:
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = cdp.eval(
            "(function(){var b=document.querySelectorAll('.a3s, .ii.gt');"
            "if(!b.length) return '';"
            "var n=b[b.length-1];"
            "var links=Array.from(n.querySelectorAll('a')).map(a=>a.href).join(' ');"
            "return JSON.stringify({text: (n.innerText||'').slice(0,4000),"
            "links: links.slice(0,3000)});})()"
        )
        try:
            data = json.loads(body or "{}")
        except ValueError:
            data = {}
        if (data.get("text") or "").strip():
            subject = cdp.eval(
                "(function(){var h=document.querySelector('h2.hP');"
                "return h?h.innerText:'';})()"
            )
            return {
                "subject": subject or "",
                "body": data.get("text") or "",
                "links": data.get("links") or "",
            }
        time.sleep(1.0)
    return None


def _result_from(found: dict | None, query: str, log) -> dict | None:
    if not found:
        log(f"[gmail-web] no mail matched {query!r}")
        return None
    text = f"{found['subject']}\n{found['body']}"
    code = extract_code(text)
    link = extract_link(found["body"], found["links"])
    log(
        f"[gmail-web] newest mail {found['subject']!r}: "
        f"code={'yes' if code else 'no'} link={'yes' if link else 'no'}"
    )
    return {
        "subject": found["subject"],
        "body": found["body"],
        "code": code,
        "link": link,
    }


def read_latest_verification(
    query: str, *, timeout: float = 45.0, log=print, company: str = ""
) -> dict | None:
    """Return the newest matching mail as {subject, body, code, link}."""
    with _LOCK:
        port = _signed_in_port()
        if port is not None:
            try:
                browser, page, target_id = _open_background_tab(
                    port, _search_url(query)
                )
            except Exception as exc:  # noqa: BLE001 - fall back to own browser
                log(f"[gmail-web] could not reuse the signed-in browser: {exc}")
            else:
                try:
                    found = _read_newest_message(page, timeout, company)
                    return _result_from(found, query, log)
                finally:
                    try:
                        browser.send("Target.closeTarget", {"targetId": target_id})
                    except Exception:  # noqa: BLE001 - tab already closed
                        pass
                    page.ws.close()
                    browser.ws.close()
        cdp = _start_browser(log)
        cdp.goto(_search_url(query))
        found = _read_newest_message(cdp, timeout, company)
        return _result_from(found, query, log)


def _main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("query")
    parser.add_argument("--timeout", type=float, default=45.0)
    args = parser.parse_args()
    try:
        result = read_latest_verification(args.query, timeout=args.timeout)
    finally:
        close()
    print(json.dumps(result, indent=2)[:4000])
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(_main())

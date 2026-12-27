"""
MCP Driver — connects to MCP servers for browser automation.

Supports two backends:
  1. MCPDriver — Playwright MCP server (HTTP transport, --port flag)
  2. SeleniumMCPDriver — Selenium MCP server (@gaforov/selenium-mcp, stdio transport)

Both expose the same interface: snapshot(), click(ref), type_text(ref, text),
navigate(url), execute_actions(), stop().

Usage (Selenium MCP):
    driver = SeleniumMCPDriver()
    driver.start()
    snap = driver.snapshot()          # eN refs from capture_page
    driver.click("e6")
    driver.type_text("e1", "John Doe")
    driver.stop()
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("mcp_driver")


def _jsonrpc(method: str, params: dict | None = None, req_id: int = 1) -> dict:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


class MCPClient:
    """JSON-RPC client for Playwright MCP server over HTTP."""

    def __init__(self, endpoint: str = "http://localhost:3099"):
        self.endpoint = endpoint.rstrip("/")
        self._req_id = 0
        self._session_id: str | None = None
        self._initialized = False

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _post(self, body: dict, timeout: float = 120.0) -> dict | None:
        data = json.dumps(body).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-03-26",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id

        req = urllib.request.Request(
            self.endpoint, data=data, headers=headers, method="POST"
        )
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            body_text = ""
            try:
                body_text = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                pass
            log.error("MCP HTTP %d: %s", exc.code, body_text)
            return None
        except Exception as exc:
            log.error("MCP request failed: %s", exc)
            return None

        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            self._session_id = sid

        ct = resp.headers.get("Content-Type", "application/json")
        raw = resp.read().decode("utf-8", errors="replace")

        if "text/event-stream" in ct:
            return self._parse_sse(raw)
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            if raw.strip():
                log.warning("MCP non-JSON: %s", raw[:200])
            return None

    def _parse_sse(self, raw: str) -> dict | None:
        result = None
        for line in raw.split("\n"):
            line = line.strip()
            if line.startswith("data:"):
                data_str = line[5:].strip()
                if not data_str:
                    continue
                try:
                    obj = json.loads(data_str)
                    if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                        result = obj
                except (json.JSONDecodeError, ValueError):
                    pass
        return result

    def initialize(self) -> bool:
        if self._initialized:
            return True
        resp = self._post(
            _jsonrpc(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "mcp-driver", "version": "1.0.0"},
                },
            ),
            timeout=30.0,
        )
        if resp is None or "error" in resp:
            log.error("MCP init failed: %s", resp)
            return False
        self._post(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout=5.0
        )
        self._initialized = True
        info = resp.get("result", {}).get("serverInfo", {})
        log.info("MCP ready: %s", info)
        return True

    def reset(self):
        """Reset session state for fresh re-initialization."""
        self._session_id = None
        self._initialized = False

    def call_tool(
        self,
        name: str,
        arguments: dict | None = None,
        timeout: float = 120.0,
        max_retries: int = 2,
    ) -> str:
        """Call an MCP tool with auto-retry on session errors."""
        for attempt in range(max_retries + 1):
            if not self._initialized:
                if not self.initialize():
                    log.warning(
                        "[MCP] init failed attempt %d/%d", attempt + 1, max_retries + 1
                    )
                    if attempt < max_retries:
                        time.sleep(2)
                    continue

            resp = self._post(
                _jsonrpc(
                    "tools/call",
                    {
                        "name": name,
                        "arguments": arguments or {},
                    },
                    req_id=self._next_id(),
                ),
                timeout=timeout,
            )

            if resp is not None:
                if "error" in resp:
                    err = resp["error"]
                    # Session lost — reinitialize once
                    if (
                        "not initialized" in str(err).lower()
                        or "session" in str(err).lower()
                    ):
                        log.warning(
                            "[MCP] session lost on %s (attempt %d), reinitializing",
                            name,
                            attempt + 1,
                        )
                        self.reset()
                        time.sleep(1)
                        continue
                    return f"[MCP] Error {name}: {err.get('message', err)}"
                # Success — extract text content
                result = resp.get("result", {})
                contents = result.get("content", [])
                texts = []
                for c in contents:
                    if isinstance(c, dict) and c.get("type") == "text":
                        texts.append(c.get("text", ""))
                return "\n".join(texts) if texts else json.dumps(result)

            # None response — HTTP error or server crash
            log.warning(
                "[MCP] no response from %s (attempt %d/%d)",
                name,
                attempt + 1,
                max_retries + 1,
            )
            if attempt < max_retries:
                self.reset()
                time.sleep(2)
                continue
            return f"[MCP] No response from {name}"

        return f"[MCP] {name} failed after {max_retries + 1} attempts"

    def list_tools(self) -> list[dict]:
        if not self._initialized:
            self.initialize()
        resp = self._post(
            _jsonrpc("tools/list", {}, req_id=self._next_id()), timeout=15.0
        )
        if resp and "result" in resp:
            return resp["result"].get("tools", [])
        return []


class StdioMCPClient:
    """JSON-RPC client for MCP servers using stdio (stdin/stdout) transport.

    Used by @gaforov/selenium-mcp which doesn't expose HTTP — it communicates
    purely via stdin/stdout JSON-RPC messages (newline-delimited).
    """

    def __init__(self):
        self._req_id = 0
        self._initialized = False
        self._process: subprocess.Popen | None = None
        self._pending: dict[int, dict] = {}  # id → response
        self._lock = threading.Lock()
        self._reader_thread: threading.Thread | None = None
        self._running = False
        self._tools: list[dict] = []

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def start_process(self, cmd: list[str], timeout: float = 30.0) -> bool:
        """Launch the MCP server subprocess and start reading stdout."""
        log.info("Starting stdio MCP: %s", " ".join(cmd))
        try:
            self._process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as exc:
            log.error("Failed to launch stdio MCP: %s", exc)
            return False

        self._running = True
        self._reader_thread = threading.Thread(
            target=self._read_loop, daemon=True, name="mcp-stdio-reader"
        )
        self._reader_thread.start()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                log.error("Stdio MCP exited during startup")
                self._running = False
                return False
            time.sleep(0.5)
            try:
                if self.initialize():
                    return True
            except Exception:
                continue

        log.error("Stdio MCP did not become ready in %.0fs", timeout)
        self.stop_process()
        return False

    def _read_loop(self):
        """Background thread: reads JSON-RPC messages from stdout."""
        while self._running and self._process and self._process.stdout:
            try:
                line = self._process.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.debug("Non-JSON from MCP stdout: %s", line[:100])
                    continue

                if "id" in msg and msg["id"] is not None:
                    mid = msg["id"]
                    with self._lock:
                        self._pending[mid] = msg
                elif "method" in msg:
                    log.debug("MCP notification: %s", msg.get("method"))
            except Exception as exc:
                if self._running:
                    log.debug("Read loop error: %s", exc)
                break

    def _send(self, msg: dict) -> bool:
        """Write a JSON-RPC message to stdin."""
        if not self._process or not self._process.stdin:
            return False
        try:
            line = json.dumps(msg) + "\n"
            self._process.stdin.write(line)
            self._process.stdin.flush()
            return True
        except Exception as exc:
            log.error("Stdio write failed: %s", exc)
            return False

    def _send_and_wait(
        self, msg: dict, timeout: float = 60.0, is_notification: bool = False
    ) -> dict | None:
        """Send a message and wait for the response (by matching id)."""
        if is_notification:
            self._send(msg)
            return None

        req_id = msg.get("id")
        if req_id is None:
            return None

        with self._lock:
            self._pending.pop(req_id, None)

        if not self._send(msg):
            return None

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if req_id in self._pending:
                    return self._pending.pop(req_id)
            time.sleep(0.05)

        log.warning("Stdio MCP timeout waiting for response id=%d", req_id)
        return None

    def initialize(self) -> bool:
        if self._initialized:
            return True
        resp = self._send_and_wait(
            _jsonrpc(
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "mcp-stdio-driver", "version": "1.0.0"},
                },
            ),
            timeout=30.0,
        )
        if resp is None or "error" in resp:
            log.error("Stdio MCP init failed: %s", resp)
            return False

        self._send_and_wait(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            is_notification=True,
        )
        self._initialized = True
        info = resp.get("result", {}).get("serverInfo", {})
        log.info("Stdio MCP ready: %s", info)
        return True

    def call_tool(
        self,
        name: str,
        arguments: dict | None = None,
        timeout: float = 120.0,
        max_retries: int = 2,
    ) -> dict:
        """Call an MCP tool. Returns {"text": str, "structured": dict|None}."""
        for attempt in range(max_retries + 1):
            if not self._initialized:
                if not self.initialize():
                    if attempt < max_retries:
                        time.sleep(2)
                    continue

            resp = self._send_and_wait(
                _jsonrpc(
                    "tools/call",
                    {"name": name, "arguments": arguments or {}},
                    req_id=self._next_id(),
                ),
                timeout=timeout,
            )

            if resp is not None:
                if "error" in resp:
                    err = resp["error"]
                    if (
                        "not initialized" in str(err).lower()
                        or "session" in str(err).lower()
                    ):
                        log.warning(
                            "[StdioMCP] session lost on %s, reinitializing", name
                        )
                        self._initialized = False
                        time.sleep(1)
                        continue
                    return {
                        "text": f"[StdioMCP] Error {name}: {err.get('message', err)}",
                        "structured": None,
                    }
                result = resp.get("result", {})
                contents = result.get("content", [])
                texts = []
                for c in contents:
                    if isinstance(c, dict) and c.get("type") == "text":
                        texts.append(c.get("text", ""))
                text = "\n".join(texts) if texts else json.dumps(result)
                structured = result.get("structuredContent")
                return {"text": text, "structured": structured}

            log.warning(
                "[StdioMCP] no response from %s (attempt %d/%d)",
                name,
                attempt + 1,
                max_retries + 1,
            )
            if attempt < max_retries:
                self._initialized = False
                time.sleep(2)
                continue
            return {"text": f"[StdioMCP] No response from {name}", "structured": None}

        return {
            "text": f"[StdioMCP] {name} failed after {max_retries + 1} attempts",
            "structured": None,
        }

    def list_tools(self) -> list[dict]:
        if not self._initialized:
            self.initialize()
        resp = self._send_and_wait(
            _jsonrpc("tools/list", {}, req_id=self._next_id()), timeout=15.0
        )
        if resp and "result" in resp:
            self._tools = resp["result"].get("tools", [])
            return self._tools
        return []

    def stop_process(self):
        """Stop the MCP server subprocess."""
        self._running = False
        if self._process:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except Exception:
                try:
                    self._process.kill()
                except Exception:
                    pass
            self._process = None
        if self._reader_thread and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=3)
        self._initialized = False


class MCPDriver:
    """High-level driver wrapping Playwright MCP tools."""

    def __init__(
        self,
        port: int = 3099,
        headless: bool = False,
        browser: str = "chromium",
        cdp_endpoint: str = "",
    ):
        self.port = port
        self.headless = headless
        self.browser = browser
        self.cdp_endpoint = cdp_endpoint
        self._process: subprocess.Popen | None = None
        self._client: MCPClient | None = None
        self._tools: list[dict] = []

    def start(self) -> bool:
        npx = "npx.cmd" if sys.platform == "win32" else "npx"
        cmd = [npx, "@playwright/mcp", "--port", str(self.port)]

        if self.cdp_endpoint:
            cmd.extend(["--cdp-endpoint", self.cdp_endpoint])
            log.info(
                "Connecting MCP to existing browser via CDP: %s", self.cdp_endpoint
            )
        else:
            cmd.extend(["--browser", self.browser])
            if self.headless:
                cmd.append("--headless")

        log.info("Starting MCP: %s", " ".join(cmd))
        try:
            self._process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except Exception as exc:
            log.error("Failed to launch: %s", exc)
            return False

        self._client = MCPClient(f"http://localhost:{self.port}")
        for _ in range(30):
            time.sleep(1.0)
            if self._process.poll() is not None:
                log.error("MCP exited immediately")
                return False
            try:
                if self._client.initialize():
                    self._tools = self._client.list_tools()
                    log.info("Tools: %s", [t.get("name") for t in self._tools])
                    return True
            except Exception:
                continue
        log.error("MCP did not become ready in 30s")
        self.stop()
        return False

    def stop(self):
        if self._process:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except Exception:
                try:
                    self._process.kill()
                except Exception:
                    pass
            self._process = None
        self._client = None

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _call(self, tool: str, args: dict | None = None, timeout: float = 60.0) -> str:
        if not self._client:
            return "[MCP] Not connected"
        return self._client.call_tool(tool, args, timeout=timeout)

    def snapshot(self, depth: int = 0) -> str:
        return self._call("browser_snapshot", {})

    def click(self, target: str, element: str = "") -> str:
        args: dict[str, Any] = {"element": element or target, "ref": target}
        if not target.startswith("e") or not target[1:].isdigit():
            args["element"] = target
            args["ref"] = target
        return self._call("browser_click", args)

    def type_text(self, target: str, text: str, submit: bool = False) -> str:
        args: dict[str, Any] = {
            "element": target,
            "ref": target,
            "text": text,
        }
        if submit:
            args["submit"] = True
        return self._call("browser_type", args)

    def select_option(self, target: str, values: list[str]) -> str:
        return self._call(
            "browser_select_option",
            {"element": target, "ref": target, "values": values},
        )

    def press_key(self, key: str) -> str:
        return self._call("browser_press_key", {"key": key})

    def navigate(self, url: str) -> str:
        return self._call("browser_navigate", {"url": url})

    def switch_to_tab(self, index: int) -> str:
        return self._call("browser_tabs", {"action": "select", "index": index})

    def switch_to_tab_by_url(self, url: str) -> tuple[int | None, str]:
        result = self._call("browser_tabs", {"action": "list"})
        if not result or "[" not in result:
            return None, result
        try:
            tabs = json.loads(result)
            if not isinstance(tabs, list):
                return None, result
            for i, tab in enumerate(tabs):
                tab_url = tab.get("url", tab.get("pageUrl", ""))
                if url in tab_url or tab_url in url:
                    self.switch_to_tab(i)
                    time.sleep(1)
                    return i, f"switched to tab {i}: {tab_url}"
            if tabs:
                last_idx = len(tabs) - 1
                self.switch_to_tab(last_idx)
                time.sleep(1)
                return last_idx, f"switched to last tab {last_idx}"
        except (json.JSONDecodeError, TypeError):
            pass
        return None, result

    def navigate_back(self) -> str:
        return self._call("browser_navigate_back")

    def find(self, text: str = "", regex: str = "") -> str:
        return self._call("browser_find", {"text": text, "regex": regex})

    def wait_for(self, text: str = "", time_s: float = 0) -> str:
        return self._call(
            "browser_wait_for",
            {"text": text, "time": time_s},
        )

    def evaluate(self, function: str, target: str = "") -> str:
        return self._call(
            "browser_evaluate",
            {"function": function, "target": target},
        )

    def hover(self, target: str) -> str:
        return self._call(
            "browser_hover",
            {"element": target, "ref": target},
        )

    def fill_form(self, fields: list[dict]) -> str:
        return self._call("browser_fill_form", {"fields": fields})

    def scroll(self, direction: str = "down") -> str:
        key = "ArrowDown" if direction == "down" else "ArrowUp"
        return self.press_key(key)

    def take_screenshot(self, filename: str = "", full_page: bool = False) -> str:
        args: dict[str, Any] = {}
        if filename:
            args["filename"] = filename
        if full_page:
            args["fullPage"] = full_page
        return self._call("browser_take_screenshot", args)

    def upload_file(self, paths: list[str]) -> str:
        return self._call("browser_file_upload", {"paths": paths})

    def tabs(self, action: str = "list", index: int = 0, url: str = "") -> str:
        args: dict[str, Any] = {"action": action}
        if index:
            args["index"] = index
        if url:
            args["url"] = url
        return self._call("browser_tabs", args)

    def execute_actions(
        self, actions: list[tuple[str, str, str]], log_fn=print
    ) -> tuple[list[str], list[str]]:
        """Execute (verb, ref, value) actions via MCP."""
        done: list[str] = []
        rej: list[str] = []
        for verb, ref, value in actions:
            try:
                if verb in ("DONE", "STOP"):
                    done.append("STOP")
                    break
                if verb == "STUCK":
                    done.append("STUCK")
                    break
                if verb == "SCROLL":
                    self.scroll(value.lower() if value else "down")
                    done.append(f"SCROLL {value} OK")
                    continue
                if verb == "PRESS":
                    self.press_key(value or "Enter")
                    done.append(f"PRESS {value} OK")
                    continue
                if verb in ("NAVIGATE", "OPEN_TAB"):
                    self.navigate(value or ref)
                    done.append("NAVIGATE OK")
                    continue
                if verb == "SWITCH_TAB":
                    try:
                        idx = int(ref) - 1
                        self.switch_to_tab(idx)
                        done.append(f"SWITCH_TAB {ref} OK")
                    except Exception as exc:
                        rej.append(f"SWITCH_TAB {ref}: {exc}")
                    continue
                if not ref:
                    rej.append(f"{verb}: no ref")
                    continue

                if verb == "TYPE":
                    self.type_text(ref, value)
                    done.append(f'{verb} {ref} "{value[:30]}" OK')
                elif verb == "CLICK":
                    self.click(ref)
                    done.append(f"CLICK {ref} OK")
                elif verb == "SELECT":
                    vals = [v.strip() for v in value.split(",") if v.strip()]
                    self.select_option(ref, vals)
                    done.append(f'SELECT {ref} "{value[:30]}" OK')
                elif verb == "CHECK":
                    self.evaluate(
                        "(el) => { el.checked = true; el.dispatchEvent(new Event('change',{bubbles:true})); }",
                        target=ref,
                    )
                    done.append(f"CHECK {ref} OK")
                elif verb == "UPLOAD" and os.path.isfile(value):
                    self.upload_file([value])
                    done.append(f"UPLOAD {ref} OK")
                elif verb == "HOVER":
                    self.hover(ref)
                    done.append(f"HOVER {ref} OK")
                else:
                    rej.append(f"{verb} {ref}: unknown or missing value")
            except Exception as exc:
                rej.append(f"{verb} {ref}: {exc}")
                log_fn(f"  ERROR {verb} {ref}: {exc}")
        return done, rej


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    d = MCPDriver(port=3099, headless=False)
    if d.start():
        print("\n=== Connected ===")
        r = d.navigate("https://example.com")
        print(f"Navigate: {r[:200]}")
        time.sleep(2)
        snap = d.snapshot()
        print(f"\nSnapshot:\n{snap[:3000]}")
        d.stop()
        print("\n=== Done ===")
    else:
        print("FAILED")


class SeleniumMCPDriver:
    """MCP driver backed by @playwright/mcp (stdio transport).

    Uses the Playwright MCP server for ALL browser automation — LinkedIn
    login, job scraping, AND external apply form filling.  One browser,
    one profile, one session.

    Playwright MCP tools (same as OpenCode uses):
      browser_snapshot, browser_click, browser_type, browser_fill_form,
      browser_navigate, browser_navigate_back, browser_evaluate,
      browser_tabs, browser_press_key, browser_select_option,
      browser_hover, browser_wait_for, browser_find,
      browser_take_screenshot, browser_file_upload, browser_handle_dialog,
      browser_check, browser_uncheck, browser_reload, browser_resize,
      browser_console_messages, browser_network_requests,
      browser_cookie_list, browser_cookie_set, browser_cookie_delete,
      browser_localstorage_list, browser_localstorage_get,
      browser_localstorage_set, browser_localstorage_delete,
      browser_run_code_unsafe, browser_pdf_save, browser_close.

    snapshot() returns YAML accessibility tree text with eN refs — no
    thresholds, no retries, no node parsing.  Gemini reads the refs.
    """

    def __init__(self, headless: bool = False):
        self.headless = headless
        self._client: StdioMCPClient | None = None
        self._tools: list[dict] = []
        self._resume_path: str = ""  # set by external_apply for file drop
        self._upload_paths: dict[str, str] = {}
        self._last_snapshot: str = ""  # cached for file input detection
        self._upload_context: str = ""
        self._uploaded_files: set[str] = set()
        self._completed_value_actions: set[tuple[str, str, str]] = set()
        self._browser_hwnd: int = 0
        self._user_data_dir: str = ""
        self._active_application_tab_index: int | None = None

    def start(self, browser_args: list[str] | None = None) -> bool:
        """Start the Playwright MCP server.

        Args:
            browser_args: Extra Chrome args (e.g. ["--user-data-dir=..."]).
                          When None, a default profile dir is used.
        """
        npx = "npx.cmd" if sys.platform == "win32" else "npx"
        mcp_package = (
            os.environ.get(
                "AUTO_APPLY_PLAYWRIGHT_MCP_PACKAGE", "@playwright/mcp@0.0.80"
            ).strip()
            or "@playwright/mcp@0.0.80"
        )
        if not re.fullmatch(r"@playwright/mcp@[A-Za-z0-9._-]+", mcp_package):
            log.warning(
                "Ignoring invalid AUTO_APPLY_PLAYWRIGHT_MCP_PACKAGE=%r",
                mcp_package,
            )
            mcp_package = "@playwright/mcp@0.0.80"
        cmd = [
            npx,
            "-y",
            mcp_package,
            "--browser",
            "chrome",
            "--no-sandbox",
            "--snapshot-boxes",
        ]
        if self.headless:
            cmd.append("--headless")
        if browser_args:
            # Extract --user-data-dir from browser_args if present
            for arg in browser_args:
                if arg.startswith("--user-data-dir="):
                    self._user_data_dir = arg.split("=", 1)[1]
                    self._disable_password_manager_prompts(self._user_data_dir)
                    cmd.extend(["--user-data-dir", self._user_data_dir])
                else:
                    cmd.append(arg)

        self._client = StdioMCPClient()
        if not self._client.start_process(cmd, timeout=60.0):
            log.error("Playwright MCP failed to start")
            self._client = None
            return False

        self._tools = self._client.list_tools()
        log.info(
            "Playwright MCP tools: %s",
            [t.get("name") for t in self._tools],
        )
        return True

    @staticmethod
    def _disable_password_manager_prompts(user_data_dir: str) -> None:
        """Disable Chrome-owned save/update-password bubbles for MCP runs."""
        root = Path(str(user_data_dir or "")).expanduser()
        if not str(user_data_dir or "").strip():
            return
        if not root.exists():
            return
        preferences = root / "Default" / "Preferences"
        try:
            preferences.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {}
            if preferences.exists():
                raw = preferences.read_text(encoding="utf-8", errors="replace")
                loaded = json.loads(raw) if raw.strip() else {}
                if isinstance(loaded, dict):
                    data = loaded
            data["credentials_enable_service"] = False
            profile = data.setdefault("profile", {})
            if not isinstance(profile, dict):
                profile = {}
                data["profile"] = profile
            profile["password_manager_enabled"] = False
            profile["password_manager_leak_detection"] = False
            temp_path = preferences.with_suffix(".tmp")
            temp_path.write_text(
                json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(temp_path, preferences)
        except Exception as exc:
            log.warning("Could not disable Chrome password prompts: %s", exc)

    def import_live_session(
        self, selenium_driver, target_url: str, log_fn=print
    ) -> dict[str, Any]:
        """Import the live signed-in Selenium origin into MCP atomically.

        The old flow navigated first, got redirected to a login page, injected
        state, and then reloaded that login URL.  Here cookies and web storage
        are installed inside the Playwright context and the exact target URL is
        visited again before Gemini is allowed to inspect the page.
        """
        target_url = str(target_url or "").strip()
        parsed = urlparse(target_url)
        if not target_url or not parsed.scheme or not parsed.netloc:
            raise ValueError(f"invalid MCP session target URL: {target_url!r}")

        raw_cookies = list(selenium_driver.get_cookies() or [])
        cookies: list[dict[str, Any]] = []
        for item in raw_cookies:
            name = str(item.get("name", ""))
            value = str(item.get("value", ""))
            if not name:
                continue
            cookie: dict[str, Any] = {
                "name": name,
                "value": value,
                "domain": str(item.get("domain") or parsed.hostname or ""),
                "path": str(item.get("path") or "/"),
                "httpOnly": bool(item.get("httpOnly", False)),
                "secure": bool(item.get("secure", False)),
            }
            same_site = str(item.get("sameSite") or "").title()
            if same_site in ("Strict", "Lax", "None"):
                cookie["sameSite"] = same_site
            expiry = item.get("expiry")
            if isinstance(expiry, (int, float)) and expiry > 0:
                cookie["expires"] = float(expiry)
            cookies.append(cookie)

        def _read_storage(which: str) -> dict[str, str]:
            try:
                raw = selenium_driver.execute_script(
                    "return JSON.stringify(Object.fromEntries("
                    f"Object.entries({which}).filter(([k,v]) => "
                    "v != null && String(v).length < 50000)))"
                )
                data = json.loads(raw or "{}")
                if isinstance(data, dict):
                    return {str(k): str(v) for k, v in data.items()}
            except Exception:
                pass
            return {}

        local_data = _read_storage("localStorage")
        session_data = _read_storage("sessionStorage")
        payload = json.dumps(
            {
                "target": target_url,
                "cookies": cookies,
                "local": local_data,
                "session": session_data,
            }
        )
        code = rf"""async (page) => {{
            const state = {payload};
            const context = page.context();
            if (state.cookies.length) await context.addCookies(state.cookies);
            await page.goto(state.target, {{waitUntil: 'domcontentloaded', timeout: 30000}});
            await page.evaluate((storage) => {{
                for (const [k, v] of Object.entries(storage.local)) localStorage.setItem(k, v);
                for (const [k, v] of Object.entries(storage.session)) sessionStorage.setItem(k, v);
            }}, {{local: state.local, session: state.session}});
            await page.goto(state.target, {{waitUntil: 'domcontentloaded', timeout: 30000}});
            return {{url: page.url(), cookies: state.cookies.length,
                     localStorage: Object.keys(state.local).length,
                     sessionStorage: Object.keys(state.session).length}};
        }}"""
        response = self.run_code(code, timeout=75.0)
        self._require_tool_success(response, "browser_run_code_unsafe session import")
        result = {
            "cookies": len(cookies),
            "localStorage": len(local_data),
            "sessionStorage": len(session_data),
            "response": response,
        }
        log_fn(
            "[mcp] imported live signed-in session atomically: "
            f"{result['cookies']} cookies, {result['localStorage']} localStorage, "
            f"{result['sessionStorage']} sessionStorage"
        )
        return result

    @staticmethod
    def physical_work_area() -> tuple[int, int]:
        """Return the primary Windows work area in physical screen pixels.

        Browser JavaScript reports CSS pixels, so at 125% scaling a 1920-wide
        display appears as 1536 and only 768 pixels were allocated to MCP.
        ImageGrab reports the real framebuffer size; the taskbar rectangle
        trims the usable height.
        """
        from browser_input_policy import browser_scoped_only
        if browser_scoped_only() or sys.platform != "win32":
            return (0, 0)
        try:
            import ctypes
            from ctypes import wintypes
            from PIL import ImageGrab

            screen_w, screen_h = ImageGrab.grab(all_screens=False).size
            user32 = ctypes.windll.user32
            taskbar = user32.FindWindowW("Shell_TrayWnd", None)
            if taskbar:
                rect = wintypes.RECT()
                if user32.GetWindowRect(taskbar, ctypes.byref(rect)):
                    task_w = max(0, rect.right - rect.left)
                    task_h = max(0, rect.bottom - rect.top)
                    # GetWindowRect can be DPI-virtualized (1536x864) while
                    # ImageGrab is physical (1920x1080). Scale taskbar bounds
                    # into the framebuffer coordinate space before trimming.
                    rect_right = max(1, int(rect.right))
                    rect_bottom = max(1, int(rect.bottom))
                    scale_x = screen_w / rect_right
                    scale_y = screen_h / rect_bottom
                    task_top = int(round(rect.top * scale_y))
                    task_left = int(round(rect.left * scale_x))
                    if task_w >= screen_w // 2 and rect.top >= screen_h // 2:
                        screen_h = min(screen_h, task_top)
                    elif task_h >= screen_h // 2 and rect.left >= screen_w // 2:
                        screen_w = min(screen_w, task_left)
            return int(screen_w), int(screen_h)
        except Exception:
            return (0, 0)

    def prefill_profile_fields(self, profile_dict: dict, log_fn=print) -> int:
        """Fill empty, visible application inputs inside the MCP browser.

        This is the Playwright equivalent of the old Selenium deterministic
        prefill.  The caller must first verify that no auth modal is active.
        """
        raw = profile_dict if isinstance(profile_dict, dict) else {}
        profile = raw.get("profile") if isinstance(raw.get("profile"), dict) else raw
        work_auth = (
            raw.get("work_authorization")
            if isinstance(raw.get("work_authorization"), dict)
            else {}
        )
        compliance = (
            raw.get("compliance") if isinstance(raw.get("compliance"), dict) else {}
        )
        preferences = (
            raw.get("preferences") if isinstance(raw.get("preferences"), dict) else {}
        )
        values = {
            "first_name": profile.get("first_name") or "",
            "last_name": profile.get("last_name") or "",
            "full_name": profile.get("name") or "",
            "email": profile.get("email") or profile.get("secondary_email") or "",
            "phone": profile.get("phone") or "",
            "address": profile.get("address_line_1") or "",
            "city": profile.get("city") or "",
            "state": profile.get("state") or "",
            "zip": profile.get("zip_code") or "",
            "country": profile.get("country") or "",
            "location": profile.get("current_location") or "",
            "linkedin": profile.get("linkedin_url") or "",
            "github": profile.get("github_url") or "",
            "portfolio": profile.get("portfolio_url") or "",
            "school": profile.get("current_university") or "",
            "degree": profile.get("current_degree") or "",
            "degree_level": profile.get("degree_level") or "",
            "graduation_month": profile.get("graduation_month") or "",
            "graduation_year": profile.get("graduation_year") or "",
            "gpa": profile.get("gpa") or "",
            "visa_status": profile.get("visa_status")
            or work_auth.get("visa_status")
            or "",
        }
        values = {
            key: str(value).strip()
            for key, value in values.items()
            if str(value).strip()
        }
        if not values:
            return 0
        control_answers = {
            "authorized": bool(
                work_auth.get("internship_authorized_in_us")
                or work_auth.get("full_time_immediate_authorization")
            ),
            "sponsorship": bool(work_auth.get("future_sponsorship_required")),
            "us_person": bool(compliance.get("us_person")),
            "relocation": str(preferences.get("relocation") or "").strip().lower()
            not in ("", "no", "false", "not willing", "not willing to relocate"),
            "security_clearance": str(compliance.get("security_clearance") or ""),
        }
        payload = json.dumps(values)
        control_payload = json.dumps(control_answers)
        code = rf"""async (page) => {{
          const v = {payload};
          const a = {control_payload};
          const rules = [
            [/\\bfirst[ _-]*name\\b|given[ _-]*name/, 'first_name'],
            [/\\blast[ _-]*name\\b|family[ _-]*name|surname/, 'last_name'],
            [/\\b(full[ _-]*name|your[ _-]*name|name)\\b/, 'full_name'],
            [/e-?mail/, 'email'], [/phone|mobile|telephone/, 'phone'],
            [/address(?!.*email)|street/, 'address'], [/\\bcity\\b|town/, 'city'],
            [/\\b(state|province|region)\\b/, 'state'],
            [/zip|postal/, 'zip'], [/\\bcountry\\b/, 'country'],
            [/current location|location/, 'location'], [/linkedin/, 'linkedin'],
            [/github/, 'github'], [/portfolio|personal website|website url/, 'portfolio'],
            [/school|university|college/, 'school'], [/degree|field of study/, 'degree'],
            [/degree level|education level/, 'degree_level'],
            [/graduation month/, 'graduation_month'], [/graduation year/, 'graduation_year'],
            [/\bgpa\b|grade point/, 'gpa'], [/visa status|immigration status/, 'visa_status']
          ];
          const filled = [];
          const roots = page.frames();
          const visible = async (locator) => {{
            try {{ return await locator.isVisible() && await locator.isEnabled(); }}
            catch (_) {{ return false; }}
          }};
          const textOf = async (locator) => {{
            try {{
              return String(await locator.evaluate((el) => {{
                const labels = el.labels ? Array.from(el.labels).map(x => x.innerText || x.textContent || '').join(' ') : '';
                const group = el.closest('fieldset,[role=radiogroup],[role=group],label,.form-group,.field,.input-group');
                return [labels, el.getAttribute('aria-label'), el.getAttribute('name'), el.id,
                  el.getAttribute('placeholder'), el.getAttribute('autocomplete'),
                  group && (group.innerText || group.textContent)].filter(Boolean).join(' ');
              }})).replace(/\s+/g, ' ').trim().toLowerCase();
            }} catch (_) {{ return ''; }}
          }};
          const answerFor = (question) => {{
            const q = String(question || '').toLowerCase();
            if (/sponsor|sponsorship/.test(q)) return a.sponsorship;
            if (/legally authorized|authori[sz]ed to work|work authorization|eligible to work/.test(q)) return a.authorized;
            if (/u\.?s\.? person|united states person|u\.?s\.? citizen|citizen of the united states/.test(q)) return a.us_person;
            if (/relocat/.test(q)) return a.relocation;
            if (/security clearance|active clearance/.test(q)) return false;
            if (/terms|privacy policy|certif(?:y|ication)|consent|acknowledge|electronic signature/.test(q)) return true;
            return null;
          }};
          const isYes = (s) => /^(yes|true|i agree|agree|accept|accepted|consent)(?:\s|$)/i.test(String(s || '').trim());
          const isNo = (s) => /^(no|false|none|not applicable|n\/a)(?:\s|$)/i.test(String(s || '').trim());
          const wantedFor = (context) => {{
            for (const [pattern, candidate] of rules) {{
              if (pattern.test(context) && v[candidate]) return v[candidate];
            }}
            const boolAnswer = answerFor(context);
            return boolAnswer === null ? '' : (boolAnswer ? 'Yes' : 'No');
          }};
          const safelyCheck = async (control) => {{
            if (await control.isChecked().catch(() => false)) return true;
            try {{
              await control.check({{force: true, timeout: 700}});
              if (await control.isChecked().catch(() => false)) return true;
            }} catch (_) {{}}
            try {{
              return await control.evaluate((el) => {{
                if (el.checked) return true;
                try {{ el.click(); }} catch (_) {{}}
                if (!el.checked) {{
                  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'checked')?.set;
                  if (setter) setter.call(el, true); else el.checked = true;
                  el.dispatchEvent(new Event('input', {{bubbles: true}}));
                  el.dispatchEvent(new Event('change', {{bubbles: true}}));
                }}
                return !!el.checked;
              }});
            }} catch (_) {{ return false; }}
          }};
          const optionMatches = (text, wanted) => {{
            const left = String(text || '').replace(/\s+/g, ' ').trim().toLowerCase();
            const right = String(wanted || '').replace(/\s+/g, ' ').trim().toLowerCase();
            return !!left && !!right && (left === right || left.includes(right) || right.includes(left));
          }};

          for (const root of roots) {{
            const fields = root.locator('input:not([type=hidden]):not([type=file]):not([type=password]):not([type=checkbox]):not([type=radio]):not([type=submit]):not([type=button]), textarea');
            const count = await fields.count().catch(() => 0);
            for (let i = 0; i < Math.min(count, 120); i++) {{
              const field = fields.nth(i);
              try {{
                if (!(await field.isVisible()) || !(await field.isEditable())) continue;
                const current = await field.inputValue().catch(() => '');
                if (String(current || '').trim()) continue;
                const context = await textOf(field);
                let key = '';
                for (const [pattern, candidate] of rules) {{
                  if (pattern.test(context) && v[candidate]) {{
                    if (candidate === 'full_name' && /company|school|university|employer|reference/.test(context)) continue;
                    key = candidate; break;
                  }}
                }}
                if (!key) continue;
                await field.fill(v[key]);
                filled.push({{index: i, key, label: context.slice(0, 100), frame: root.url()}});
              }} catch (_) {{}}
            }}

            const selects = root.locator('select');
            const selectCount = await selects.count().catch(() => 0);
            for (let i = 0; i < Math.min(selectCount, 80); i++) {{
              const select = selects.nth(i);
              try {{
                if (!(await visible(select))) continue;
                const current = await select.inputValue().catch(() => '');
                if (String(current || '').trim()) continue;
                const context = await textOf(select);
                const options = await select.locator('option').evaluateAll(opts => opts.map(o => ({{
                  label: String(o.textContent || '').trim(), value: String(o.value || '').trim()
                }}))).catch(() => []);
                const wanted = wantedFor(context);
                let choice = null;
                if (wanted) {{
                  choice = options.find(o => optionMatches(o.value, wanted) || optionMatches(o.label, wanted));
                }}
                if (!choice || (!choice.value && !choice.label)) continue;
                await select.selectOption(choice.value ? {{value: choice.value}} : {{label: choice.label}}, {{timeout: 1200}});
                filled.push({{index: i, key: 'select', label: context.slice(0, 100), frame: root.url()}});
              }} catch (_) {{}}
            }}

            const radios = root.locator('input[type=radio]');
            const radioCount = await radios.count().catch(() => 0);
            const handledGroups = new Set();
            for (let i = 0; i < Math.min(radioCount, 120); i++) {{
              const radio = radios.nth(i);
              try {{
                if (!(await radio.isEnabled().catch(() => false))) continue;
                const groupName = await radio.getAttribute('name').catch(() => '') || `radio-${{i}}`;
                if (handledGroups.has(groupName)) continue;
                handledGroups.add(groupName);
                const escapedName = String(groupName).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
                const group = root.locator(`input[type=radio][name="${{escapedName}}"]`);
                const members = await group.count().catch(() => 0);
                let checked = false;
                for (let j = 0; j < members; j++) checked = checked || await group.nth(j).isChecked().catch(() => false);
                if (checked) continue;
                const context = await textOf(radio);
                const boolAnswer = answerFor(context);
                if (boolAnswer === null) continue;
                for (let j = 0; j < members; j++) {{
                  const option = group.nth(j);
                  const optionText = await option.evaluate((el) => {{
                    const labels = el.labels ? Array.from(el.labels).map(x => x.innerText || x.textContent || '').join(' ') : '';
                    return [labels, el.getAttribute('aria-label'), el.value].filter(Boolean).join(' ').trim();
                  }}).catch(() => '');
                  if ((boolAnswer && isYes(optionText)) || (!boolAnswer && isNo(optionText))) {{
                    if (await safelyCheck(option)) filled.push({{index: i, key: 'radio', label: context.slice(0, 100), frame: root.url()}});
                    break;
                  }}
                }}
              }} catch (_) {{}}
            }}

            const checks = root.locator('input[type=checkbox]');
            const checkCount = await checks.count().catch(() => 0);
            for (let i = 0; i < Math.min(checkCount, 80); i++) {{
              const box = checks.nth(i);
              try {{
                if (!(await box.isEnabled().catch(() => false)) || await box.isChecked().catch(() => false)) continue;
                const context = await textOf(box);
                if (!/terms|privacy policy|certif(?:y|ication)|consent|acknowledge|electronic signature/.test(context)) continue;
                if (/marketing|newsletter|promotional|job alerts/.test(context)) continue;
                if (await safelyCheck(box)) filled.push({{index: i, key: 'consent', label: context.slice(0, 100), frame: root.url()}});
              }} catch (_) {{}}
            }}

            const combos = root.locator('[role=combobox]:visible, button[aria-haspopup=listbox]:visible');
            const comboCount = await combos.count().catch(() => 0);
            for (let i = 0; i < Math.min(comboCount, 80); i++) {{
              const combo = combos.nth(i);
              try {{
                if (!(await visible(combo))) continue;
                const context = await textOf(combo);
                const wanted = wantedFor(context);
                if (!wanted) continue;
                const landedBefore = await combo.evaluate(el => ['value' in el ? el.value : '', el.innerText, el.textContent, el.getAttribute('aria-valuetext')].filter(Boolean).join(' ')).catch(() => '');
                if (optionMatches(landedBefore, wanted)) continue;
                await combo.click({{force: true, timeout: 900}});
                if (await combo.isEditable().catch(() => false)) await combo.fill(wanted).catch(() => {{}});
                await page.waitForTimeout(50);
                let picked = false;
                for (const optionRoot of roots) {{
                  const options = optionRoot.locator('[role=option]:visible, .ant-select-item-option:visible, [class*=option]:visible, li:visible');
                  const optionCount = await options.count().catch(() => 0);
                  for (let j = 0; j < Math.min(optionCount, 250); j++) {{
                    const option = options.nth(j);
                    const optionText = await option.innerText().catch(() => '');
                    if (!optionMatches(optionText, wanted)) continue;
                    await option.click({{force: true, timeout: 900}});
                    filled.push({{index: i, key: 'combobox', label: context.slice(0, 100), frame: root.url()}});
                    picked = true;
                    break;
                  }}
                  if (picked) break;
                }}
                if (!picked) {{
                  await combo.press('ArrowDown').catch(() => {{}});
                  await combo.press('Enter').catch(() => {{}});
                  const landed = await combo.evaluate(el => ['value' in el ? el.value : '', el.innerText, el.textContent, el.getAttribute('aria-valuetext')].filter(Boolean).join(' ')).catch(() => '');
                  if (optionMatches(landed, wanted)) filled.push({{index: i, key: 'combobox-keyboard', label: context.slice(0, 100), frame: root.url()}});
                }}
              }} catch (_) {{}}
            }}
          }}
          return {{filled: filled.length, fields: filled}};
        }}"""
        response = self.run_code(code)
        self._require_tool_success(response, "MCP deterministic prefill")
        match = re.search(r'["\']filled["\']\s*:\s*(\d+)', str(response or ""))
        count = int(match.group(1)) if match else 0
        if count:
            log_fn(f"[mcp-prefill] deterministically filled {count} visible field(s)")
        return count

    def set_upload_paths(self, upload_paths: dict | None) -> None:
        """Register every document kind available to the MCP-owned page."""
        raw = upload_paths if isinstance(upload_paths, dict) else {}
        aliases = {
            "resume": ("resume", "cv", "combined"),
            "cover": ("cover", "cover_letter", "cover letter"),
            "transcript": ("transcript", "ssttr", "sstr"),
            "combined": ("combined",),
        }
        resolved: dict[str, str] = {}
        lowered = {str(k).strip().lower(): str(v or "") for k, v in raw.items()}
        for kind, keys in aliases.items():
            for key in keys:
                candidate = lowered.get(key, "")
                if candidate and os.path.isfile(candidate):
                    resolved[kind] = os.path.abspath(candidate)
                    break
        self._upload_paths = resolved
        self._resume_path = resolved.get("resume") or resolved.get("combined") or ""

    def upload_kind_for_ref(self, ref: str, snapshot_text: str = "") -> str:
        """Classify a file control from its accessibility-tree subtree."""
        context = self.snapshot_context_for_ref(ref, snapshot_text).lower()
        if re.search(r"transcript|academic record|grade report|ssttr|sstr", context):
            return "transcript"
        if re.search(r"cover(?:\s+letter)?|motivation letter", context):
            return "cover"
        if re.search(r"resume|curriculum|\bcv\b", context):
            return "resume"
        return "resume"

    def prefill_upload_files(
        self, upload_paths: dict | None = None, log_fn=print
    ) -> int:
        """Playwright-native deterministic upload for visible classified inputs."""
        if upload_paths is not None:
            self.set_upload_paths(upload_paths)
        paths = dict(self._upload_paths)
        if not paths:
            return 0
        code = f"""async (page) => {{
          const paths = {json.dumps(paths)};
          const uploaded = [];
          const classify = (text) => {{
            const s = String(text || '').toLowerCase();
            if (/transcript|academic record|grade report|ssttr|sstr/.test(s)) return 'transcript';
            if (/cover(?:\\s+letter)?|motivation letter/.test(s)) return 'cover';
            if (/resume|curriculum|\\bcv\\b/.test(s)) return 'resume';
            return '';
          }};
          for (const frame of page.frames()) {{
            const inputs = frame.locator('input[type=file]');
            const count = await inputs.count().catch(() => 0);
            for (let i = 0; i < Math.min(count, 30); i++) {{
              const input = inputs.nth(i);
              try {{
                const context = await input.evaluate((el) => {{
                  const labels = el.labels ? Array.from(el.labels).map(x => x.innerText || x.textContent || '').join(' ') : '';
                  const parent = el.closest('label,fieldset,[role=group],.form-group,.field,.upload,.file-upload');
                  return [labels, el.getAttribute('aria-label'), el.getAttribute('name'), el.id,
                    el.getAttribute('data-testid'), el.getAttribute('accept'), el.className,
                    parent && (parent.innerText || parent.textContent)].filter(Boolean).join(' ');
                }});
                let kind = classify(context);
                if (!kind && paths.resume && count === 1) kind = 'resume';
                const path = paths[kind];
                if (!kind || !path) continue;
                const current = await input.evaluate(el => Array.from(el.files || []).map(f => f.name));
                const wantedName = String(path).replace(/\\\\/g, '/').split('/').pop();
                if (current.some(name => String(name).toLowerCase() === wantedName.toLowerCase())) continue;
                await input.setInputFiles(path);
                uploaded.push({{kind, path, frame: frame.url()}});
              }} catch (_) {{}}
            }}
          }}
          return {{uploadedCount: uploaded.length, uploaded}};
        }}"""
        response = self.run_code(code)
        self._require_tool_success(response, "MCP deterministic document upload")
        match = re.search(r'["\']uploadedCount["\']\s*:\s*(\d+)', str(response or ""))
        count = int(match.group(1)) if match else 0
        if count:
            # Keep Gemini's upload-injection guard in sync with deterministic
            # Playwright prefill. Otherwise the same resume/cover controls are
            # rediscovered and uploaded again after Gemini answers.
            response_lower = str(response or "").lower().replace("\\\\", "/")
            landed_paths = [
                path
                for path in paths.values()
                if os.path.basename(path).lower() in response_lower
            ]
            if not landed_paths and count >= len(set(paths.values())):
                landed_paths = list(set(paths.values()))
            self.mark_files_uploaded(landed_paths)
            log_fn(
                "[mcp-prefill] deterministically uploaded "
                f"{count} visible resume/cover/transcript file(s)"
            )
        return count

    def click_primary_apply_if_needed(
        self, snapshot_text: str = "", log_fn=print
    ) -> bool:
        """Open a pre-form Apply/Get Started CTA, never a final Submit control."""
        snapshot = str(snapshot_text or self._last_snapshot or "")
        if re.search(
            r"-\s*(?:textbox|searchbox|spinbutton|combobox|radio|checkbox)\b|"
            r"upload\s+(?:resume|cv|cover|transcript)",
            snapshot,
            flags=re.IGNORECASE,
        ):
            return False
        tabs_before = self.list_tab_entries()
        code = """async (page) => {
          const wanted = /^(apply|apply now|apply for this job|start application|get started|continue application)$/i;
          const forbidden = /submit|send application|finish|complete application/i;
          for (const frame of page.frames()) {
            for (const role of ['button', 'link']) {
              const controls = frame.getByRole(role);
              const count = await controls.count().catch(() => 0);
              for (let i = 0; i < Math.min(count, 150); i++) {
                const item = controls.nth(i);
                if (!(await item.isVisible().catch(() => false))) continue;
                const text = String(await item.innerText().catch(() => '')).replace(/\\s+/g, ' ').trim();
                if (!wanted.test(text) || forbidden.test(text)) continue;
                await item.click({timeout: 5000});
                return {clicked: true, text, role, frame: frame.url()};
              }
            }
          }
          return {clicked: false};
        }"""
        response = self.run_code(code)
        self._require_tool_success(response, "MCP deterministic primary Apply CTA")
        clicked = bool(
            re.search(r'["\']clicked["\']\s*:\s*true', str(response or ""), re.I)
        )
        if clicked:
            time.sleep(0.5)
            new_tab = self.activate_new_tab_if_opened(tabs_before)
            if new_tab:
                log_fn(
                    "[mcp-prefill] deterministic Apply opened MCP tab "
                    f"{new_tab.get('index')}: {str(new_tab.get('url') or '')[:100]}"
                )
            else:
                log_fn("[mcp-prefill] deterministically clicked the pre-form Apply CTA")
        return clicked

    def tile_window(
        self, x: int, y: int, width: int, height: int, log_fn=print
    ) -> bool:
        """Tile the MCP Chrome window at an exact Win32 screen rectangle."""
        width, height = max(320, int(width)), max(320, int(height))
        try:
            resize_response = self.resize(width, height)
            self._require_tool_success(resize_response, "browser_resize")
        except Exception as exc:
            log_fn(f"[mcp-layout] viewport resize warning: {exc}")
        if sys.platform != "win32" or not self._client or not self._client._process:
            return False
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = self._resolve_browser_hwnd(log_fn=log_fn)
            if not hwnd:
                log_fn("[mcp-layout] MCP Chrome window not found")
                return False
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            if not user32.MoveWindow(hwnd, int(x), int(y), width, height, True):
                return False
            user32.SetForegroundWindow(hwnd)
            log_fn(
                f"[mcp-layout] tiled MCP browser on LinkedIn side at "
                f"({x},{y}) {width}x{height}"
            )
            return True
        except Exception as exc:
            log_fn(f"[mcp-layout] could not tile MCP browser: {exc}")
            return False

    @staticmethod
    def _browser_pid_sets(
        rows: list[dict], root_pid: int, user_data_dir: str
    ) -> tuple[set[int], set[int]]:
        """Return profile-matched browser PIDs and MCP process descendants."""
        descendants = {int(root_pid)} if root_pid else set()
        changed = True
        while changed:
            changed = False
            for row in rows:
                pid = int(row.get("ProcessId", 0) or 0)
                parent = int(row.get("ParentProcessId", 0) or 0)
                if parent in descendants and pid and pid not in descendants:
                    descendants.add(pid)
                    changed = True

        profile_key = os.path.normcase(os.path.abspath(user_data_dir)).replace("/", "\\") if user_data_dir else ""
        profile_pids: set[int] = set()
        for row in rows:
            name = str(row.get("Name") or "").lower()
            command = str(row.get("CommandLine") or "")
            command_key = os.path.normcase(command).replace("/", "\\")
            if (
                profile_key
                and name in {"chrome.exe", "msedge.exe", "chromium.exe"}
                and profile_key in command_key
            ):
                pid = int(row.get("ProcessId", 0) or 0)
                if pid:
                    profile_pids.add(pid)
        return profile_pids, descendants

    def _resolve_browser_hwnd(self, log_fn=None) -> int:
        """Find this driver's top-level browser window, even after a startup race.

        Playwright may launch Chrome outside the npx process tree. The dedicated
        user-data directory is therefore the primary identity; process ancestry
        is retained as a fallback. Window class filtering prevents selecting the
        separate Gemini or Selenium Chrome windows.
        """
        if sys.platform != "win32":
            return 0
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            if self._browser_hwnd and user32.IsWindow(self._browser_hwnd):
                return int(self._browser_hwnd)
            self._browser_hwnd = 0
            if not self._client or not self._client._process:
                return 0

            root_pid = int(self._client._process.pid)
            ps = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process | Select-Object "
                    "ProcessId,ParentProcessId,Name,CommandLine | "
                    "ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            rows = json.loads(ps.stdout or "[]")
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list):
                rows = []
            profile_pids, descendants = self._browser_pid_sets(
                rows, root_pid, self._user_data_dir
            )

            def collect_for(allowed_pids: set[int]) -> list[tuple[int, int]]:
                candidates: list[tuple[int, int]] = []
                enum_proc = ctypes.WINFUNCTYPE(
                    wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
                )

                def _collect(hwnd, _lparam):
                    if not user32.IsWindowVisible(hwnd):
                        return True
                    class_name = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(hwnd, class_name, len(class_name))
                    if class_name.value not in {"Chrome_WidgetWin_1", "Chrome_WidgetWin_0"}:
                        return True
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if int(pid.value) not in allowed_pids:
                        return True
                    rect = wintypes.RECT()
                    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                        return True
                    area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
                    if area >= 10000:
                        candidates.append((area, int(hwnd)))
                    return True

                callback = enum_proc(_collect)
                user32.EnumWindows(callback, 0)
                return candidates

            candidates = collect_for(profile_pids) if profile_pids else []
            strategy = "profile"
            if not candidates:
                candidates = collect_for(descendants)
                strategy = "process-tree"
            if not candidates:
                if callable(log_fn):
                    log_fn(
                        "[mcp-layout] browser rediscovery found no matching Chrome window"
                    )
                return 0
            self._browser_hwnd = int(max(candidates)[1])
            if callable(log_fn):
                log_fn(
                    f"[mcp-layout] rediscovered MCP Chrome hwnd={self._browser_hwnd} "
                    f"via {strategy}"
                )
            return self._browser_hwnd
        except Exception as exc:
            if callable(log_fn):
                log_fn(f"[mcp-layout] browser rediscovery failed: {exc}")
            return 0

    def focus_window(self) -> bool:
        """Restore and foreground the live MCP Chrome window."""
        if sys.platform != "win32":
            return False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = self._resolve_browser_hwnd()
            if not hwnd or not user32.IsWindow(hwnd):
                return False
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False

    def window_rect(self) -> tuple[int, int, int, int] | None:
        """Return the physical screen rectangle for MCP Chrome."""
        if sys.platform != "win32":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            hwnd = self._resolve_browser_hwnd()
            if not hwnd or not user32.IsWindow(hwnd):
                return None
            # This Python process is normally DPI-unaware. GetWindowRect would
            # therefore return virtualized logical coordinates while PIL
            # screenshots and SendInput use physical pixels. Query the rect
            # under a temporary per-monitor-aware thread context so Gemini's
            # normalized screenshot coordinates map to the same pixel space.
            old_dpi_context = None
            set_dpi_context = getattr(user32, "SetThreadDpiAwarenessContext", None)
            if set_dpi_context is not None:
                try:
                    set_dpi_context.argtypes = [ctypes.c_void_p]
                    set_dpi_context.restype = ctypes.c_void_p
                    old_dpi_context = set_dpi_context(ctypes.c_void_p(-4))
                except Exception:
                    old_dpi_context = None
            try:
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return None
            finally:
                if set_dpi_context is not None and old_dpi_context:
                    try:
                        set_dpi_context(old_dpi_context)
                    except Exception:
                        pass
            width = int(rect.right - rect.left)
            height = int(rect.bottom - rect.top)
            if width < 100 or height < 100:
                return None
            return int(rect.left), int(rect.top), width, height
        except Exception:
            return None

    def stop(self):
        """Stop the Playwright MCP server and browser."""
        if self._client:
            try:
                # Shutdown must be bounded. A wedged page/server should not
                # trigger the normal three-attempt tool retry loop while the
                # user is already exiting with Ctrl+C.
                self._call_text("browser_close", {}, timeout=3.0, max_retries=0)
            except Exception:
                pass
                self._client.stop_process()
                self._client = None
                self._browser_hwnd = 0

    def is_running(self) -> bool:
        return (
            self._client is not None
            and self._client._process is not None
            and self._client._process.poll() is None
        )

    def _call(
        self,
        tool: str,
        args: dict | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
    ) -> dict:
        """Call a Playwright MCP tool. Returns {"text": str, "structured": dict|None}."""
        if not self._client:
            return {"text": "[PlaywrightMCP] Not connected", "structured": None}
        return self._client.call_tool(
            tool, args, timeout=timeout, max_retries=max_retries
        )

    def _call_text(
        self,
        tool: str,
        args: dict | None = None,
        timeout: float = 60.0,
        max_retries: int = 2,
    ) -> str:
        """Call a Playwright MCP tool, return only the text string."""
        r = self._call(tool, args, timeout, max_retries=max_retries)
        if isinstance(r, dict):
            return r.get("text", "")
        return r

    @staticmethod
    def _tool_error(response: str) -> str:
        """Extract a Playwright MCP tool failure returned as normal text."""
        text = str(response or "").strip()
        lower = text.lower()
        error_prefixes = (
            "### error",
            "error:",
            "[mcp] error",
            "[mcp] no response",
            "[playwrightmcp] not connected",
        )
        if lower.startswith(error_prefixes) or (
            lower.startswith("[mcp]") and "failed after" in lower
        ):
            return text[:500]
        return ""

    @classmethod
    def _require_tool_success(cls, response: str, action: str) -> str:
        error = cls._tool_error(response)
        if error:
            raise RuntimeError(f"{action} failed: {error}")
        return response

    # ── Core: snapshot ────────────────────────────────────────────────

    def snapshot(self, depth: int = 0) -> str:
        """Get page snapshot — RAW, exactly like OpenCode's Playwright MCP.

        Returns the full accessibility tree with Playwright's original refs.
        No filtering, no renumbering. Just strip metadata headers.

        This matches how OpenCode, Claude Code, and Cursor use Playwright MCP:
        the LLM gets the FULL tree and picks refs from it directly.
        """
        args: dict[str, Any] = {}
        if depth:
            args["depth"] = depth
        text = self._call_text("browser_snapshot", args, timeout=30.0)
        if text:
            text = self._strip_playwright_metadata(text)
            self._last_snapshot = text  # cache for file-input detection
            log.info("[mcp] browser_snapshot: %d chars (raw)", len(text))
        return text

    def page_looks_done(self, snapshot_text: str = "") -> bool:
        """Return True only for a strong application-submission confirmation.

        The MCP browser owns the external application page, so completion must
        be verified against its snapshot instead of the separate Selenium
        mirror.  Keep this deliberately strict: a visible Submit button or a
        sentence merely describing how to submit is not completion.
        """
        text = str(snapshot_text or "")
        if not text:
            try:
                text = self.snapshot() or ""
            except Exception:
                text = self._last_snapshot or ""
        lowered = re.sub(r"\s+", " ", text).strip().lower()
        if not lowered:
            return False
        rejection_signals = (
            "application could not be submitted",
            "application was not submitted",
            "unable to submit",
            "submission failed",
            "there was an error submitting",
        )
        if any(signal in lowered for signal in rejection_signals):
            return False
        confirmation_signals = (
            "application submitted",
            "assessment submitted",
            "assessment successfully submitted",
            "application received",
            "application has been submitted",
            "successfully submitted",
            "thank you for applying",
            "thanks for applying",
            "we received your application",
            "we've received your application",
            "nothing more you need to do right now",
        )
        return any(signal in lowered for signal in confirmation_signals)

    @staticmethod
    def _renumber_refs(text: str) -> tuple[str, dict[str, str]]:
        """Renumber eN refs sequentially: e1, e2, e3...

        Returns (renumbered_text, old_to_new_map).
        Original refs like e3, e5, e9 become e1, e2, e3.
        """
        import re as _re

        # Find all unique refs in order of first appearance
        refs_seen: list[str] = []
        for m in _re.finditer(r"\[ref=(e\d+)\]", text):
            ref = m.group(1)
            if ref not in refs_seen:
                refs_seen.append(ref)

        if not refs_seen:
            return text, {}

        # Build old -> new mapping
        old_to_new: dict[str, str] = {}
        for i, old_ref in enumerate(refs_seen, 1):
            old_to_new[old_ref] = f"e{i}"

        # Replace all refs (longest first to avoid partial matches)
        new_text = text
        for old_ref in sorted(old_to_new.keys(), key=len, reverse=True):
            new_ref = old_to_new[old_ref]
            new_text = new_text.replace(f"[ref={old_ref}]", f"[ref={new_ref}]")

        return new_text, old_to_new

    @staticmethod
    def _filter_interactive(text: str) -> str:
        """Filter YAML snapshot to interactive elements + their labels only.

        Keeps: input, textarea, select, button, combobox, checkbox, radio,
        link, heading, tab, slider, searchbox, switch, tree, menu, tooltip
        and their parent label/text nodes.  Removes deeply-nested paragraph
        blocks (job descriptions, legal text, etc.) that confuse Gemini.

        Strategy: keep any line with an interactive role, and keep ancestor
        lines up to 2 levels above each interactive element (for context).
        """
        INTERACTIVE_ROLES = {
            "textbox",
            "input",
            "textarea",
            "select",
            "combobox",
            "checkbox",
            "radio",
            "button",
            "link",
            "heading",
            "tab",
            "slider",
            "searchbox",
            "switch",
            "treeitem",
            "menuitem",
            "option",
            "spinbutton",
        }
        lines = text.split("\n")
        keep = set()

        for i, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            # Check if this line has an interactive role
            role_lower = stripped.lower()
            is_interactive = False
            for role in INTERACTIVE_ROLES:
                if f"- {role} " in role_lower or f"[{role}]" in role_lower:
                    is_interactive = True
                    break
            # Also keep lines with ref= (every ref is potentially useful)
            if "ref=e" in stripped or "ref=f" in stripped:
                # Check if it's an interactive element
                for role in INTERACTIVE_ROLES:
                    if role in role_lower:
                        is_interactive = True
                        break
                # Keep links (have /url: child)
                if "link " in role_lower:
                    is_interactive = True

            if is_interactive:
                keep.add(i)
                # Keep 2 ancestors for context (label, group, fieldset)
                indent = len(line) - len(line.lstrip())
                for j in range(i - 1, max(0, i - 6), -1):
                    prev = lines[j]
                    prev_indent = len(prev) - len(prev.lstrip())
                    if prev_indent < indent and prev.strip():
                        keep.add(j)
                        indent = prev_indent
                    if prev_indent == 0:
                        break
                # Keep children (for /url, options, etc.)
                for j in range(i + 1, min(len(lines), i + 20)):
                    child = lines[j]
                    child_indent = len(child) - len(child.lstrip())
                    parent_indent = len(line) - len(line.lstrip())
                    if child_indent <= parent_indent and child.strip():
                        break
                    if child.strip():
                        keep.add(j)

        if not keep:
            # Fallback: return original if filter removes everything
            return text

        result = "\n".join(lines[i] for i in sorted(keep))
        log.info(
            "[mcp] _filter_interactive: %d/%d lines kept (%d%% reduction)",
            len(keep),
            len(lines),
            int(100 * (1 - len(keep) / max(len(lines), 1))),
        )
        return result

    @staticmethod
    def _strip_playwright_metadata(text: str) -> str:
        """Strip Playwright MCP response headers, keeping only the YAML tree.

        Playwright MCP returns:
          ### Page
          - Page URL: ...
          ### Snapshot
          ```yaml
          - generic [ref=e2]:
            ...
          ```
          ### Events
          ...

        We extract only the YAML tree content between ```yaml and ```.
        """
        # Try to extract content between ```yaml and ```
        yaml_start = text.find("```yaml")
        if yaml_start >= 0:
            # Find the actual YAML content start (after ```yaml\n)
            content_start = text.index("\n", yaml_start) + 1
            # Find the closing ```
            yaml_end = text.find("```", content_start)
            if yaml_end > content_start:
                return text[content_start:yaml_end].rstrip()
        # If no code fences, try stripping ### headers
        lines = text.split("\n")
        result_lines = []
        in_snapshot = False
        skip = False
        for line in lines:
            stripped = line.strip()
            # Skip metadata headers
            if stripped.startswith("### Page"):
                skip = True
                continue
            if stripped.startswith("### Snapshot"):
                skip = False
                in_snapshot = True
                continue
            if stripped.startswith("### Events"):
                skip = True
                continue
            if stripped.startswith("```"):
                if in_snapshot:
                    in_snapshot = False
                else:
                    skip = not skip
                continue
            if not skip:
                result_lines.append(line)
        return "\n".join(result_lines).strip()

    # ── Core: click ───────────────────────────────────────────────────

    def click(self, target: str, element: str = "") -> str:
        """Click element by eN ref or CSS selector."""
        args: dict[str, Any] = {
            "target": target,
            "element": element or target,
        }
        return self._call_text("browser_click", args)

    # ── Core: type ────────────────────────────────────────────────────

    def type_text(self, target: str, text: str, submit: bool = False) -> str:
        """Type text into element by eN ref."""
        args: dict[str, Any] = {
            "target": target,
            "element": target,
            "text": text,
        }
        if submit:
            args["submit"] = True
        return self._call_text("browser_type", args)

    # ── Core: fill_form ───────────────────────────────────────────────

    def fill_form(self, fields: list[dict]) -> str:
        """Fill multiple form fields via browser_fill_form.

        Each field: {"target": "e5", "name": "First Name",
                     "type": "textbox", "value": "John"}
        """
        # Playwright MCP renamed the element-reference property from `ref` to
        # `target`. Read the connected server's advertised schema so one
        # driver works with both versions without a failed probing call.
        reference_key = "target"
        for tool in self._tools:
            if str(tool.get("name") or "") != "browser_fill_form":
                continue
            schema = tool.get("inputSchema") or tool.get("input_schema") or {}
            try:
                properties = (
                    schema.get("properties", {})
                    .get("fields", {})
                    .get("items", {})
                    .get("properties", {})
                )
            except AttributeError:
                properties = {}
            if "target" in properties:
                reference_key = "target"
            elif "ref" in properties:
                reference_key = "ref"
            break
        normalized: list[dict[str, str]] = []
        for field in fields:
            target = str(field.get("target") or field.get("ref") or "")
            item = {
                "name": str(field.get("name") or target),
                "type": str(field.get("type") or "textbox"),
                "value": str(field.get("value") or ""),
                reference_key: target,
            }
            # Older Playwright MCP schemas also require a human-readable
            # `element` permission description inherited from elementSchema.
            if reference_key == "target":
                item["element"] = item["name"]
            normalized.append(item)
        return self._call_text("browser_fill_form", {"fields": normalized})

    # ── Core: select_option ───────────────────────────────────────────

    def select_option(self, target: str, values: list[str]) -> str:
        """Select dropdown option by eN ref."""
        return self._call_text(
            "browser_select_option",
            {"target": target, "element": target, "values": values},
        )

    # ── Core: check / uncheck ─────────────────────────────────────────

    def check(self, target: str) -> str:
        """Idempotently check a checkbox/radio when the server supports it."""
        tool_names = {str(tool.get("name") or "") for tool in self._tools}
        if "browser_set_checked" in tool_names:
            return self._call_text(
                "browser_set_checked",
                {"target": target, "element": target, "checked": True},
            )
        if "browser_check" in tool_names:
            return self._call_text(
                "browser_check", {"target": target, "element": target}
            )
        return self.click(target)

    def uncheck(self, target: str) -> str:
        """Idempotently uncheck a checkbox/radio when supported."""
        tool_names = {str(tool.get("name") or "") for tool in self._tools}
        if "browser_set_checked" in tool_names:
            return self._call_text(
                "browser_set_checked",
                {"target": target, "element": target, "checked": False},
            )
        if "browser_uncheck" in tool_names:
            return self._call_text(
                "browser_uncheck", {"target": target, "element": target}
            )
        return self.click(target)

    def _bulk_form_field(self, action: tuple[str, str, str]) -> dict[str, str] | None:
        """Translate one safe action into Playwright MCP fill_form schema."""
        verb, ref, value = action
        line = self.snapshot_line_for_ref(ref, self._last_snapshot)
        role_match = re.search(
            r"^-\s*(textbox|searchbox|spinbutton|slider|combobox|checkbox|radio|switch)\b",
            line.strip(),
            flags=re.IGNORECASE,
        )
        role = role_match.group(1).lower() if role_match else ""
        name_match = re.search(r"[\"']([^\"']+)[\"']", line)
        name = name_match.group(1).strip() if name_match else str(ref)
        if verb == "TYPE" and role in ("textbox", "searchbox", "spinbutton"):
            field_type = "textbox"
        elif verb == "TYPE" and role == "slider":
            field_type = "slider"
        # Custom ATS comboboxes are usually spans/inputs, not native selects.
        # Sending them to browser_fill_form causes a guaranteed failed preflight;
        # SELECT runs use the verified custom/native dropdown path below instead.
        elif verb == "SELECT":
            return None
        elif verb in ("CHECK", "UNCHECK") and role == "radio":
            # ATS radios are frequently opacity:0 inputs. The bulk MCP tool
            # waits for visibility; execute them through their labels instead.
            return None
        elif verb in ("CHECK", "UNCHECK") and role in ("checkbox", "switch"):
            field_type = "checkbox"
            value = "true" if verb == "CHECK" else "false"
        else:
            return None
        normalized_value = self._normalize_native_date_value(line, value)
        return {
            "target": str(ref),
            "name": name,
            "type": field_type,
            "value": str(normalized_value),
        }

    @staticmethod
    def _normalize_native_date_value(snapshot_line: str, value: str) -> str:
        """Return the ISO value required by Playwright for native date inputs.

        Chromium exposes ``input[type=date]`` as an accessibility ``textbox``;
        the snapshot therefore does not include the DOM type. Date-labelled
        controls are normalized before ``browser_fill_form``/``browser_type``
        so a model response such as 09/01/2026 does not raise ``Malformed
        value``. Non-date fields and unrecognized values are left untouched.
        """
        raw = str(value or "").strip()
        if not raw or not re.search(r"\bdate\b", str(snapshot_line or ""), re.I):
            return str(value)
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        return str(value)

    # ── Core: hover ───────────────────────────────────────────────────

    def hover(self, target: str) -> str:
        """Hover over element by eN ref."""
        return self._call_text("browser_hover", {"target": target, "element": target})

    # ── Core: press_key ──────────────────────────────────────────────

    def press_key(self, key: str) -> str:
        """Press a keyboard key (e.g. 'Enter', 'ArrowDown', 'Tab')."""
        return self._call_text("browser_press_key", {"key": key})

    # ── Core: navigate ────────────────────────────────────────────────

    def navigate(self, url: str) -> str:
        """Navigate to URL.  Returns snapshot after navigation."""
        return self._call_text("browser_navigate", {"url": url})

    def navigate_back(self) -> str:
        """Go back in history."""
        return self._call_text("browser_navigate_back", {})

    def navigate_and_wait(self, url: str, timeout: float = 15.0) -> str:
        """Navigate to URL, wait for interactive elements to render."""
        r = self.navigate(url)
        ref_pattern = re.compile(r"\[ref=(?:f\d+)?e\d+\]", re.IGNORECASE)
        # browser_navigate commonly returns the ready accessibility snapshot.
        # Reuse it instead of paying for an immediate duplicate snapshot call.
        if r and ref_pattern.search(str(r)):
            self._last_snapshot = str(r)
            return str(r)
        # Wait for form fields or buttons to appear
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                snap = self.snapshot()
                # Accept top-page refs (e1) and frame refs (f6e1).
                if snap and ref_pattern.search(str(snap)):
                    return snap
            except Exception:
                pass
            # Also check via evaluate
            try:
                count = self._call_text(
                    "browser_evaluate",
                    {
                        "function": "() => {"
                        "const els = document.querySelectorAll("
                        "'input:not([type=hidden]),textarea,select,"
                        "[role=combobox],[role=button],button,a[href]');"
                        "return els.length; }"
                    },
                )
                n = 0
                count_match = re.search(
                    r"(?:###\s*Result\s*)?\b(\d+)\b", str(count or "")
                )
                if count_match:
                    n = int(count_match.group(1))
                if n > 0:
                    log.info(
                        "[mcp] navigate_and_wait: %d interactive elements after %.1fs",
                        n,
                        timeout - (deadline - time.time()),
                    )
                    break
            except Exception:
                pass
            time.sleep(1.0)
        # Return snapshot whatever we have
        try:
            return self.snapshot()
        except Exception:
            return r

    # ── Core: evaluate (JS) ──────────────────────────────────────────

    def evaluate(self, function: str, target: str = "") -> str:
        """Execute JavaScript on the page.

        The function string should be a JS arrow function or expression:
          "() => document.title"
          "() => { return document.querySelectorAll('input').length; }"
          "(el) => el.value"  (when target is set — el is the element)
        """
        args: dict[str, Any] = {"function": function}
        if target:
            args["target"] = target
            args["element"] = target
        r = self._call("browser_evaluate", args)
        if isinstance(r, dict):
            return r.get("text", "")
        return r if r else ""

    def execute_script(self, script: str) -> str:
        """Execute raw JS script (legacy compat).  Wraps in evaluate()."""
        # Convert bare JS to a function expression
        if not script.strip().startswith("()"):
            func = f"() => {{ {script} }}"
        else:
            func = script
        return self.evaluate(func)

    # ── Core: wait_for ────────────────────────────────────────────────

    def wait_for(self, text: str = "", time_s: float = 0) -> str:
        """Wait for text to appear or a time to pass."""
        args: dict[str, Any] = {}
        if text:
            args["text"] = text
        if time_s:
            args["time"] = time_s
        if not args:
            args["time"] = 1
        return self._call_text("browser_wait_for", args)

    # ── Core: find ────────────────────────────────────────────────────

    def find(self, text: str = "", regex: str = "") -> str:
        """Search the accessibility snapshot for text or regex."""
        args: dict[str, Any] = {}
        if text:
            args["text"] = text
        if regex:
            args["regex"] = regex
        return self._call_text("browser_find", args)

    # ── Core: tabs ────────────────────────────────────────────────────

    def tabs(self, action: str = "list", index: int = 0, url: str = "") -> str:
        """Tab management: list, new, close, select."""
        args: dict[str, Any] = {"action": action}
        if index:
            args["index"] = index
        if url:
            args["url"] = url
        return self._call_text("browser_tabs", args)

    @staticmethod
    def parse_tab_entries(raw: str) -> list[dict[str, Any]]:
        """Parse Playwright MCP tab listings in JSON or rendered-list form."""
        text = str(raw or "").strip()
        if not text:
            return []
        # Some MCP versions return a plain JSON array.
        for candidate in (text, text.split("### Result", 1)[-1].strip()):
            if not candidate.startswith("["):
                continue
            try:
                payload = json.loads(candidate)
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(payload, list):
                entries: list[dict[str, Any]] = []
                for index, item in enumerate(payload):
                    if not isinstance(item, dict):
                        continue
                    entries.append(
                        {
                            "index": int(item.get("index", index)),
                            "current": bool(item.get("current", False)),
                            "title": str(item.get("title", "") or ""),
                            "url": str(item.get("url", item.get("pageUrl", "")) or ""),
                        }
                    )
                return entries

        # Current @playwright/mcp output:
        #   - 0: (current) [Page title](https://example.test/path)
        entries = []
        for line in text.splitlines():
            match = re.match(
                r"^\s*-\s*(\d+)\s*:\s*"
                r"(?:(\(current\))\s*)?"
                r"(?:\[([^\]]*)\]\(([^)]*)\)|(.*))\s*$",
                line,
                flags=re.IGNORECASE,
            )
            if not match:
                continue
            fallback = str(match.group(5) or "").strip()
            fallback_url = ""
            url_match = re.search(r"https?://\S+", fallback)
            if url_match:
                fallback_url = url_match.group(0).rstrip(")")
            entries.append(
                {
                    "index": int(match.group(1)),
                    "current": bool(match.group(2)),
                    "title": str(match.group(3) or fallback).strip(),
                    "url": str(match.group(4) or fallback_url).strip(),
                }
            )
        return entries

    def list_tab_entries(self) -> list[dict[str, Any]]:
        """Return normalized metadata for every live MCP browser tab."""
        return self.parse_tab_entries(self.tabs("list"))

    def activate_new_tab_if_opened(
        self, before: list[dict[str, Any]], settle_seconds: float = 0.6
    ) -> dict[str, Any] | None:
        """Switch to a tab created since *before*, returning its metadata."""
        if not before:
            return None
        after = self.list_tab_entries()
        if not after:
            return None
        old_indices = {int(item.get("index", -1)) for item in before}
        created = [
            item for item in after if int(item.get("index", -1)) not in old_indices
        ]
        if not created:
            return None
        target = max(created, key=lambda item: int(item.get("index", -1)))
        if not bool(target.get("current", False)):
            response = self.switch_to_tab(int(target["index"]))
            self._require_tool_success(response, "switch to newly opened tab")
        self._active_application_tab_index = int(target["index"])
        time.sleep(max(0.0, float(settle_seconds)))
        self._last_snapshot = ""
        return target

    def switch_to_tab(self, index: int) -> str:
        """Switch to a specific tab by index."""
        response = self._call_text("browser_tabs", {"action": "select", "index": index})
        self._require_tool_success(response, "switch MCP tab")
        self._active_application_tab_index = int(index)
        return response

    def wait_for_tab_settled(self, timeout_s: float = 10.0) -> str:
        """Wait until the active tab finishes loading (user 2026-09-10).

        A new tab (often a login wall) needs LOAD time before the next
        snapshot — snapshotting at 0.15s yields an empty DOM and Gemini
        reports 'did not navigate'. Polls readyState + body-text growth
        for up to timeout_s. Returns 'ready' / 'timeout' / 'unavailable'.
        Never raises.
        """
        import time as _t

        try:
            deadline = _t.time() + max(1.0, float(timeout_s))
            last_len = -1
            stable_rounds = 0
            while _t.time() < deadline:
                try:
                    st = self._call_text(
                        "browser_evaluate",
                        {
                            "function": "() => ({rs: document.readyState, "
                            "n: (document.body ? "
                            "document.body.innerText.length : 0)})"
                        },
                    )
                except Exception:
                    _t.sleep(0.5)
                    continue
                import json as _js

                try:
                    info = _js.loads(str(st).split("### Result", 1)[-1].strip() or "{}")
                    if isinstance(info, str):
                        info = _js.loads(info)
                except Exception:
                    info = {}
                rs = str((info or {}).get("rs", ""))
                n = int((info or {}).get("n", 0) or 0)
                if rs == "complete" and n > 200:
                    if n == last_len:
                        stable_rounds += 1
                        if stable_rounds >= 2:
                            return "ready"
                    else:
                        stable_rounds = 0
                    last_len = n
                _t.sleep(0.5)
            return "timeout"
        except Exception:
            return "unavailable"

    def switch_to_tab_by_url(self, url: str) -> tuple[int | None, str]:
        """List tabs and switch to the one matching the URL."""
        result = self.tabs("list")
        tabs = self.parse_tab_entries(result)
        for tab in tabs:
            tab_url = str(tab.get("url", "") or "")
            if url in tab_url or (tab_url and tab_url in url):
                index = int(tab["index"])
                self.switch_to_tab(index)
                time.sleep(1)
                return index, f"switched to tab {index}: {tab_url}"
        if tabs:
            last = max(tabs, key=lambda item: int(item.get("index", -1)))
            last_idx = int(last["index"])
            self.switch_to_tab(last_idx)
            time.sleep(1)
            return last_idx, f"switched to last tab {last_idx}"
        return None, result

    # ── Core: screenshot ──────────────────────────────────────────────

    def take_screenshot(self, filename: str = "", full_page: bool = False) -> str:
        """Take a screenshot of the current page."""
        args: dict[str, Any] = {}
        if filename:
            args["filename"] = filename
        if full_page:
            args["fullPage"] = full_page
        args["scale"] = "css"
        return self._call_text("browser_take_screenshot", args)

    # ── Core: upload_file ─────────────────────────────────────────────

    def upload_file(self, paths: list[str]) -> str:
        """Upload files to a file chooser dialog."""
        response = self._call_text("browser_file_upload", {"paths": paths})
        response = self._require_tool_success(response, "browser_file_upload")
        self.mark_files_uploaded(paths)
        return response

    def drop_file_on_element(
        self, paths: list[str], target: str, element_desc: str = ""
    ) -> str:
        """Drop files onto an element using browser_drop (bypasses native file chooser).

        This is the preferred way to upload files to <input type="file"> elements
        because it doesn't open a native file chooser dialog, avoiding the Playwright
        MCP 'modal state' snapshot block.
        """
        params = {
            "paths": paths,
            "target": target,
            "element": element_desc or "file input element",
        }
        response = self._call_text("browser_drop", params)
        response = self._require_tool_success(response, "browser_drop")
        # User 2026-09-09: a successful DROP must count as uploaded —
        # without this the same file re-uploads every turn (7s wasted
        # per turn; live: resume:e461 turns 2-7 straight).
        self.mark_files_uploaded(paths)
        return response

    def set_files_direct(self, paths: list[str], kind: str = "") -> str:
        """Set files on the best matching input in any frame, without a chooser."""
        encoded_paths = json.dumps(paths)
        encoded_kind = json.dumps(str(kind or "").strip().lower())
        code = f"""async (page) => {{
            const paths = {encoded_paths};
            const wantedKind = {encoded_kind};
            const classify = (text) => {{
                const s = String(text || '').toLowerCase();
                if (/transcript|academic record|grade report|ssttr|sstr/.test(s)) return 'transcript';
                if (/cover(?:\\s+letter)?|motivation letter/.test(s)) return 'cover';
                if (/resume|curriculum|\\bcv\\b/.test(s)) return 'resume';
                return '';
            }};
            let best = null;
            let bestScore = -100000;
            for (const frame of page.frames()) {{
              const inputs = frame.locator('input[type="file"]');
              const count = await inputs.count().catch(() => 0);
              for (let i = 0; i < count; i++) {{
                const input = inputs.nth(i);
                const meta = await input.evaluate((el) => {{
                    const accept = (el.getAttribute('accept') || '').toLowerCase();
                    const parent = el.closest('label,fieldset,[role=group],.form-group,.field,.upload,.file-upload,form,div');
                    const context = [
                        el.labels ? Array.from(el.labels).map(x => x.innerText || x.textContent || '').join(' ') : '',
                        el.getAttribute('aria-label') || '', el.getAttribute('name') || '',
                        el.id || '', el.getAttribute('data-testid') || '',
                        (parent && (parent.innerText || parent.textContent)) || ''
                    ].join(' ').toLowerCase();
                    return {{disabled: !!el.disabled, empty: !el.value, accept, context}};
                }}).catch(() => null);
                if (!meta || meta.disabled) continue;
                let score = 0;
                if (meta.empty) score += 2;
                if (!meta.accept || meta.accept.includes('pdf') || meta.accept.includes('document')) score += 3;
                if (/resume|curriculum|cv|upload|attachment/.test(meta.context)) score += 5;
                const actualKind = classify(meta.context);
                if (wantedKind && actualKind === wantedKind) score += 100;
                else if (wantedKind && actualKind && actualKind !== wantedKind) score -= 100;
                if (score > bestScore) {{
                  bestScore = score;
                  best = {{input, index: i, frameUrl: frame.url(), actualKind}};
                }}
              }}
            }}
            if (!best) throw new Error('no enabled input[type=file] found in any frame');
            await best.input.setInputFiles(paths);
            const attached = await best.input.evaluate(el =>
              Array.from(el.files || []).map(file => file.name));
            if (!attached.length) throw new Error('setInputFiles returned but input.files is empty');
            return {{
              uploaded: attached.length,
              names: attached,
              inputIndex: best.index,
              frameUrl: best.frameUrl,
              kind: best.actualKind || wantedKind || ''
            }};
        }}"""
        response = self.run_code(code)
        response = self._require_tool_success(response, "setInputFiles")
        self.mark_files_uploaded(paths)
        return response

    def begin_upload_context(self, context: str) -> None:
        """Keep upload de-duplication scoped to one application URL."""
        context = str(context or "")
        if context != self._upload_context:
            self._upload_context = context
            self._uploaded_files.clear()
            self._completed_value_actions.clear()

    def mark_files_uploaded(self, paths: list[str]) -> None:
        for path in paths:
            name = os.path.basename(str(path or "")).strip().lower()
            if name:
                self._uploaded_files.add(name)

    def files_already_uploaded(self, paths: list[str]) -> bool:
        names = {
            os.path.basename(str(path or "")).strip().lower()
            for path in paths
            if str(path or "").strip()
        }
        return bool(names) and names.issubset(self._uploaded_files)

    def upload_to_ref(
        self,
        paths: list[str],
        target: str,
        element_desc: str = "resume upload",
        kind: str = "",
        log_fn=print,
        drop_first: bool = False,
    ) -> str:
        """Upload directly through Playwright without clicking a file control."""
        if self.files_already_uploaded(paths):
            names = ", ".join(os.path.basename(path) for path in paths)
            return f"ALREADY_UPLOADED: {names}; do not repeat this upload"
        failures: list[str] = []
        # User 2026-09-09: ant-design upload BUTTONS (not inputs) always
        # fail setInputFiles after a slow page-wide scan — drop first and
        # skip the doomed attempt entirely.
        _attempts = ("drop", "setfiles") if drop_first else ("setfiles", "drop")
        for _which in _attempts:
            try:
                if _which == "drop":
                    return self.drop_file_on_element(
                        paths, target, element_desc=element_desc
                    )
                return self.set_files_direct(paths, kind=kind)
            except Exception as exc:
                failures.append(str(exc))
                log_fn(f"  {str(exc)[:100]}; trying next method")
        raise RuntimeError("; ".join(failures[-2:]))

    def is_file_input_ref(self, ref: str, snapshot_text: str = "") -> bool:
        """Check if a ref points to a file input / upload element.

        Uses JS evaluate to check if the element (resolved from the ref) is an
        <input type="file">, or checks the snapshot text for upload-related
        labels near the ref.
        """
        if not ref:
            return False
        # Quick heuristic: check snapshot text for upload-related keywords
        # near this ref.  Accessibility trees usually show:
        #   generic [ref=e15]: "Resume" [file input]
        #   button [ref=e15]: "Upload Resume"
        if snapshot_text:
            # Include descendants because many upload buttons have no own
            # accessible name; their child paragraph contains "Click to upload".
            _context = self.snapshot_context_for_ref(ref, snapshot_text).lower()
            _first_line = _context.splitlines()[0] if _context else ""
            _is_actionable_upload = bool(
                re.search(r"^(?:-\s*)?(?:button|link)\b", _first_line)
            )
            _explicit_upload = re.compile(
                r"\b(?:file|upload|attachment|browse|drop)\b|"
                r"choose\s+file|select\s+file",
                re.IGNORECASE,
            )
            # A document noun alone is not an upload. Workday's
            # "Autofill with Resume" is a navigation link that must be clicked
            # to reveal the later upload step. Also do not let a page-root
            # generic inherit upload words from its entire descendant tree.
            if "[file" in _first_line:
                return True
            if _is_actionable_upload and _explicit_upload.search(_context):
                return True
            # A current MCP snapshot is authoritative. Do not turn a local
            # classification pass into one browser_evaluate call per ref; on a
            # large ATS tree that previously added dozens of serial round trips
            # between Gemini's answer and action execution.
            return False
        # Use JS to check the actual DOM element
        try:
            _js = (
                "(() => {"
                "  const loc = window['playwright_targetLocators'];"
                "  try {"
                "    const el = document.querySelector('[aria-ref=\"" + ref + "\"]');"
                "    if (el && el.tagName === 'INPUT' && el.type === 'file') return 'yes';"
                "    if (el) {"
                "      const text = ((el.textContent || '') + ' ' +"
                "        (el.getAttribute('aria-label') || '')).toLowerCase();"
                "      if (/\\b(file|upload|resume|attachment|browse)\\b/.test(text)) return 'maybe';"
                "    }"
                "  } catch(e) {}"
                "  return 'no';"
                "})()"
            )
            _resp = self._call_text("browser_evaluate", {"function": _js})
            _resp_text = str(_resp or "").strip()
            _actual = ""
            _result_match = re.search(
                r"###\s*Result\s*\r?\n\s*[\"']?(yes|maybe|no)[\"']?",
                _resp_text,
                flags=re.IGNORECASE,
            )
            if _result_match:
                _actual = _result_match.group(1).lower()
            elif _resp_text.lower() in ("yes", "maybe", "no"):
                _actual = _resp_text.lower()
            if _actual in ("yes", "maybe"):
                return True
        except Exception:
            pass
        return False

    def snapshot_context_for_ref(self, ref: str, snapshot_text: str = "") -> str:
        """Return a ref's tree line plus its indented descendant subtree."""
        ref_lower = str(ref or "").lower()
        tokens = (f"[ref={ref_lower}]", f'[ref="{ref_lower}"]')
        source = snapshot_text if snapshot_text else self._last_snapshot
        lines = str(source or "").splitlines()
        for index, line in enumerate(lines):
            if not any(token in line.lower() for token in tokens):
                continue
            indent = len(line) - len(line.lstrip())
            context = [line.strip()]
            for child in lines[index + 1 :]:
                if not child.strip():
                    continue
                child_indent = len(child) - len(child.lstrip())
                if child_indent <= indent:
                    break
                context.append(child.strip())
            return "\n".join(context)
        return ""

    def snapshot_line_for_ref(self, ref: str, snapshot_text: str = "") -> str:
        """Return the exact accessibility-tree line for a ref, if available."""
        ref_lower = str(ref or "").lower()
        tokens = (f"[ref={ref_lower}]", f'[ref="{ref_lower}"]')
        source = snapshot_text if snapshot_text else self._last_snapshot
        for line in str(source or "").splitlines():
            if any(token in line.lower() for token in tokens):
                return line.strip()
        return ""

    def force_click_accessible_ref(self, ref: str, snapshot_line: str = "") -> str:
        """Force-click a named control across the page and child frames."""
        line = str(snapshot_line or self.snapshot_line_for_ref(ref) or "")
        match = re.search(
            r'-\s*(button|link|checkbox|radio|combobox)\s+"([^"]*)"',
            line,
            flags=re.IGNORECASE,
        ) or re.search(
            r"-\s*(button|link|checkbox|radio|combobox)\s+'([^']*)'",
            line,
            flags=re.IGNORECASE,
        )
        if not match:
            raise RuntimeError(f"cannot derive accessible control for {ref}")
        role = match.group(1).lower()
        name = match.group(2)
        code = f"""async (page) => {{
          const role = {json.dumps(role)};
          const name = {json.dumps(name)};
          for (const frame of page.frames()) {{
            const locator = frame.getByRole(role, {{name, exact: true}});
            const count = await locator.count();
            for (let i = 0; i < count; i++) {{
              const item = locator.nth(i);
              if (await item.isVisible().catch(() => false)) {{
                await item.click({{force: true, timeout: 5000}});
                return {{clicked: true, role, name, frame: frame.url()}};
              }}
            }}
          }}
          throw new Error(`visible ${{role}} ${{name}} not found in any frame`);
        }}"""
        response = self.run_code(code)
        return self._require_tool_success(response, "forced accessible click")

    def force_set_checked_accessible_ref(
        self, ref: str, checked: bool = True, snapshot_line: str = ""
    ) -> str:
        """Set a hidden/custom checkbox or radio through its associated label."""
        line = str(snapshot_line or self.snapshot_line_for_ref(ref) or "")
        match = re.search(
            r'-\s*(checkbox|radio|switch)\s+"([^"]*)"', line, re.IGNORECASE
        ) or re.search(r"-\s*(checkbox|radio|switch)\s+'([^']*)'", line, re.IGNORECASE)
        if not match:
            raise RuntimeError(f"cannot derive checkable control for {ref}")
        role, name = match.group(1).lower(), match.group(2)
        ordinal = 0
        for candidate in str(self._last_snapshot or "").splitlines():
            candidate_match = re.search(
                rf'-\s*{re.escape(role)}\s+"([^"]*)"', candidate, re.IGNORECASE
            ) or re.search(
                rf"-\s*{re.escape(role)}\s+'([^']*)'", candidate, re.IGNORECASE
            )
            if candidate_match and candidate_match.group(1) == name:
                candidate_ref = re.search(
                    r"\[ref=((?:f\d+)?e\d+)\]", candidate, re.IGNORECASE
                )
                if candidate_ref and candidate_ref.group(1).lower() == str(ref).lower():
                    break
                ordinal += 1
        code = f"""async (page) => {{
          const role = {json.dumps(role)};
          const name = {json.dumps(name)};
          const wanted = {str(bool(checked)).lower()};
          let remaining = {ordinal};
          for (const frame of page.frames()) {{
            const locator = frame.getByRole(role, {{name, exact: true}});
            const count = await locator.count().catch(() => 0);
            if (remaining >= count) {{ remaining -= count; continue; }}
            const item = locator.nth(remaining);
            const result = await item.evaluate((el, wantedValue) => {{
              if (Boolean(el.checked) === wantedValue) return 'already-set';
              const label = el.labels && el.labels.length ? el.labels[0] :
                (el.id ? el.ownerDocument.querySelector('label[for=' + JSON.stringify(el.id) + ']') : null);
              if (label) label.click();
              else el.click();
              return Boolean(el.checked) === wantedValue ? 'set' : 'not-set';
            }}, wanted);
            if (result === 'not-set') throw new Error(`could not set ${{role}} ${{name}}`);
            return {{checked: wanted, role, name, strategy: 'dom-label', frame: frame.url()}};
          }}
          throw new Error(`requested ${{role}} ${{name}} occurrence not found`);
        }}"""
        response = self.run_code(code)
        return self._require_tool_success(response, "forced checkable control")

    @staticmethod
    def _json_result_payload(response: str) -> Any:
        """Extract a JSON value from Playwright MCP's rendered Result block."""
        text = str(response or "").strip()
        candidates = [text]
        if "### Result" in text:
            candidates.insert(0, text.split("### Result", 1)[1].strip())
        for candidate in candidates:
            try:
                value = json.loads(candidate)
                if isinstance(value, str):
                    value = json.loads(value)
                if isinstance(value, (list, dict)):
                    return value
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            for opener, closer in (("[", "]"), ("{", "}")):
                start = candidate.find(opener)
                end = candidate.rfind(closer)
                if start < 0 or end <= start:
                    continue
                try:
                    value = json.loads(candidate[start : end + 1])
                    if isinstance(value, str):
                        value = json.loads(value)
                    return value
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
        return None

    @staticmethod
    def _snapshot_form_controls(snapshot_text: str) -> list[dict[str, str]]:
        """Return actionable form controls in snapshot top-to-bottom order."""
        controls: list[dict[str, str]] = []
        pattern = re.compile(
            r'^\s*-\s*(textbox|searchbox|spinbutton|slider|combobox|listbox|checkbox|radio|switch)\s+"([^"]*)".*?\[ref=([^\]]+)\]',
            flags=re.IGNORECASE,
        )
        for line in str(snapshot_text or "").splitlines():
            match = pattern.search(line)
            if not match:
                continue
            role, name, ref = match.groups()
            controls.append(
                {
                    "role": role.lower(),
                    "name": name.strip(),
                    "ref": ref.strip(),
                    "snapshot": line.strip(),
                }
            )
        return controls

    def collect_form_ledger(self, snapshot_text: str = "") -> str:
        """Inspect values and statically exposed choices without mutating the page."""
        snapshot = str(snapshot_text or self._last_snapshot or "")
        controls = self._snapshot_form_controls(snapshot)
        if not controls:
            return ""
        payload = json.dumps(
            [{"ref": c["ref"], "role": c["role"], "name": c["name"]} for c in controls]
        )
        code = f"""async (page) => {{
          const specs = {payload};
          const norm = s => String(s || '').replace(/\\s+/g, ' ').trim();
          const placeholder = s => /^(select|select one|choose|choose one|please select|none)$/i.test(norm(s));
          const rows = [];
          for (const spec of specs) {{
            let target = null;
            let targetFrame = null;
            for (const frame of page.frames()) {{
              let loc = frame.getByRole(spec.role, {{name: spec.name, exact: true}});
              let count = await loc.count().catch(() => 0);
              if (!count && spec.name) {{
                loc = frame.getByRole(spec.role, {{name: spec.name, exact: false}});
                count = await loc.count().catch(() => 0);
              }}
              for (let i = 0; i < count; i++) {{
                if (await loc.nth(i).isVisible().catch(() => false)) {{ target = loc.nth(i); targetFrame = frame; break; }}
              }}
              if (target) break;
            }}
            if (!target) {{ rows.push({{...spec, status:'UNKNOWN', value:'', options:[]}}); continue; }}
            const invalid = await target.evaluate(el => el.getAttribute('aria-invalid') === 'true' || (typeof el.matches === 'function' && el.matches(':invalid'))).catch(() => false);
            let checked = false;
            if (['checkbox','radio','switch'].includes(spec.role)) checked = await target.isChecked().catch(() => false);
            const tag = await target.evaluate(el => String(el.tagName || '').toLowerCase()).catch(() => '');
            let value = await target.evaluate(el => String(('value' in el ? el.value : '') || el.getAttribute('aria-valuetext') || el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim()).catch(() => '');
            let options = [];
            if (tag === 'select') {{
              options = await target.locator('option').evaluateAll(opts => opts.map(o => String(o.textContent || '').replace(/\\s+/g, ' ').trim()).filter(Boolean)).catch(() => []);
              value = await target.locator('option:checked').innerText().catch(() => value);
            }} else if (['combobox','listbox'].includes(spec.role)) {{
              options = await target.locator('[role=option], option').allInnerTexts().catch(() => []);
              options = options.map(norm).filter(Boolean);
              const controlledId = await target.getAttribute('aria-controls').catch(() => '') ||
                await target.getAttribute('aria-owns').catch(() => '');
              if (!options.length && controlledId && targetFrame) {{
                const root = targetFrame.locator('[id=' + JSON.stringify(String(controlledId)) + ']');
                options = await root.locator('[role=option], option, li').allInnerTexts().catch(() => []);
              }}
            }}
            options = [...new Set(options.map(norm).filter(x => x && !placeholder(x)))].slice(0, 80);
            const empty = ['checkbox','radio','switch'].includes(spec.role) ? !checked : (!value || placeholder(value));
            rows.push({{...spec, status: invalid ? 'INVALID' : (empty ? 'EMPTY' : 'FILLED'), value: checked ? 'checked' : value, options}});
          }}
          return JSON.stringify(rows);
        }}"""
        response = self.run_code(code, timeout=30.0)
        self._require_tool_success(response, "MCP form ledger")
        rows = self._json_result_payload(response)
        by_ref = {
            str(row.get("ref") or ""): row
            for row in rows or []
            if isinstance(row, dict)
        }
        completed_values = {
            (str(verb).upper(), str(ref).lower()): str(value)
            for verb, ref, value in self._completed_value_actions
        }
        ledger: list[str] = []
        for index, control in enumerate(controls, 1):
            row = by_ref.get(control["ref"], {})
            status = str(row.get("status") or "UNKNOWN").upper()
            value = str(row.get("value") or "").strip()
            completed_value = completed_values.get(
                (
                    "SELECT" if control["role"] in ("combobox", "listbox") else "TYPE",
                    control["ref"].lower(),
                )
            )
            if completed_value:
                status = "FILLED"
                value = completed_value
            options = [
                str(item) for item in (row.get("options") or []) if str(item).strip()
            ]
            suffix = f" value={json.dumps(value, ensure_ascii=False)}" if value else ""
            if control["role"] in ("combobox", "listbox"):
                suffix += (
                    f" options={json.dumps(options, ensure_ascii=False)}"
                    if options
                    else " options_unavailable"
                )
            ledger.append(
                f"{index:02d} {status} [ref={control['ref']}] {control['role']} "
                f"{json.dumps(control['name'], ensure_ascii=False)}{suffix}"
            )
        return "\n".join(ledger)

    def select_custom_combobox(self, ref: str, value: str) -> str:
        """Select a value from a non-native React/Ant Design combobox.

        Playwright's browser_select_option only supports native <select>
        elements. Jobright and many ATS pages expose a readonly search input
        with role=combobox, so open it and click the exact visible option in
        the same Playwright MCP page/frame.
        """
        target_line = self.snapshot_line_for_ref(ref)
        target_match = re.search(
            r'-\s*(combobox|button|textbox|searchbox)\s+"([^"]*)"',
            target_line,
            flags=re.IGNORECASE,
        ) or re.search(
            r"-\s*(combobox|button|textbox|searchbox)\s+'([^']*)'",
            target_line,
            flags=re.IGNORECASE,
        )
        target_role = target_match.group(1).lower() if target_match else "combobox"
        target_name = target_match.group(2) if target_match else ""
        # Accessibility snapshots sometimes expose an unnamed combobox. A
        # role/name lookup cannot resolve it, but the MCP ref is authoritative:
        # open that exact control first, then choose from its visible options.
        preopened_by_ref = False
        pretyped_by_ref = False
        pretype_error = ""
        if not target_name:
            opened = self.click(ref)
            self._require_tool_success(opened, "browser_click unnamed combobox")
            preopened_by_ref = True
            # Unnamed autocomplete controls cannot be recovered by role/name
            # inside browser_run_code. Type through the authoritative MCP ref
            # first so the option list is filtered instead of scanning a huge
            # default city/country catalog.
            try:
                typed = self.type_text(ref, str(value or "").strip())
                self._require_tool_success(typed, "browser_type unnamed combobox")
                pretyped_by_ref = True
            except Exception as exc:
                pretype_error = str(exc)
        code = f"""async (page) => {{
          const wanted = {json.dumps(str(value or "").strip())};
          const targetRole = {json.dumps(target_role)};
          const targetName = {json.dumps(target_name)};
          const preopenedByRef = {json.dumps(preopened_by_ref)};
          const pretypedByRef = {json.dumps(pretyped_by_ref)};
          const pretypeError = {json.dumps(pretype_error)};
          if (!wanted) throw new Error('empty combobox option');
          const norm = s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
          const wantedNorm = norm(wanted);
          // A catalog pass or prior failed action may have left an unrelated
          // menu open. Close it before resolving the requested control.
          if (!preopenedByRef) await page.keyboard.press('Escape').catch(() => null);
          const emptyOption = text => {{
            const n = norm(text);
            return !n || n === 'select' || n === 'select one' ||
              n.startsWith('please select') || n.startsWith('no result') ||
              n.startsWith('no option') || n.startsWith('loading') ||
              n.startsWith('type to search') || n.startsWith('start typing');
          }};
          const clickFast = async item => {{
            try {{
              await item.evaluate(el => el.click());
            }} catch (_) {{
              await item.click({{force: true, timeout: 800}});
            }}
          }};
          const optionScore = text => {{
            const n = norm(text);
            if (!n || !wantedNorm) return 0;
            if (n === wantedNorm) return 100;
            if (n.startsWith(wantedNorm)) return 92;
            if (wantedNorm.startsWith(n) && n.length >= 3) return 86;
            if (n.includes(wantedNorm) && wantedNorm.length >= 3) return 78;
            if (wantedNorm.includes(n) && n.length >= 3) return 70;
            const tw = new Set(n.match(/[a-z0-9]+/g) || []);
            const ww = new Set(wantedNorm.match(/[a-z0-9]+/g) || []);
            let overlap = 0;
            for (const token of ww) if (tw.has(token)) overlap++;
            return overlap ? 45 + Math.min(30, overlap * 10) : 0;
          }};
          const visibleOptions = async (frame, allowUniqueFiltered=false, rootSelector='') => {{
            const optionSelector = '[role=option]:visible, .ant-select-item-option:visible, [class*=option]:visible, li:visible';
            const options = rootSelector
              ? frame.locator(rootSelector).locator(optionSelector)
              : frame.locator(optionSelector);
            const count = await options.count().catch(() => 0);
            const candidates = [];
            for (let i = 0; i < Math.min(count, 250); i++) {{
              const item = options.nth(i);
              const text = String(await item.innerText().catch(() => '')).trim();
              if (!text || emptyOption(text)) continue;
              candidates.push({{item, text, score: optionScore(text), index: i}});
            }}
            if (!candidates.length) return null;
            const exact = candidates.filter(c => norm(c.text) === wantedNorm);
            if (exact.length) {{
              await clickFast(exact[0].item);
              return {{selected: true, wanted, text: exact[0].text, strategy: 'exact-visible-option', frame: frame.url()}};
            }}
            let bestScore = 0;
            for (const c of candidates) bestScore = Math.max(bestScore, c.score || 0);
            const best = candidates.filter(c => c.score === bestScore);
            if (bestScore >= 70 && best.length === 1) {{
              await clickFast(best[0].item);
              return {{selected: true, wanted, text: best[0].text, strategy: 'unique-visible-option', score: bestScore, frame: frame.url()}};
            }}
            if (bestScore >= 70 && best.length > 1) {{
              throw new Error(`ambiguous combobox option ${{wanted}}; matches: ${{best.slice(0, 8).map(c => c.text).join(' | ')}}`);
            }}
            if (allowUniqueFiltered && candidates.length === 1) {{
              await clickFast(candidates[0].item);
              return {{selected: true, wanted, text: candidates[0].text, strategy: 'unique-filtered-option', frame: frame.url()}};
            }}
            return null;
          }};
          const waitForVisibleOption = async (
            frame, allowUniqueFiltered=false, rootSelector='', attempts=4
          ) => {{
            for (let attempt = 0; attempt < attempts; attempt++) {{
              const picked = await visibleOptions(
                frame, allowUniqueFiltered, rootSelector
              );
              if (picked) return picked;
              if (attempt + 1 < attempts) await page.waitForTimeout(160);
            }}
            return null;
          }};
          let target = null;
          let targetFrame = null;
          if (preopenedByRef) {{
            for (const optionFrame of page.frames()) {{
              const picked = await waitForVisibleOption(
                optionFrame, pretypedByRef, '', pretypedByRef ? 8 : 6
              );
              if (picked) return {{...picked, openedByRef: true, verifiedTarget: true}};
            }}
            throw new Error(`visible option ${{wanted}} not found after opening exact MCP ref` +
              (pretypeError ? `; MCP ref typing failed: ${{pretypeError}}` : ''));
          }}
          for (const frame of page.frames()) {{
            if (targetName) {{
              const byRole = frame.getByRole(targetRole, {{name: targetName, exact: true}});
              const count = await byRole.count().catch(() => 0);
              for (let i = 0; i < count; i++) {{
                if (await byRole.nth(i).isVisible().catch(() => false)) {{
                  target = byRole.nth(i);
                  targetFrame = frame;
                  break;
                }}
              }}
            }}
            if (target) break;
          }}
          if (!target || !targetFrame) throw new Error(`requested dropdown ${{targetName || targetRole}} not found; refusing focused/global fallback`);
          const landedValue = async () => target.evaluate(el => {{
            const container = el.closest('.select2-container,[class*=select],[role=combobox]') || el.parentElement;
            return [('value' in el ? el.value : ''), el.getAttribute('aria-valuetext') || '',
              el.innerText || '', el.textContent || '',
              container && (container.innerText || container.textContent) || ''].join(' ');
          }}).catch(() => '');
          const verifyPicked = async picked => {{
            await page.waitForTimeout(35);
            const landed = norm(await landedValue());
            if (!landed.includes(wantedNorm)) {{
              throw new Error(`option ${{wanted}} was clicked but did not land on requested dropdown ${{targetName}}`);
            }}
            return {{...picked, target: targetName, verifiedTarget: true}};
          }};
          const tag = await target.evaluate(el => (el.tagName || '').toLowerCase()).catch(() => '');
          if (tag === 'select') {{
            const optionData = await target.locator('option').evaluateAll(opts =>
              opts.map(o => ({{label: String(o.textContent || '').trim(), value: String(o.value || '')}}))
            ).catch(() => []);
            const exact = optionData.find(o => norm(o.label) === wantedNorm || norm(o.value) === wantedNorm);
            if (!exact) throw new Error(`native select option ${{wanted}} not found on requested dropdown`);
            await target.selectOption({{value: exact.value}});
            return verifyPicked({{selected: true, wanted, text: exact.label, strategy: 'native-select-fast', frame: targetFrame.url()}});
          }}
          await clickFast(target);
          const controlledId = await target.getAttribute('aria-controls').catch(() => '') ||
            await target.getAttribute('aria-owns').catch(() => '');
          if (controlledId) {{
            const controlledSelector = '[id=' + JSON.stringify(String(controlledId)) + ']';
            const picked = await waitForVisibleOption(
              targetFrame, false, controlledSelector, 4
            );
            if (picked) return verifyPicked(picked);
          }}
          for (const optionFrame of page.frames()) {{
            const picked = await waitForVisibleOption(optionFrame, false, '', 3);
            if (picked) return verifyPicked(picked);
          }}
          if (await target.isEditable().catch(() => false)) {{
            await target.fill(wanted).catch(async () => {{
              await target.press('Control+A').catch(() => {{}});
              await target.pressSequentially(wanted, {{delay: 20}});
            }});
            for (const optionFrame of page.frames()) {{
              const picked = await waitForVisibleOption(optionFrame, true, '', 5);
              if (picked) return verifyPicked(picked);
            }}
          }}
          throw new Error(`visible option ${{wanted}} not found in any frame after opening/typing; need fresh MCP snapshot`);
        }}"""
        response = self.run_code(code)
        return self._require_tool_success(response, "custom combobox selection")

    # ── Core: drag ────────────────────────────────────────────────────

    def drag(self, start_target: str, end_target: str) -> str:
        """Drag from one element to another."""
        return self._call_text(
            "browser_drag",
            {
                "startTarget": start_target,
                "startElement": start_target,
                "endTarget": end_target,
                "endElement": end_target,
            },
        )

    # ── Core: scroll (via press_key) ──────────────────────────────────

    def scroll(self, direction: str = "down") -> str:
        """Scroll the page."""
        raw = str(direction or "down").strip().lower()
        direction_name, _, amount_text = raw.partition(":")
        if amount_text:
            try:
                amount = max(1, min(5000, int(amount_text)))
            except ValueError:
                amount = 800
            delta = amount if direction_name != "up" else -amount
            return self.run_code(f"await page.mouse.wheel(0, {delta});")
        key = "ArrowUp" if direction_name == "up" else "ArrowDown"
        return self.press_key(key)

    # ── Core: reload ──────────────────────────────────────────────────

    def reload(self) -> str:
        """Reload the current page."""
        return self._call_text("browser_reload", {})

    # ── Core: resize ──────────────────────────────────────────────────

    def resize(self, width: int, height: int) -> str:
        """Resize the browser window."""
        return self._call_text("browser_resize", {"width": width, "height": height})

    # ── Core: dialog ──────────────────────────────────────────────────

    def handle_dialog(self, accept: bool = True, prompt_text: str = "") -> str:
        """Handle a dialog (accept or dismiss)."""
        args: dict[str, Any] = {"accept": accept}
        if prompt_text:
            args["promptText"] = prompt_text
        return self._call_text("browser_handle_dialog", args)

    # ── Core: console ─────────────────────────────────────────────────

    def console_messages(self, level: str = "info", all_msgs: bool = False) -> str:
        """Get console messages."""
        return self._call_text(
            "browser_console_messages",
            {"level": level, "all": all_msgs},
        )

    # ── Core: network ─────────────────────────────────────────────────

    def network_requests(self, static: bool = False, filter: str = "") -> str:
        """List network requests."""
        args: dict[str, Any] = {"static": static}
        if filter:
            args["filter"] = filter
        return self._call_text("browser_network_requests", args)

    # ── Core: cookies ─────────────────────────────────────────────────

    def cookie_list(self, domain: str = "") -> str:
        """List cookies."""
        args: dict[str, Any] = {}
        if domain:
            args["domain"] = domain
        return self._call_text("browser_cookie_list", args)

    def cookie_set(
        self,
        name: str,
        value: str,
        domain: str = "",
        path: str = "",
    ) -> str:
        """Set a cookie."""
        args: dict[str, Any] = {"name": name, "value": value}
        if domain:
            args["domain"] = domain
        if path:
            args["path"] = path
        return self._call_text("browser_cookie_set", args)

    def cookie_delete(self, name: str) -> str:
        """Delete a cookie by name."""
        return self._call_text("browser_cookie_delete", {"name": name})

    def cookie_clear(self) -> str:
        """Clear all cookies."""
        return self._call_text("browser_cookie_clear", {})

    # ── Core: localStorage ────────────────────────────────────────────

    def localStorage_list(self) -> str:
        return self._call_text("browser_localstorage_list", {})

    def localStorage_get(self, key: str) -> str:
        return self._call_text("browser_localstorage_get", {"key": key})

    def localStorage_set(self, key: str, value: str) -> str:
        return self._call_text("browser_localstorage_set", {"key": key, "value": value})

    def localStorage_delete(self, key: str) -> str:
        return self._call_text("browser_localstorage_delete", {"key": key})

    def localStorage_clear(self) -> str:
        return self._call_text("browser_localstorage_clear", {})

    # ── Core: run_code_unsafe ─────────────────────────────────────────

    def run_code(self, code: str, timeout: float = 12.0, max_retries: int = 0) -> str:
        """Run one Playwright snippet without blindly replaying side effects.

        A lost stdio response does not prove the page-side code failed. Retrying
        an unsafe snippet can click, navigate, upload, or fill twice, and the old
        3 x 60 second retry policy froze the main apply loop for minutes. Callers
        may opt into a longer timeout, but unsafe calls are single-attempt by
        default.

        User 2026-09-10: default 20s -> 12s. Every observed 20s stall in live
        runs still succeeded page-side (verified by follow-up snapshot); the
        unknown-outcome path already treats transport timeouts as
        verify-via-snapshot. Explicit per-call timeouts (75s session import,
        30s wheels, tab settle) are untouched.
        """
        try:
            return self._call_text(
                "browser_run_code_unsafe",
                {"code": code},
                timeout=timeout,
                max_retries=max_retries,
            )
        except TypeError as exc:
            # Preserve compatibility with focused tests/embedders that replace
            # _call_text with the historical three-argument callable.
            if "max_retries" not in str(exc):
                raise
            return self._call_text(
                "browser_run_code_unsafe", {"code": code}, timeout=timeout
            )

    # ── Core: pdf ─────────────────────────────────────────────────────

    def pdf_save(self, filename: str = "") -> str:
        """Save the page as PDF."""
        args: dict[str, Any] = {}
        if filename:
            args["filename"] = filename
        return self._call_text("browser_pdf_save", args)

    # ── Legacy compat: iframe switching (Playwright traverses iframes
    #    automatically in snapshot — this is a no-op wrapper) ───────────

    def switch_to_frame(self, index: int = 0) -> str:
        """No-op — Playwright traverses iframes in snapshot automatically."""
        log.info("[mcp] switch_to_frame: no-op (Playwright handles iframes)")
        return "ok"

    def switch_to_default_frame(self) -> str:
        """No-op — Playwright traverses iframes in snapshot automatically."""
        return "ok"

    def auto_enter_iframe(self) -> bool:
        """No-op — Playwright snapshot traverses iframes automatically."""
        log.info("[mcp] auto_enter_iframe: no-op (Playwright handles iframes)")
        return False

    # ── execute_actions: runs (verb, ref, value) tuples ───────────────

    def execute_actions(
        self, actions: list[tuple[str, str, str]], log_fn=print
    ) -> tuple[list[str], list[str]]:
        """Execute (verb, ref, value) actions via Playwright MCP.

        Returns (done_items, rejected_items). Each item includes the actual
        MCP response text so the LLM can see what happened.
        """
        done: list[str] = []
        rej: list[str] = []

        def remaining_refs_were_invalidated(after_index: int) -> bool:
            remaining_refs = [
                str(next_ref or "").lower()
                for next_verb, next_ref, _next_value in actions[after_index + 1 :]
                if next_verb in {"CLICK", "CHECK", "TYPE", "SELECT", "UPLOAD"}
                and str(next_ref or "").strip()
            ]
            if not remaining_refs:
                return False
            try:
                fresh_snapshot = self.snapshot()
            except Exception as exc:
                log_fn(
                    "  MCP REF CHECK: fresh snapshot unavailable after click; "
                    f"continuing batch ({exc})"
                )
                return False
            missing = [
                candidate
                for candidate in remaining_refs
                if not self.snapshot_line_for_ref(candidate, fresh_snapshot)
            ]
            if not missing:
                return False
            log_fn(
                "  MCP BARRIER: click re-rendered the page and invalidated "
                f"{len(missing)} remaining ref(s): {', '.join(missing[:5])}"
            )
            return True

        bulk_runs: dict[int, tuple[int, list[dict[str, str]]]] = {}
        has_bulk_tool = any(
            str(tool.get("name") or "") == "browser_fill_form" for tool in self._tools
        )
        if has_bulk_tool:
            index = 0
            while index < len(actions):
                fields: list[dict[str, str]] = []
                end = index
                while end < len(actions):
                    field = self._bulk_form_field(actions[end])
                    if field is None:
                        break
                    fields.append(field)
                    end += 1
                if len(fields) >= 2:
                    bulk_runs[index] = (end, fields)
                    index = end
                else:
                    index += 1

        bulk_completed: set[int] = set()
        for action_index, (verb, ref, value) in enumerate(actions):
            if action_index in bulk_completed:
                continue
            if action_index in bulk_runs:
                bulk_end, bulk_fields = bulk_runs[action_index]
                try:
                    log_fn(
                        f"  MCP BATCH: filling {len(bulk_fields)} consecutive "
                        "fields with one browser_fill_form call"
                    )
                    bulk_response = self.fill_form(bulk_fields)
                    self._require_tool_success(bulk_response, "browser_fill_form batch")
                    for completed_index in range(action_index, bulk_end):
                        completed_verb, completed_ref, completed_value = actions[
                            completed_index
                        ]
                        bulk_completed.add(completed_index)
                        if completed_verb in ("TYPE", "SELECT"):
                            self._completed_value_actions.add(
                                (
                                    completed_verb,
                                    completed_ref,
                                    completed_value,
                                )
                            )
                        done.append(
                            f"{completed_verb} {completed_ref} "
                            f'"{completed_value[:30]}" → BATCH_OK'
                        )
                    log_fn(
                        f"  MCP BATCH: {len(bulk_fields)} fields completed "
                        "in one tool round trip"
                    )
                    continue
                except Exception as bulk_exc:
                    # Playwright executes fill_form sequentially; a custom
                    # combobox can fail after earlier fields landed. Fall back
                    # to idempotent individual operations so already-filled
                    # values are harmless and set_checked never toggles off.
                    log_fn(
                        f"  MCP BATCH: native bulk fill failed ({bulk_exc}); "
                        "retrying this run with verified individual tools"
                    )
            try:
                _value_fingerprint = (verb, ref, value)
                if (
                    verb in ("TYPE", "SELECT")
                    and _value_fingerprint in self._completed_value_actions
                ):
                    done.append(
                        f'{verb} {ref} "{value[:30]}" → ALREADY_COMPLETED; '
                        "continue below this field"
                    )
                    continue
                if verb in ("DONE", "STOP"):
                    done.append("STOP")
                    break
                if verb == "STUCK":
                    done.append("STUCK")
                    break
                _resp = ""  # actual MCP tool response
                if verb == "SCROLL":
                    _resp = self.scroll(value.lower() if value else "down")
                    self._require_tool_success(_resp, "browser_scroll")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"SCROLL {value} → {_short}")
                    continue
                if verb == "PRESS":
                    _resp = self.press_key(value or "Enter")
                    self._require_tool_success(_resp, "browser_press_key")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"PRESS {value} → {_short}")
                    continue
                if verb == "NAVIGATE":
                    _resp = self.navigate(value or ref)
                    self._require_tool_success(_resp, "browser_navigate")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"NAVIGATE → {_short}")
                    self._last_snapshot = ""
                    log_fn("  MCP BARRIER: navigation invalidated all remaining refs")
                    break
                if verb == "OPEN_TAB":
                    _resp = self.tabs(action="new", url=value or ref)
                    self._require_tool_success(_resp, "browser_tabs new")
                    done.append(f"OPEN_TAB → {str(_resp)[:100] if _resp else 'OK'}")
                    self._last_snapshot = ""
                    break
                if verb == "NAVIGATE_BACK":
                    _resp = self.navigate_back()
                    self._require_tool_success(_resp, "browser_navigate_back")
                    done.append(
                        f"NAVIGATE_BACK → {str(_resp)[:100] if _resp else 'OK'}"
                    )
                    self._last_snapshot = ""
                    break
                if verb == "SWITCH_TAB":
                    try:
                        idx = int(ref) - 1
                        _resp = self.switch_to_tab(idx)
                        self._require_tool_success(_resp, "browser_tabs")
                        _short = str(_resp)[:100] if _resp else "OK"
                        done.append(f"SWITCH_TAB {ref} → {_short}")
                        self._last_snapshot = ""
                    except Exception as exc:
                        rej.append(f"SWITCH_TAB {ref}: {exc}")
                    break
                if verb == "RELOAD":
                    _resp = self.reload()
                    self._require_tool_success(_resp, "browser_reload")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"RELOAD → {_short}")
                    self._last_snapshot = ""
                    log_fn("  MCP BARRIER: reload invalidated all remaining refs")
                    break
                if verb == "CLOSE_TAB":
                    idx = int(ref) - 1 if str(ref).strip() else 0
                    _resp = self.tabs(action="close", index=idx)
                    self._require_tool_success(_resp, "browser_tabs close")
                    done.append(f"CLOSE_TAB {ref or 'current'} → {str(_resp)[:100]}")
                    self._last_snapshot = ""
                    break
                if verb == "TABS":
                    payload = json.loads(value or "{}")
                    action = str(payload.get("action") or "list").lower()
                    idx = int(ref) if str(ref).strip() else 0
                    _resp = self.tabs(
                        action=action, index=idx, url=str(payload.get("url") or "")
                    )
                    self._require_tool_success(_resp, "browser_tabs")
                    done.append(
                        f"TABS {action} → {str(_resp)[:100] if _resp else 'OK'}"
                    )
                    if action != "list":
                        self._last_snapshot = ""
                        break
                    continue
                if verb == "WAIT":
                    try:
                        wait_seconds = float(value) if value else 0
                    except (TypeError, ValueError):
                        wait_seconds = 0
                    _resp = self.wait_for(text=ref, time_s=wait_seconds)
                    self._require_tool_success(_resp, "browser_wait_for")
                    done.append(f"WAIT → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "FIND":
                    _resp = self.find(text=value)
                    self._require_tool_success(_resp, "browser_find")
                    done.append(f"FIND → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "EVALUATE":
                    _resp = self.evaluate(value, target=ref)
                    self._require_tool_success(_resp, "browser_evaluate")
                    done.append(f"EVALUATE → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "SCREENSHOT":
                    _resp = self.take_screenshot()
                    self._require_tool_success(_resp, "browser_take_screenshot")
                    done.append("SCREENSHOT captured locally (not sent to Gemini)")
                    continue
                if verb == "RESIZE":
                    _resp = self.resize(int(ref), int(value))
                    self._require_tool_success(_resp, "browser_resize")
                    done.append(f"RESIZE {ref}x{value} → OK")
                    continue
                if verb == "HANDLE_DIALOG":
                    payload = json.loads(value or "{}")
                    _resp = self.handle_dialog(
                        accept=bool(payload.get("accept", True)),
                        prompt_text=str(payload.get("promptText") or ""),
                    )
                    self._require_tool_success(_resp, "browser_handle_dialog")
                    done.append(f"DIALOG → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "CONSOLE_MESSAGES":
                    _resp = self.console_messages(level=value or "info")
                    self._require_tool_success(_resp, "browser_console_messages")
                    done.append(f"CONSOLE → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "NETWORK_REQUESTS":
                    _resp = self.network_requests(filter=value)
                    self._require_tool_success(_resp, "browser_network_requests")
                    done.append(f"NETWORK → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb.startswith("COOKIE_"):
                    payload = json.loads(value or "{}")
                    if verb == "COOKIE_LIST":
                        _resp = self.cookie_list(
                            domain=str(payload.get("domain") or "")
                        )
                    elif verb == "COOKIE_SET":
                        _resp = self.cookie_set(
                            name=str(payload.get("name") or ""),
                            value=str(payload.get("value") or ""),
                            domain=str(payload.get("domain") or ""),
                            path=str(payload.get("path") or ""),
                        )
                    elif verb == "COOKIE_DELETE":
                        _resp = self.cookie_delete(str(payload.get("name") or ""))
                    else:
                        _resp = self.cookie_clear()
                    self._require_tool_success(_resp, f"browser_{verb.lower()}")
                    done.append(f"{verb} → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb.startswith("LOCALSTORAGE_"):
                    payload = json.loads(value or "{}")
                    if verb == "LOCALSTORAGE_LIST":
                        _resp = self.localStorage_list()
                    elif verb == "LOCALSTORAGE_GET":
                        _resp = self.localStorage_get(str(payload.get("key") or ""))
                    elif verb == "LOCALSTORAGE_SET":
                        _resp = self.localStorage_set(
                            str(payload.get("key") or ""),
                            str(payload.get("value") or ""),
                        )
                    elif verb == "LOCALSTORAGE_DELETE":
                        _resp = self.localStorage_delete(str(payload.get("key") or ""))
                    else:
                        _resp = self.localStorage_clear()
                    self._require_tool_success(_resp, f"browser_{verb.lower()}")
                    done.append(f"{verb} → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "RUN_CODE":
                    _resp = self.run_code(value)
                    self._require_tool_success(_resp, "browser_run_code_unsafe")
                    done.append(f"RUN_CODE → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "PDF_SAVE":
                    _resp = self.pdf_save(value)
                    self._require_tool_success(_resp, "browser_pdf_save")
                    done.append(f"PDF_SAVE → {str(_resp)[:100] if _resp else 'OK'}")
                    continue
                if verb == "DRAG":
                    start_ref, separator, end_ref = str(ref).partition(",")
                    if not separator or not start_ref or not end_ref:
                        rej.append(f"DRAG {ref}: start/end refs required")
                        continue
                    _resp = self.drag(start_ref, end_ref)
                    self._require_tool_success(_resp, "browser_drag")
                    done.append(f"DRAG {start_ref} → {end_ref}: OK")
                    continue
                if not ref:
                    rej.append(f"{verb}: no ref")
                    continue

                if verb == "TYPE":
                    _target_line = self.snapshot_line_for_ref(ref, self._last_snapshot)
                    _typed_value = self._normalize_native_date_value(
                        _target_line, value
                    )
                    if _typed_value != value:
                        log_fn(
                            f"  TYPE {ref}: normalized date {value!r} -> "
                            f"{_typed_value!r} for Playwright"
                        )
                    _resp = self.type_text(ref, _typed_value)
                    _short = str(_resp)[:100] if _resp else "OK"
                    _type_ok = not bool(self._tool_error(_resp))
                    # ── Fallback: if ref is a label/wrapper (not an actual
                    # input), click it first to focus the associated input,
                    # then retry TYPE.  Playwright's accessibility tree gives
                    # refs to labels, headings, and container divs — not just
                    # inputs.  browser_type requires <input>/<textarea>/<select>.
                    _err_lower = str(_resp).lower()
                    if "error" in _err_lower and (
                        "not an <input" in _err_lower
                        or "not an input" in _err_lower
                        or "element is not" in _err_lower
                    ):
                        _target_line = self.snapshot_line_for_ref(ref)
                        _target_role = re.match(
                            r"^-\s*(button|link|checkbox|radio|heading)\b",
                            _target_line.lower(),
                        )
                        if _target_role or self.is_file_input_ref(
                            ref, self._last_snapshot
                        ):
                            _reason = (
                                f"TYPE target is {_target_role.group(1)}"
                                if _target_role
                                else "TYPE target is a file-upload control"
                            )
                            rej.append(f'TYPE {ref} "{value[:30]}": {_reason}')
                            log_fn(
                                f"  REJECT TYPE {ref}: {_reason}; refusing to "
                                "click a non-text control as a typing fallback"
                            )
                            continue
                        log_fn(
                            f"  TYPE {ref}: target is not an input, "
                            f"clicking to focus then using JS fallback..."
                        )
                        try:
                            self.click(ref)
                            time.sleep(0.3)
                            _resp2 = self.type_text(ref, value)
                            _short = str(_resp2)[:100] if _resp2 else "OK"
                            _err2 = str(_resp2).lower()
                            _type_ok = not bool(self._tool_error(_resp2))
                            # If retry also failed, use JS evaluate to find
                            # the focused/nearby input and set its value
                            # directly.  This handles custom React/Angular
                            # input components where the a11y tree ref points
                            # to a label/wrapper, not the actual <input>.
                            if "error" in _err2 and (
                                "not an <input" in _err2
                                or "not an input" in _err2
                                or "element is not" in _err2
                            ):
                                log_fn(
                                    f"  TYPE {ref}: JS fallback — "
                                    f"setting value via evaluate..."
                                )
                                _escaped_val = json.dumps(value)
                                # IMPORTANT: keep CSS selectors in ONE string
                                # each so Python implicit concat doesn't break
                                # JS string literals (unterminated quote bug).
                                # Strategy: (1) check activeElement, (2) check
                                # label[for] association, (3) find closest visible
                                # input in the same form/container, (4) fallback
                                # to first empty visible input on page.
                                _js = (
                                    "(() => {"
                                    "  const focused = document.activeElement;"
                                    "  const INP_SEL ="
                                    "    'input:not([type=hidden]):not([type=file]):not([type=checkbox]):not([type=radio]):not([type=submit]):not([type=button]),"
                                    "    textarea,[contenteditable=true],"
                                    "    [role=textbox],[role=combobox],"
                                    "    [role=searchbox],[role=spinbutton]';"
                                    "  const findUp = (el) => {"
                                    "    for (let i = 0; i < 10 && el; i++) {"
                                    "      const inp = el.querySelector(INP_SEL);"
                                    "      if (inp) return inp;"
                                    "      el = el.parentElement;"
                                    "    }"
                                    "    return null;"
                                    "  };"
                                    "  // 1. Try focused element ancestry"
                                    "  let t = findUp(focused);"
                                    "  // 2. Try label[for] — click may have"
                                    "  // activated a <label> whose 'for' points"
                                    "  // to an input id"
                                    "  if (!t && focused && focused.tagName === 'LABEL') {"
                                    "    const forId = focused.getAttribute('for');"
                                    "    if (forId) {"
                                    "      t = document.getElementById(forId);"
                                    "      if (t) t = t;"
                                    "    }"
                                    "    // Also try the label's own form elements"
                                    "    if (!t) t = focused.querySelector(INP_SEL);"
                                    "  }"
                                    "  // 3. Walk up from focused to find nearest"
                                    "  // form container, then find first empty input"
                                    "  let container = t ? null : focused;"
                                    "  for (let i = 0; i < 15 && container; i++) {"
                                    "    if (container.tagName === 'FORM'"
                                    "        || container.getAttribute('role') === 'form'"
                                    "        || container.classList.contains('field-group')"
                                    "        || container.classList.contains('form-group')"
                                    "        || container.classList.contains('form-field')) {"
                                    "      break;"
                                    "    }"
                                    "    container = container.parentElement;"
                                    "  }"
                                    "  if (!t && container) {"
                                    "    const inputs = container.querySelectorAll(INP_SEL);"
                                    "    for (const inp of inputs) {"
                                    "      const r = inp.getBoundingClientRect();"
                                    "      if (r.width > 0 && r.height > 0) {"
                                    "        t = inp;"
                                    "        break;"
                                    "      }"
                                    "    }"
                                    "  }"
                                    "  // 4. Last resort: first visible empty input"
                                    "  // on the entire page"
                                    "  const all = t ? [] : document.querySelectorAll(INP_SEL);"
                                    "  for (const inp of all) {"
                                    "    const r = inp.getBoundingClientRect();"
                                    "    if (r.width > 0 && r.height > 0"
                                    "        && !inp.value) {"
                                    "      t = inp;"
                                    "      break;"
                                    "    }"
                                    "  }"
                                    "  if (!t) return 'no-input-found';"
                                    "  const nativeSet = Object.getOwnPropertyDescriptor("
                                    "    window.HTMLInputElement.prototype,'value'"
                                    "  ) || Object.getOwnPropertyDescriptor("
                                    "    window.HTMLTextAreaElement.prototype,'value'"
                                    "  );"
                                    "  if (nativeSet && nativeSet.set) {"
                                    "    nativeSet.set.call(t, " + _escaped_val + ");"
                                    "  } else {"
                                    "    t.value = " + _escaped_val + ";"
                                    "  }"
                                    "  t.dispatchEvent(new Event('input',"
                                    "    {bubbles:true}));"
                                    "  t.dispatchEvent(new Event('change',"
                                    "    {bubbles:true}));"
                                    "  t.focus();"
                                    "  return 'ok-global';"
                                    "})()"
                                )
                                _eval_resp = self._call_text(
                                    "browser_evaluate", {"function": _js}
                                )
                                _eval_str = str(_eval_resp or "")
                                if "no-input-found" in _eval_str:
                                    _short = (
                                        f"JS fallback: no input found near ref {ref}"
                                    )
                                    _type_ok = False
                                    log_fn(f"  TYPE {ref}: {_short}")
                                elif (
                                    "Error" in _eval_str or "error" in _eval_str.lower()
                                ):
                                    _short = f"JS fallback error: {_eval_str[:80]}"
                                    _type_ok = False
                                    log_fn(f"  TYPE {ref}: {_short}")
                                else:
                                    _short = f"JS-set OK via evaluate"
                                    _type_ok = True
                                    log_fn(f"  TYPE {ref}: {_short}")
                        except Exception as _type_exc:
                            _short = f"fallback exception: {_type_exc}"
                            _type_ok = False
                    if _type_ok:
                        self._completed_value_actions.add(_value_fingerprint)
                        done.append(f'{verb} {ref} "{value[:30]}" → {_short}')
                    else:
                        rej.append(f'{verb} {ref} "{value[:30]}": {_short}')
                elif verb == "CLICK":
                    # ── FILE INPUT INTERCEPT ──
                    # If this click targets a file/upload input, use browser_drop
                    # instead to bypass the native file chooser dialog entirely.
                    # The native file chooser blocks browser_snapshot (Playwright MCP
                    # returns "modal state" error) and can time out between turns.
                    _is_file = self.is_file_input_ref(ref, self._last_snapshot)
                    if _is_file and (self._upload_paths or self._resume_path):
                        _file_kind = self.upload_kind_for_ref(ref, self._last_snapshot)
                        _file_path = (
                            self._upload_paths.get(_file_kind) or self._resume_path
                        )
                        if not _file_path or not os.path.isfile(_file_path):
                            rej.append(
                                f"UPLOAD_FILE {ref}: no {_file_kind} file is configured"
                            )
                            continue
                        log_fn(
                            f"  CLICK {ref}: detected file input → "
                            f"uploading {_file_kind} without leaving a chooser open"
                        )
                        try:
                            _resp = self.upload_to_ref(
                                [_file_path],
                                ref,
                                element_desc=f"{_file_kind} upload",
                                kind=_file_kind,
                                log_fn=log_fn,
                            )
                            _short = str(_resp)[:100] if _resp else "OK"
                            done.append(f"UPLOAD_FILE {ref} → {_short}")
                        except Exception as _upload_exc:
                            rej.append(f"UPLOAD_FILE {ref}: {_upload_exc}")
                            log_fn(f"  ERROR UPLOAD_FILE {ref}: {_upload_exc}")
                    else:
                        _target_line_before_click = self.snapshot_line_for_ref(ref)
                        if re.search(
                            r"^\s*-\s*radio\b",
                            _target_line_before_click,
                            flags=re.IGNORECASE,
                        ):
                            try:
                                _resp = self.force_set_checked_accessible_ref(
                                    ref, True, _target_line_before_click
                                )
                                done.append(
                                    f"CLICK {ref} → radio checked through associated label: "
                                    f"{str(_resp)[:100]}"
                                )
                            except Exception as _radio_exc:
                                rej.append(
                                    f"CLICK {ref}: radio label path failed: {_radio_exc}"
                                )
                            if remaining_refs_were_invalidated(action_index):
                                break
                            continue
                        _opens_dropdown = bool(
                            re.search(
                                r"^-\s*(?:combobox|listbox)\b",
                                _target_line_before_click,
                                flags=re.IGNORECASE,
                            )
                        )
                        # Listing tabs before and after every checkbox/field click
                        # adds two MCP round trips. Only navigation-like controls
                        # can reasonably create a new page, so keep tab discovery
                        # for those and execute ordinary controls immediately.
                        _may_open_tab = bool(
                            re.search(
                                r"^-\s*link\b|\b(?:apply|continue\s+with|"
                                r"sign\s*(?:in|up)|log\s*in|open\s+position|"
                                r"get\s+started)\b",
                                _target_line_before_click,
                                flags=re.IGNORECASE,
                            )
                        )
                        if _may_open_tab:
                            try:
                                _tabs_before_click = self.list_tab_entries()
                            except Exception:
                                _tabs_before_click = []
                        else:
                            _tabs_before_click = []
                        # User 2026-09-09: combobox/listbox triggers (ant-design
                        # readonly inputs especially) ALWAYS time out the
                        # normal browser_click (5s) then recover via forced
                        # click anyway. Go forced FIRST and save the timeout.
                        if _opens_dropdown:
                            try:
                                _forced = self.force_click_accessible_ref(
                                    ref, _target_line_before_click
                                )
                                _short = str(_forced)[:100] if _forced else "OK"
                                done.append(
                                    f"CLICK {ref} → forced-first combobox open: {_short}"
                                )
                                log_fn(
                                    f"  CLICK {ref}: combobox — forced-first open "
                                    "(skipped 5s normal-click timeout)"
                                )
                            except Exception as _force_exc:
                                try:
                                    _resp = self.click(ref)
                                    self._require_tool_success(
                                        _resp, "browser_click dropdown"
                                    )
                                    _short = str(_resp)[:100] if _resp else "OK"
                                    done.append(
                                        f"CLICK {ref} → normal combobox open after "
                                        f"forced-first failed: {_short}"
                                    )
                                    log_fn(
                                        f"  CLICK {ref}: forced-first failed; "
                                        "normal MCP click opened the dropdown"
                                    )
                                except Exception as _click_exc:
                                    rej.append(
                                        f"CLICK {ref}: forced-first failed: "
                                        f"{_force_exc}; normal click failed: {_click_exc}"
                                    )
                                    log_fn(
                                        f"  ERROR CLICK {ref}: forced-first={_force_exc}; "
                                        f"normal={_click_exc}"
                                    )
                            self._last_snapshot = ""
                            if action_index + 1 < len(actions):
                                log_fn(
                                    "  MCP BARRIER: dropdown opened; capture its exact "
                                    "options before executing remaining actions"
                                )
                            break
                        try:
                            _resp = self.click(ref)
                            self._require_tool_success(_resp, "browser_click")
                            _short = str(_resp)[:100] if _resp else "OK"
                            _new_tab = (
                                self.activate_new_tab_if_opened(
                                    _tabs_before_click, settle_seconds=0.15
                                )
                                if _may_open_tab
                                else None
                            )
                            if _new_tab:
                                _tab_url = str(_new_tab.get("url", "") or "")
                                _short += (
                                    f"; opened and switched to MCP tab "
                                    f"{_new_tab.get('index')}: {_tab_url[:100]}"
                                )
                                log_fn(
                                    f"  CLICK {ref}: new MCP tab detected; switched "
                                    f"to tab {_new_tab.get('index')} ({_tab_url[:120]})"
                                )
                                # User 2026-09-10: the new page (often a
                                # login wall) needs LOAD time before the
                                # next snapshot — otherwise Gemini sees an
                                # empty DOM and reports "did not navigate".
                                try:
                                    _settled = self.wait_for_tab_settled(timeout_s=10.0)
                                    log_fn(f"  new tab settled: {_settled}")
                                except Exception:
                                    pass
                            done.append(f"CLICK {ref} → {_short}")
                            if _may_open_tab or _opens_dropdown:
                                self._last_snapshot = ""
                                if action_index + 1 < len(actions):
                                    log_fn(
                                        "  MCP BARRIER: "
                                        + (
                                            "dropdown opened; capture its exact options "
                                            if _opens_dropdown
                                            else "navigation-like click "
                                        )
                                        + "before executing remaining actions"
                                    )
                                break
                            if remaining_refs_were_invalidated(action_index):
                                break
                        except Exception as _click_exc:
                            # A target=_blank click may open the new tab even when
                            # Playwright times out waiting on the old locator. Switch
                            # before any forced retry so we do not open duplicates.
                            if _may_open_tab:
                                try:
                                    _new_tab = self.activate_new_tab_if_opened(
                                        _tabs_before_click, settle_seconds=0.15
                                    )
                                except Exception:
                                    _new_tab = None
                            else:
                                _new_tab = None
                            if _new_tab:
                                _tab_url = str(_new_tab.get("url", "") or "")
                                done.append(
                                    f"CLICK {ref} → new MCP tab opened despite click "
                                    f"timeout; switched to tab {_new_tab.get('index')}: "
                                    f"{_tab_url[:100]}"
                                )
                                log_fn(
                                    f"  CLICK {ref}: new MCP tab opened despite timeout; "
                                    "switched without repeating the click"
                                )
                                try:
                                    _settled2 = self.wait_for_tab_settled(
                                        timeout_s=10.0
                                    )
                                    log_fn(f"  new tab settled: {_settled2}")
                                except Exception:
                                    pass
                                self._last_snapshot = ""
                                break
                            # A final Submit click can navigate successfully
                            # while Playwright is still waiting for the old
                            # locator to become stable.  Re-snapshot before
                            # declaring failure, but do not synthesize DONE:
                            # Gemini must explicitly return DONE next turn.
                            _after_click = ""
                            try:
                                _after_click = self.snapshot() or ""
                            except Exception:
                                pass
                            if self.page_looks_done(_after_click):
                                done.append(
                                    f"CLICK {ref} → submission confirmation "
                                    "visible despite click timeout"
                                )
                                log_fn(
                                    f"  CLICK {ref}: confirmation page appeared "
                                    "despite the MCP click error; awaiting Gemini DONE"
                                )
                            elif _opens_dropdown or re.search(
                                r"continue\s+with\s+(?:google|linkedin|email)|"
                                r"\b(?:sign\s*up|sign\s*in|log\s*in|submit(?:\s*&\s*continue)?)\b",
                                _target_line_before_click,
                                flags=re.IGNORECASE,
                            ):
                                try:
                                    _forced = self.force_click_accessible_ref(
                                        ref, _target_line_before_click
                                    )
                                except Exception as _force_exc:
                                    raise RuntimeError(
                                        f"{_click_exc}; forced fallback failed: {_force_exc}"
                                    ) from _force_exc
                                done.append(
                                    f"CLICK {ref} → forced accessible click after "
                                    f"normal click timeout: {str(_forced)[:80]}"
                                )
                                log_fn(
                                    f"  CLICK {ref}: recovered timeout with a "
                                    "frame-aware forced accessible click"
                                )
                                if _may_open_tab or _opens_dropdown:
                                    self._last_snapshot = ""
                                    break
                            else:
                                raise _click_exc
                elif verb == "SELECT":
                    vals = [v.strip() for v in value.split(",") if v.strip()]
                    _target_line = self.snapshot_line_for_ref(ref, self._last_snapshot)
                    _is_combobox = bool(
                        re.search(r"^\s*-\s*(?:combobox|listbox)\b", _target_line, re.I)
                    )
                    _first_error = ""
                    if _is_combobox:
                        try:
                            log_fn(
                                f"  SELECT {ref}: fast unified native/custom combobox path"
                            )
                            _resp = self.select_custom_combobox(ref, value)
                            _short = "fast dropdown verified: " + str(_resp)[:100]
                            self._completed_value_actions.add(_value_fingerprint)
                            done.append(f'SELECT {ref} "{value[:30]}" → {_short}')
                            self._last_snapshot = ""
                            log_fn(
                                "  MCP BARRIER: dropdown selected; refreshing refs "
                                "before any remaining actions"
                            )
                            break
                        except Exception as _fast_exc:
                            _first_error = f"fast={_fast_exc}"
                    try:
                        _resp = self.select_option(ref, vals)
                        self._require_tool_success(_resp, "browser_select_option")
                        _short = str(_resp)[:100] if _resp else "OK"
                        self._completed_value_actions.add(_value_fingerprint)
                        done.append(f'SELECT {ref} "{value[:30]}" → {_short}')
                        self._last_snapshot = ""
                        log_fn(
                            "  MCP BARRIER: dropdown selected; refreshing refs "
                            "before any remaining actions"
                        )
                        break
                    except Exception as _native_exc:
                        if not _is_combobox:
                            try:
                                _resp = self.select_custom_combobox(ref, value)
                                _short = "custom combobox verified: " + str(_resp)[:100]
                                self._completed_value_actions.add(_value_fingerprint)
                                done.append(f'SELECT {ref} "{value[:30]}" → {_short}')
                                self._last_snapshot = ""
                                log_fn(
                                    "  MCP BARRIER: dropdown selected; refreshing refs "
                                    "before any remaining actions"
                                )
                                break
                            except Exception as _custom_exc:
                                _first_error = f"custom={_custom_exc}"
                        rej.append(
                            f'SELECT {ref} "{value[:30]}": '
                            f"{_first_error}; native={_native_exc}"
                        )
                elif verb == "CHECK":
                    _target_line = self.snapshot_line_for_ref(ref, self._last_snapshot)
                    if re.search(r"^\s*-\s*radio\b", _target_line, re.IGNORECASE):
                        _resp = self.force_set_checked_accessible_ref(
                            ref, True, _target_line
                        )
                    else:
                        _resp = self.check(ref)
                        self._require_tool_success(_resp, "browser_click checkbox")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"CHECK {ref} → {_short}")
                elif verb == "UNCHECK":
                    _target_line = self.snapshot_line_for_ref(ref, self._last_snapshot)
                    if re.search(r"^\s*-\s*radio\b", _target_line, re.IGNORECASE):
                        _resp = self.force_set_checked_accessible_ref(
                            ref, False, _target_line
                        )
                    else:
                        _resp = self.uncheck(ref)
                        self._require_tool_success(_resp, "browser_click checkbox")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"UNCHECK {ref} → {_short}")
                elif verb == "UPLOAD":
                    value_alias = str(value or "").strip().lower()
                    upload_path = ""
                    alias_kind = {
                        "": self.upload_kind_for_ref(ref, self._last_snapshot),
                        "resume": "resume",
                        "cv": "resume",
                        "cover": "cover",
                        "cover letter": "cover",
                        "cover_letter": "cover",
                        "transcript": "transcript",
                        "ssttr": "transcript",
                        "sstr": "transcript",
                        "combined": "combined",
                    }.get(value_alias, "")
                    if alias_kind:
                        upload_path = self._upload_paths.get(alias_kind) or (
                            self._resume_path
                            if alias_kind in ("resume", "combined")
                            else ""
                        )
                    elif os.path.isfile(value):
                        upload_path = value
                    if not upload_path or not os.path.isfile(upload_path):
                        rej.append(f"UPLOAD {ref}: no valid file path for {value!r}")
                        continue
                    # UPLOAD is always direct. browser_file_upload is valid only
                    # after a chooser-producing click, and MCP deliberately never
                    # opens that chooser. setInputFiles searches every frame and
                    # verifies input.files before this action is accepted.
                    log_fn(
                        f"  UPLOAD {ref}: setting {alias_kind or value_alias or 'document'} directly"
                    )
                    try:
                        try:
                            _tline = self.snapshot_line_for_ref(ref)
                        except Exception:
                            _tline = ""
                        _drop_first = bool(
                            re.search(r"button", _tline or "", re.I)
                        ) and not bool(
                            re.search(r"input\[type=.?file", _tline or "", re.I)
                        )
                        if _drop_first:
                            log_fn(f"  UPLOAD {ref}: upload button — drop-first")
                        _resp = self.upload_to_ref(
                            [upload_path],
                            ref,
                            element_desc=f"{alias_kind or value_alias or 'document'} upload",
                            kind=alias_kind or value_alias,
                            log_fn=log_fn,
                            drop_first=_drop_first,
                        )
                        _short = str(_resp)[:100] if _resp else "OK"
                        done.append(f"UPLOAD_FILE {ref} → {_short}")
                    except Exception as _upload_exc2:
                        rej.append(f"UPLOAD_FILE {ref}: {_upload_exc2}")
                        log_fn(f"  ERROR UPLOAD_FILE {ref}: {_upload_exc2}")
                elif verb == "HOVER":
                    _resp = self.hover(ref)
                    self._require_tool_success(_resp, "browser_hover")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"HOVER {ref} → {_short}")
                elif verb == "WAIT":
                    _resp = self.wait_for(
                        text=ref or value, time_s=float(value) if value else 2
                    )
                    self._require_tool_success(_resp, "browser_wait_for")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"WAIT → {_short}")
                elif verb == "HANDLE_DIALOG":
                    _resp = self.handle_dialog(accept=(value.lower() != "dismiss"))
                    self._require_tool_success(_resp, "browser_handle_dialog")
                    _short = str(_resp)[:100] if _resp else "OK"
                    done.append(f"DIALOG → {_short}")
                else:
                    rej.append(f"{verb} {ref}: unknown or missing value")
            except Exception as exc:
                rej.append(f"{verb} {ref}: {exc}")
                log_fn(f"  ERROR {verb} {ref}: {exc}")
        return done, rej

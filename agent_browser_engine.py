"""Unified Agentic Browser Engine for Auto-Apply (Easy Apply + External Apply).

Architecture — AX-tree-first, ref-based, multi-action-per-turn, context-compacted:

  1. SCAN  → CDP Accessibility.getFullAXTree → structured text + ref_map
            → iframe fallback → DOM fallback → CTA re-detect fallback
  2. BUILD → Prompt with page state + compacted history + email cache
  3. ASK   → Gemini (text + screenshot with Pillow [eN] overlay)
  4. PARSE → Multiple actions per turn (parse_actions batch)
  5. EXEC  → Retry-with-escalation (ToolOrchestrator pattern):
            resolve_ref → DOM querySelector → JS MouseEvent → CDP Input
  6. REPEAT→ Loop until DONE / STUCK / max_turns

Design principles (from Claude Code + Codex CLI research May 2026):
  - Simple while(model_has_action) loop — no DAGs, no RAG, no intent classifiers
  - "Less scaffolding, more model" — trust LLM reasoning, don't over-engineer orchestration
  - AX tree as primary perception layer (7.5-12.5x cheaper than screenshots)
  - DOM fallback when AX tree is sparse; screenshot with badges for visual anchoring
  - Multi-action batching per turn — like Claude Code's concurrent tool execution
  - Context compaction — auto-summarize action history when approaching budget (like /compact)
  - Retry-with-escalation — ToolOrchestrator pattern: try each strategy in sequence before failing
  - Sub-agent pattern (TASK verb) — spawn isolated verification agents (depth=1 like Task tool)
  - iframe switching — for Greenhouse/Workday ATS forms loaded in iframes
  - CTA re-detection in regular scan cycle — for delayed-rendering apply buttons

Intersects with existing infrastructure:
  - Reuses _pending_gemini_ask / GeminiBrowserSession for LLM calls
  - Reuses existing driver setup (undetected-chromedriver)
  - Reuses applicant.json / profile_dict for field values
  - Reuses read_pdf_text for resume content injection
"""

from __future__ import annotations

import imaplib
import json
import os
import re
import email
import tempfile
import time
from email.header import decode_header
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Callable

try:
    import PyPDF2
    _HAS_PYPDF2 = True
except ImportError:
    _HAS_PYPDF2 = False

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webelement import WebElement

# ── Constants ──────────────────────────────────────────────────────────────

# Human-like delay ranges (seconds)
FIELD_DELAY_MIN = 0.3    # between individual field fills (TYPE/SELECT/CHECK)
FIELD_DELAY_MAX = 0.7
PAGE_DELAY_MIN = 0.8     # after page navigation (CLICK Next/Submit/Continue)
PAGE_DELAY_MAX = 1.5
CHAR_DELAY_MIN = 0.03    # per-character typing delay
CHAR_DELAY_MAX = 0.10

AX_INTERACTIVE_ROLES: set[str] = {
    "button", "textbox", "combobox", "listbox", "checkbox", "radio",
    "slider", "switch", "link", "searchbox", "menuitem", "tab", "option",
    "spinbutton", "treeitem",
    "text", "input", "editabletext", "text input",
}

# CSS selectors for DOM-fallback element finding
ROLE_TO_CSS: dict[str, str] = {
    "textbox":        "input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox]):not([type=radio]), textarea, [contenteditable=true]",
    "combobox":       "select, input[role=combobox], [role=combobox]",
    "checkbox":       "input[type=checkbox], [role=checkbox]",
    "radio":          "input[type=radio], [role=radio]",
    "button":         "button, input[type=submit], input[type=button], [role=button], a[role=button]",
    "link":           "a[href]",
    "searchbox":      "input[type=search], [role=searchbox]",
    "listbox":        "select, [role=listbox]",
    "file":           "input[type=file]",
}

# Default prompt template
DEFAULT_SYSTEM_PROMPT = """You are driving a web browser to fill a job application form.
You see a STRUCTURED TEXT listing of every interactive element on the page.
Each element has a unique reference like [e1], [e2], etc.
Use these refs to interact with the page — NEVER use coordinates or visual positions.

OUTPUT FORMAT — one action per line, multiple lines per turn:
  TYPE [e1] "John"
  TYPE [e2] "Doe"
  CLICK [e3]
  SCROLL down

FILL ORDER: to enter text, the bot pastes the value first, then types it, then
falls back to individual keyboard keys — always prefer TYPE to enter any text.

RULES:
1. CRITICAL: You MUST output MULTIPLE actions per turn. NEVER output only 1 action.
   CORRECT (5 actions):
     TYPE [e1] "John"
     TYPE [e2] "Doe"
     TYPE [e3] "john@email.com"
     TYPE [e4] "555-0100"
     CLICK [e5]
   WRONG (1 action per turn — too slow):
     TYPE [e1] "John"
2. Valid actions (one per line, no blank lines):
   CLICK [eN]          TYPE [eN] "value"       SELECT [eN] "option"
   CHECK [eN]           UPLOAD [eN] resume      SCROLL down/up
   WAIT 2               VERIFY email             VERIFY sms
   DONE                 STUCK
3. Batch ALL independent actions in ONE turn: TYPE all text fields, SELECT all dropdowns, CHECK all boxes, then CLICK Next.
4. After typing into a dropdown/combobox, if options appear, click the best match.
5. NEVER click navigation links (Home, About, Privacy, Social media, etc.)
6. Fill ALL required fields before clicking Next/Submit/Continue.
7. When all fields are filled and no Next button exists, reply DONE.
8. If you CANNOT proceed (blocked, CAPTCHA, unexpected page), reply STUCK.
9. VERIFY email — use when the page asks for a verification code. The system checks Gmail and shows email content in your next prompt. Read the email, extract codes, output TYPE.
10. VERIFY sms — same as VERIFY email (SMS forwards to email). Both read from Gmail.
11. If the page offers a choice between email and SMS verification, CHOOSE EMAIL.
12. If the page offers Google Sign In / Sign Up (Sign in with Google, Google SSO, Continue with Google, etc.), ALWAYS choose Google Sign In. It is faster and more reliable than manual fill or creating a new account.
13. Use the screenshot with [eN] badges to see ALL fields at once. Fill every visible empty field in a single batch.
"""

_GEMINI_IMAGE_CAPABLE = True  # module-level flag; set False if model rejects images

# ── Helpers ─────────────────────────────────────────────────────────────────

def _human_delay(min_s: float = FIELD_DELAY_MIN, max_s: float = FIELD_DELAY_MAX) -> None:
    """Sleep for a random duration in [min_s, max_s] to mimic human timing."""
    time.sleep(min_s + (max_s - min_s) * __import__('random').random())


def _sanitize(text: str, max_len: int = 80) -> str:
    """Clean text for display/logging."""
    return (text or "").replace("\n", " ").replace("\r", "")[:max_len].strip()


def _cdp_send_key(driver, key: str):
    """Send a single keyboard event via CDP."""
    try:
        from selenium.webdriver.common.keys import Keys
        key_map = {
            "enter": "\r",
            "backspace": "\b",
            "tab": "\t",
            "escape": "\u001b",
            "delete": "\u007f",
            "arrowdown": "\ue015",
            "arrowup": "\ue013",
            "arrowleft": "\ue012",
            "arrowright": "\ue014",
        }
        k = key_map.get(key.lower(), key)
        driver.execute_cdp_cmd("Input.dispatchKeyEvent", {
            "type": "keyDown",
            "key": k,
        })
        driver.execute_cdp_cmd("Input.dispatchKeyEvent", {
            "type": "keyUp",
            "key": k,
        })
    except Exception:
        pass


def _human_type_text(driver, text: str):
    """Type text character-by-character with human-like delays via CDP.

    Uses Input.insertText for reliable insertion into shadow DOM fields,
    with per-character delay for human-like appearance.
    """
    import random
    try:
        driver.execute_cdp_cmd("Input.insertText", {"text": text})
        time.sleep(random.uniform(0.2, 0.5))
    except Exception:
        try:
            for ch in text:
                driver.execute_cdp_cmd("Input.dispatchKeyEvent", {
                    "type": "keyDown",
                    "windowsVirtualKeyCode": ord(ch.upper()),
                    "key": ch,
                })
                driver.execute_cdp_cmd("Input.dispatchKeyEvent", {
                    "type": "char",
                    "text": ch,
                    "unmodifiedText": ch,
                    "key": ch,
                })
                driver.execute_cdp_cmd("Input.dispatchKeyEvent", {
                    "type": "keyUp",
                    "windowsVirtualKeyCode": ord(ch.upper()),
                    "key": ch,
                })
                time.sleep(random.uniform(CHAR_DELAY_MIN, CHAR_DELAY_MAX))
        except Exception:
            pass


# ── Email Reader (Gmail IMAP) ──────────────────────────────────────────────

_EMAIL_CACHE: list[dict] = []  # cached emails for the current session

def read_recent_emails(max_emails: int = 3) -> str:
    """Read recent emails from Gmail inbox and return formatted text.
    
    Uses EMAIL_ADDRESS / EMAIL_APP_PASSWORD env vars for Gmail IMAP.
    Returns subject + body text of the most recent unseen/seen emails.
    Caches results so the same emails aren't re-read every turn.
    """
    global _EMAIL_CACHE
    addr = os.environ.get("EMAIL_ADDRESS") or ""
    pwd = os.environ.get("EMAIL_APP_PASSWORD") or ""
    if not addr or not pwd:
        print("[email] EMAIL_ADDRESS / EMAIL_APP_PASSWORD env vars not set — cannot read emails. "
              "Set them in your shell or .env file to enable email reading.")
        return ""

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(addr, pwd)
        mail.select("inbox")

        # Get unseen first, then recent seen
        status, ids = mail.search(None, "UNSEEN")
        all_ids = ids[0].split() if status == "OK" and ids[0] else []
        if len(all_ids) < max_emails:
            status, ids = mail.search(None, "ALL")
            recent = ids[0].split()[-10:] if status == "OK" and ids[0] else []
            all_ids = list(dict.fromkeys(all_ids + recent))  # dedup preserving order
        all_ids = all_ids[-max_emails:]

        results: list[dict] = []
        for mid in reversed(all_ids):
            status, data = mail.fetch(mid, "(RFC822)")
            if status != "OK" or not data or not data[0]:
                continue
            msg = email.message_from_bytes(data[0][1])
            subject = ""
            for part, enc in decode_header(msg["Subject"] or ""):
                if isinstance(part, bytes):
                    subject += part.decode(enc or "utf-8", errors="ignore")
                else:
                    subject += str(part)
            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        body = part.get_payload(decode=True).decode(errors="ignore")
                        break
            else:
                body = msg.get_payload(decode=True).decode(errors="ignore")
            body = re.sub(r'\s+', ' ', body).strip()[:2000]
            results.append({"subject": subject, "body": body})

        mail.logout()
        if results:
            _EMAIL_CACHE = results
    except Exception:
        pass

    if not _EMAIL_CACHE:
        return ""

    lines = ["Recent emails from inbox:"]
    for i, em in enumerate(_EMAIL_CACHE, 1):
        lines.append(f"  Email #{i}: [{em['subject']}] {em['body'][:300]}")
    return "\n".join(lines)


def get_cached_emails() -> str:
    """Return cached email content for inclusion in the next prompt."""
    if not _EMAIL_CACHE:
        return ""
    lines = ["Recent emails from inbox:"]
    for i, em in enumerate(_EMAIL_CACHE, 1):
        lines.append(f"  Email #{i}: [{em['subject']}] {em['body'][:500]}")
    return "\n".join(lines)


def _prompt_user_for_code(source: str) -> None:
    """Tell user to enter verification code in Gemini chat."""
    print(f"\n{'='*60}")
    print(f"[verify] {source.upper()} VERIFICATION REQUIRED")
    print(f"[verify] A code has been sent to your {source}.")
    print(f"[verify] Enter the code in the Gemini browser chat and press Send.")
    print(f"{'='*60}\n")
    time.sleep(0.3)


def _do_verify(driver, source: str, ref_map: dict) -> ActionResult:
    """Handle verification (email or SMS — both read from Gmail).
    
    SMS forwards to email, so both paths use the same Gmail reader.
    Full email content is returned to the caller who puts it in the
    next prompt. Gemini reads the code from the email and outputs
    TYPE [eN] "code" directly.
    """
    email_text = read_recent_emails()
    if email_text:
        return True, f"Email/SMS content read — included in next prompt"
    _prompt_user_for_code(source or "email")
    return True, "No email found — user will enter code in Gemini"


# ── AX Tree Scanning ────────────────────────────────────────────────────────

def _try_iframe_scan(driver) -> bool:
    """Switch into any application-form iframe found on the page.

    Common ATS platforms (Greenhouse, Workday, Lever, Ashby) load their
    application forms inside iframes. This helper checks all iframes and
    switches into the first one that contains interactive elements.

    Returns True if switched into an iframe with elements.
    """
    try:
        iframes = driver.execute_script("""
            return Array.from(document.querySelectorAll('iframe')).map(f => ({
                src: f.src,
                id: f.id,
                name: f.name,
                className: f.className
            }));
        """)
    except Exception:
        return False

    if not iframes:
        return False

    original_window = driver.current_window_handle
    for info in iframes:
        src = (info.get("src") or "").lower()
        # Skip analytics, ads, social, tracking
        skip_keywords = ("doubleclick", "google-analytics", "facebook", "twitter",
                         "widget", "share", "like", "analytics")
        if any(k in src for k in skip_keywords):
            continue

        try:
            driver.switch_to.frame(info.get("id") or info.get("name") or info.get("src", ""))
            # Check if this iframe has interactive elements
            has_elems = driver.execute_script("""
                var el = document.querySelectorAll('input:not([type=hidden]), textarea, select, button, [role="button"], [tabindex]');
                var count = 0;
                for (var i = 0; i < el.length; i++) {
                    if (el[i].offsetParent !== null) count++;
                    if (count >= 2) return true;
                }
                return false;
            """)
            if has_elems:
                log(f"[agent] Switched to iframe: {src[:80]}")
                return True
            driver.switch_to.default_content()
        except Exception:
            driver.switch_to.default_content()

    return False


def scan_ax_tree(driver, include_offscreen: bool = False) -> tuple[str, dict]:
    """Scan the page via CDP Accessibility.getFullAXTree.

    Returns (formatted_text, ref_map) where:
      - formatted_text: human-readable listing like "[e1] textbox 'First name' required"
      - ref_map: dict of ref -> {name, role, required, value, backendNodeId, nodeId}

    Includes main document + same-origin iframes (Workday, SuccessFactors).
    """
    ref_map: dict[str, dict] = {}
    idx = [0]

    vp = driver.execute_script("return {w:window.innerWidth||0, h:window.innerHeight||0, sy:window.scrollY||0}")
    _vw = int(vp.get("w", 0))
    _vh = int(vp.get("h", 0))
    _scroll_y = int(vp.get("sy", 0))

    def _parse_node(node: dict):
        role = (node.get("role", {}).get("value", "") or "").lower()
        if role not in AX_INTERACTIVE_ROLES:
            return
        props = node.get("properties", []) or []
        name = ""
        value = ""
        required = False
        for p in props:
            pname = (p.get("name") or "").lower()
            pval = p.get("value", {})
            if pname == "name":
                name = str(pval.get("value", "")) if isinstance(pval, dict) else str(pval)
            elif pname == "value":
                val_v = pval.get("value", "") if isinstance(pval, dict) else pval
                value = str(val_v) if val_v else ""
            elif pname in ("required", "ARIACurrent"):
                if str(pval).lower() in ("true", "1"):
                    required = True if pname == "required" else required
        backend_node_id = node.get("backendDOMNodeId") or node.get("backendNodeId") or 0
        if not backend_node_id:
            return
        loc = node.get("location", {})
        in_vp = False
        _lx = _ly = _lw = _lh = None
        if loc and loc.get("x") is not None:
            _lx, _ly = int(loc.get("x", 0)), int(loc.get("y", 0))
            _lw, _lh = int(loc.get("width", 0)), int(loc.get("height", 0))
            vp_y = _ly - _scroll_y
            in_vp = _lx < _vw and vp_y < _vh and (_lx + _lw) > 0 and (vp_y + _lh) > 0
        idx[0] += 1
        ref = f"e{idx[0]}"
        ref_map[ref] = {
            "name": name, "role": role, "required": required,
            "value": value, "backendNodeId": backend_node_id, "nodeId": None,
            "inViewport": in_vp,
            "x": _lx, "y": _ly - _scroll_y, "w": _lw, "h": _lh,
        }

    try:
        ax_tree = driver.execute_cdp_cmd("Accessibility.getFullAXTree", {
            "fetchRelatives": True,
        })
        for node in ax_tree.get("nodes", []):
            _parse_node(node)
    except Exception:
        pass

    # Same-origin iframes (only if main doc is sparse)
    if len(ref_map) < 15:
        try:
            frame_result = driver.execute_cdp_cmd("Page.getFrameTree", {})
            frame_tree = frame_result.get("frameTree", {})

            def _walk_frames(fnode: dict):
                frame = fnode.get("frame", {})
                fid = frame.get("id", "")
                if fid:
                    try:
                        f_ax = driver.execute_cdp_cmd("Accessibility.getFullAXTree", {
                            "frameId": fid, "fetchRelatives": True,
                        })
                        for fn in f_ax.get("nodes", []):
                            _parse_node(fn)
                    except Exception:
                        pass
                for child in fnode.get("childFrames", []):
                    _walk_frames(child)

            _walk_frames(frame_tree)
        except Exception:
            pass

    if not ref_map:
        return "", {}

    lines: list[str] = []
    _below_count = 0
    for ref in sorted(ref_map, key=lambda r: int(r[1:])):
        info = ref_map[ref]
        if not include_offscreen and not info.get("inViewport"):
            _below_count += 1
            continue
        name_str = f" \"{info['name']}\"" if info["name"] else ""
        req_str = " required" if info["required"] else ""
        val_str = f" [{info['value']}]" if info["value"] else ""
        pos_str = f" @({info.get('x',0)},{info.get('y',0)})" if info.get("x") is not None and info.get("y") is not None else ""
        lines.append(f"  [{ref}] {info['role']}{name_str}{val_str}{req_str}{pos_str}")

    if _below_count and _below_count < len(ref_map):
        lines.append(f"  ... {_below_count} more element(s) below fold")

    if not lines:
        return "", {}

    return "\n".join(lines), ref_map


def scan_text(driver) -> tuple[str, dict]:
    """Last-resort scan: capture ALL visible text on the page as labeled elements.

    When AX tree and DOM scan both return empty (SPA pages, Web Components,
    jobright.ai, custom frameworks), this captures every visible text node
    and presents it as labeled elements Gemini can read and interact with.

    Returns (formatted_text, ref_map) in the same format as scan_ax_tree.
    """
    ref_map: dict[str, dict] = {}
    try:
        vp = driver.execute_script("""
            var vw = window.innerWidth || 0;
            var vh = window.innerHeight || 0;
            var sy = window.scrollY || 0;
            var seen = new Set();
            var results = [];

            function walkNode(el) {
                if (!el || el.nodeType !== 1) return;
                var tag = el.tagName.toLowerCase();
                if (['script','style','noscript','meta','link','head'].includes(tag)) return;
                var s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden') return;
                if (parseFloat(s.opacity) < 0.1) return;
                var r = el.getBoundingClientRect();
                if (r.width < 5 || r.height < 5) return;
                var txt = (el.innerText || el.textContent || '').trim();
                if (!txt || txt.length > 200) return;
                if (seen.has(txt)) return;
                seen.add(txt);

                var role = el.getAttribute('role') || '';
                var isClickable = tag === 'button' || tag === 'a' || role === 'button'
                    || el.onclick !== null || el.getAttribute('tabindex') !== null
                    || s.cursor === 'pointer';
                var elRole = isClickable ? 'button' : (tag === 'input' ? 'textbox' :
                    (tag === 'select' ? 'combobox' : (tag === 'textarea' ? 'textarea' : 'text')));
                results.push({
                    name: txt.substring(0, 100),
                    role: elRole,
                    x: Math.round(r.x),
                    y: Math.round(r.y + sy),
                    w: Math.round(r.width),
                    h: Math.round(r.height),
                    inViewport: r.top < vh && r.bottom > 0,
                });

                // Walk shadow DOM children
                if (el.shadowRoot) {
                    var shadowChildren = el.shadowRoot.querySelectorAll('*');
                    for (var k = 0; k < shadowChildren.length; k++) {
                        walkNode(shadowChildren[k]);
                    }
                }
            }

            // Walk ALL elements in the main DOM
            var all = document.querySelectorAll('*');
            for (var i = 0; i < all.length; i++) {
                walkNode(all[i]);
                // Also walk into shadow roots directly from root
                if (all[i].shadowRoot) {
                    var shadowEls = all[i].shadowRoot.querySelectorAll('*');
                    for (var j = 0; j < shadowEls.length; j++) {
                        walkNode(shadowEls[j]);
                    }
                }
            }
            return results.slice(0, 200);
        """)
        idx = 0
        for item in (results or []):
            idx += 1
            ref = f"e{idx}"
            ref_map[ref] = {
                "name": item.get("name", ""),
                "role": item.get("role", "text"),
                "required": False,
                "value": "",
                "backendNodeId": 0,
                "nodeId": None,
                "inViewport": item.get("inViewport", False),
                "x": item.get("x"),
                "y": item.get("y"),
                "w": item.get("w"),
                "h": item.get("h"),
            }
    except Exception:
        return "", {}

    if not ref_map:
        return "", {}

    lines: list[str] = []
    for ref in sorted(ref_map, key=lambda r: int(r[1:])):
        info = ref_map[ref]
        name_str = f" \"{info['name'][:80]}\"" if info["name"] else ""
        pos_str = f" @({info.get('x',0)},{info.get('y',0)})" if info.get("x") is not None else ""
        lines.append(f"  [{ref}] {info['role']}{name_str}{pos_str}")

    return "\n".join(lines), ref_map


def _log_page_diagnostic(driver, log: Callable = print):
    """Log page title, URL, and body text snippet when scanning fails."""
    try:
        title = driver.title or "(no title)"
        url = driver.current_url or "(no url)"
        body = driver.execute_script("return (document.body || {}).innerText || ''") or ""
        body_snippet = body.strip()[:300].replace("\n", " | ")
        log(f"[diag] Title: {title}")
        log(f"[diag] URL: {url}")
        log(f"[diag] Body (first 300 chars): {body_snippet}")
        # Check for shadow DOM (open or closed)
        try:
            has_shadow = driver.execute_script("""
                var all = document.querySelectorAll('*');
                for (var i = 0; i < all.length; i++) {
                    try { if (all[i].shadowRoot) return true; } catch(e) {}
                }
                return false;
            """)
            if has_shadow:
                log("[diag] Page has shadow DOM — standard scanners may miss content")
        except Exception:
            pass
    except Exception:
        pass


def _deep_dom_scan(driver) -> tuple[str, dict]:
    """CDP-based deep DOM scan that pierces closed shadow roots.

    Uses DOM.getDocument with pierce=True to access ALL nodes including
    those in closed shadow DOM (LinkedIn Easy Apply modal).
    Returns (formatted_text, ref_map) same as scan_ax_tree.
    """
    try:
        doc = driver.execute_cdp_cmd("DOM.getDocument", {
            "depth": -1,
            "pierce": True,
        })
    except Exception:
        return "", {}

    ref_map: dict[str, dict] = {}
    idx = [0]

    def _walk(node):
        if not node:
            return
        nt = node.get("nodeType")
        # Allow Element (1) and Document Fragment (11 = shadow root) nodes.
        # Shadow roots have no attributes/name but contain children to walk.
        if nt not in (1, 11):
            return

        if nt == 1:
            nn = node.get("nodeName", "").lower()
            attrs = node.get("attributes") or []
            attr_map = {}
            for i in range(0, len(attrs) - 1, 2):
                attr_map[attrs[i].lower()] = attrs[i + 1]

            role = attr_map.get("role", "").lower()
            aria_label = attr_map.get("aria-label", "")
            placeholder = attr_map.get("placeholder", "")
            title = attr_map.get("title", "")
            _tabindex = attr_map.get("tabindex")
            _has_shadow = bool(node.get("shadowRoots")) or bool(node.get("shadowChildren"))
            _is_custom = "-" in nn
            has_text = bool(aria_label or placeholder or title)

            is_standard_interactive = nn in ("input", "textarea", "select", "button", "a", "label")
            is_role_interactive = role in ("textbox", "combobox", "checkbox", "radio", "button",
                                           "switch", "searchbox", "listbox", "slider", "tab",
                                           "menuitem", "option", "treeitem", "link", "heading",
                                           "dialog", "form", "region", "alertdialog", "application")
            is_focusable = _tabindex is not None and _tabindex != "-1"
            is_shadow_host = _has_shadow
            is_custom_interactive = _is_custom and has_text
            is_leaf_interactive = has_text and not node.get("children") and not _has_shadow

            _is_interactive = is_standard_interactive or is_role_interactive or is_focusable or is_shadow_host or is_custom_interactive or is_leaf_interactive

            if nn == "input":
                _type = attr_map.get("type", "text").lower()
                if _type in ("hidden", "submit", "button"):
                    _is_interactive = False

            if _is_interactive:
                idx[0] += 1
                ref = f"e{idx[0]}"
                name = aria_label or placeholder or title or nn
                ref_map[ref] = {
                    "name": name,
                    "role": role or nn,
                    "required": attr_map.get("required") == "true"
                                or attr_map.get("aria-required") == "true",
                    "value": "",
                    "backendNodeId": node.get("backendNodeId", 0),
                    "nodeId": node.get("nodeId"),
                    "id": attr_map.get("id", ""),
                    "inViewport": True,
                    "x": None, "y": None, "w": None, "h": None,
                }

        for child in node.get("children", []):
            _walk(child)
        for sr in node.get("shadowRoots", []):
            _walk(sr)
        for sc in node.get("shadowChildren", []):
            _walk(sc)

    _walk(doc.get("root", {}))

    if not ref_map:
        return "", {}

    lines = []
    for ref in sorted(ref_map, key=lambda r: int(r[1:])):
        info = ref_map[ref]
        name_str = f" \"{info['name']}\"" if info["name"] else ""
        req_str = " required" if info["required"] else ""
        lines.append(f"  [{ref}] {info['role']}{name_str}{req_str}")

    return "\n".join(lines), ref_map


# ── Element Resolution ──────────────────────────────────────────────────────

_ELEMENT_CACHE: dict[str, WebElement] = {}

def _clear_cache():
    _ELEMENT_CACHE.clear()


def scan_dom(driver) -> tuple[str, dict]:
    """DOM-scan fallback: JS-based interactive element finder.

    Used when AX tree returns fewer than 3 elements (rare but happens on
    some custom ATS pages where the AX tree is sparse).
    """
    elements = driver.execute_script(r"""
    (function() {
      var interactive = 'input:not([type=hidden]):not([disabled]), '
        + 'textarea:not([disabled]), '
        + 'select:not([disabled]), '
        + 'button:not([disabled]), '
        + '[contenteditable]:not([disabled]), '
        + '[role=textbox]:not([disabled]), '
        + '[role=combobox]:not([disabled]), '
        + '[role=listbox]:not([disabled]), '
        + '[role=checkbox]:not([disabled]), '
        + '[role=radio]:not([disabled]), '
        + '[role=switch]:not([disabled]), '
        + '[role=button]:not([disabled]), '
        + '[role=searchbox]:not([disabled])';
      var els = document.querySelectorAll(interactive);
      var results = [];
      for (var i = 0; i < els.length; i++) {
        var el = els[i];
        var label = '';
        if (el.getAttribute('aria-label')) label = el.getAttribute('aria-label');
        else if (el.placeholder) label = el.placeholder;
        else if (el.id) {
          var lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
          if (lbl) label = lbl.textContent.replace(/[\*\u2726]/g, '').trim();
        }
        if (!label) {
          var p = el.closest('label');
          if (p) label = p.textContent.replace(/[\*\u2726]/g, '').trim();
        }
        if (!label) {
          var pp = el.parentElement;
          for (var j = 0; j < 3 && pp; j++) {
            var prev = pp.previousElementSibling;
            if (prev && prev.textContent.trim()) {
              label = prev.textContent.replace(/[\*\u2726]/g, '').trim();
              break;
            }
            pp = pp.parentElement;
          }
        }
        var elType = (el.getAttribute('type') || el.tagName.toLowerCase());
        var required = el.hasAttribute('required') || el.getAttribute('aria-required') === 'true';
        results.push({
          role: el.getAttribute('role') || el.tagName.toLowerCase(),
          name: label || '',
          required: required,
          tag: el.tagName,
          id: el.id || '',
        });
      }
      return results;
    })();
    """)
    if not elements:
        return "", {}
    ref_map = {}
    lines = []
    for i, el_info in enumerate(elements, 1):
        ref = f"e{i}"
        ref_map[ref] = el_info
        name_str = f" \"{el_info.get('name', '')}\"" if el_info.get("name") else ""
        req_str = " required" if el_info.get("required") else ""
        lines.append(f"  [{ref}] {el_info.get('role', 'unknown')}{name_str}{req_str}")
    return "\n".join(lines), ref_map


def resolve_ref(driver, ref: str, ref_map: dict) -> WebElement | None:
    """Resolve an [eN] ref to a live Selenium WebElement.

    Strategies (in order):
      1. Cache hit
      2. data-ax-{ref} marker attribute (injected previously)
      3. CDP DOM.resolveNode → Runtime.callFunctionOn → inject marker → find by CSS
      4. CDP DOM.requestNode → describeNode → find by id/name
      5. DOM fallback by role + label text
    """
    if not ref_map or ref not in ref_map:
        return None
    if ref in _ELEMENT_CACHE:
        try:
            el = _ELEMENT_CACHE[ref]
            el.is_enabled()
            return el
        except Exception:
            del _ELEMENT_CACHE[ref]

    info = ref_map[ref]
    name = info.get("name", "") or ""
    role = info.get("role", "") or ""
    backend_id = info.get("backendNodeId")
    marker = f"data-ax-{ref}"

    # Strategy 2: Already marked
    try:
        el = driver.find_element(By.CSS_SELECTOR, f"[{marker}]")
        _ELEMENT_CACHE[ref] = el
        return el
    except Exception:
        pass

    # Strategy 3: CDP resolve + inject marker
    if backend_id:
        try:
            resolve = driver.execute_cdp_cmd("DOM.resolveNode", {"backendNodeId": backend_id})
            obj_id = resolve.get("object", {}).get("objectId")
            if obj_id:
                driver.execute_cdp_cmd("Runtime.callFunctionOn", {
                    "functionDeclaration": (
                        f"function() {{ this.setAttribute('{marker}', ''); return true; }}"
                    ),
                    "objectId": obj_id,
                })
                el = driver.find_element(By.CSS_SELECTOR, f"[{marker}]")
                _ELEMENT_CACHE[ref] = el
                return el
        except Exception:
            pass

    # Strategy 4: CDP requestNode → describeNode
    if backend_id:
        try:
            node_result = driver.execute_cdp_cmd("DOM.requestNode", {"backendNodeId": backend_id})
            node_id = node_result.get("nodeId")
            if node_id:
                desc = driver.execute_cdp_cmd("DOM.describeNode", {"nodeId": node_id})
                attrs = desc.get("node", {}).get("attributes") or []
                attr_map = {}
                for i in range(0, len(attrs) - 1, 2):
                    attr_map[attrs[i]] = attrs[i + 1]
                if attr_map.get("id"):
                    el = driver.find_element(By.ID, attr_map["id"])
                    _ELEMENT_CACHE[ref] = el
                    return el
                if attr_map.get("name"):
                    el = driver.find_element(By.CSS_SELECTOR, f"[name='{attr_map['name']}']")
                    _ELEMENT_CACHE[ref] = el
                    return el
        except Exception:
            pass

    # Strategy 5: DOM fallback by role + name/label
    css = ROLE_TO_CSS.get(role, "")
    if name and css:
        clean = name.replace("'", "\\'").replace("*", "").strip()
        for attr in ("aria-label", "placeholder", "title"):
            try:
                el = driver.find_element(By.CSS_SELECTOR, f"{css}[{attr}='{clean}']")
                if el.is_displayed():
                    _ELEMENT_CACHE[ref] = el
                    return el
            except Exception:
                pass
        # Label[for] lookup
        try:
            lbl = driver.find_element(By.XPATH,
                f"//label[translate(text(),'ABCDEFGHIJKLMNOPQRSTUVWXYZ*✱','abcdefghijklmnopqrstuvwxyz  ')='{clean.lower()}']")
            for_id = lbl.get_attribute("for")
            if for_id:
                el = driver.find_element(By.ID, for_id)
                _ELEMENT_CACHE[ref] = el
                return el
        except Exception:
            pass

    # Strategy 6: JS text-content matching (for scan_text / scan_dom refs with no backendNodeId)
    if not backend_id and name:
        # Try by element ID first (fastest, from scan_dom results)
        _eid = info.get("id", "")
        if _eid:
            try:
                el = driver.find_element(By.ID, _eid)
                _ELEMENT_CACHE[ref] = el
                return el
            except Exception:
                pass
        try:
            el = driver.execute_script("""
                var targetText = arguments[0];
                var all = document.querySelectorAll('*');
                // Exact innerText match (scan_text results — name IS the visible text)
                for (var i = 0; i < all.length; i++) {
                    var txt = (all[i].innerText || '').trim();
                    if (txt === targetText) return all[i];
                }
                // Label text match (scan_dom results — name is a label string)
                for (var i = 0; i < all.length; i++) {
                    if (all[i].tagName !== 'LABEL') continue;
                    var lt = (all[i].innerText || '').replace(/[*\\u2726]/g, '').trim();
                    if (lt !== targetText) continue;
                    var forId = all[i].getAttribute('for');
                    if (forId) {
                        var inp = document.getElementById(forId);
                        if (inp) return inp;
                    }
                    var inp = all[i].querySelector('input, textarea, select, button');
                    if (inp) return inp;
                    var next = all[i].nextElementSibling;
                    if (next && /^(INPUT|TEXTAREA|SELECT|BUTTON)$/i.test(next.tagName)) return next;
                }
                // Partial innerText match (some scan_text elements may truncate)
                for (var i = 0; i < all.length; i++) {
                    var txt = (all[i].innerText || '').trim();
                    if (txt.length > 0 && (txt.indexOf(targetText) !== -1 || targetText.indexOf(txt) !== -1)) return all[i];
                }
                return null;
            """, name.strip())
            if el:
                try:
                    el.is_enabled()
                    _ELEMENT_CACHE[ref] = el
                    return el
                except Exception:
                    pass
        except Exception:
            pass

    return None


def cleanup_markers(driver):
    """Remove all injected data-ax-* markers from the DOM."""
    try:
        driver.execute_script(
            "document.querySelectorAll('[data-ax-]').forEach(function(el){"
            "  Array.from(el.attributes).forEach(function(a){"
            "    if (a.name.indexOf('data-ax-') === 0) el.removeAttribute(a.name);"
            "  });"
            "});")
    except Exception:
        pass


# ── Action Execution ────────────────────────────────────────────────────────

ActionResult = tuple[bool, str]  # (ok, message)

def execute_action(driver, verb: str, ref: str, value: str,
                   ref_map: dict, profile_facts: str = "",
                   upload_paths: dict | None = None) -> ActionResult:
    """Execute a single action by resolving [eN] ref to a live element.

    Args:
      verb: CLICK, TYPE, SELECT, CHECK, UPLOAD, SCROLL, DONE, STUCK
      ref: e.g. "e3"
      value: text value for TYPE/SELECT/UPLOAD
      ref_map: current element map from scan
      profile_facts: candidate profile text (for error messages)
      upload_paths: dict of "resume" -> "/path/to/resume.pdf"

    Returns (ok, message).
    """
    if verb in ("DONE", "STUCK"):
        return (verb == "DONE"), f"{verb} acknowledged"

    if verb == "SCROLL":
        direction = value if value in ("down", "up") else "down"
        amount = 300 if direction == "down" else -300
        try:
            before = driver.execute_script("return window.scrollY || window.pageYOffset || 0;") or 0
            driver.execute_script(f"window.scrollBy(0, {amount});")
            time.sleep(0.08)
            after = driver.execute_script("return window.scrollY || window.pageYOffset || 0;") or 0
            if after != before:
                return True, f"Scrolled {direction} ({abs(after - before)}px)"
            # Fallback: scroll documentElement
            driver.execute_script(f"document.documentElement.scrollTop += {amount};")
            time.sleep(0.08)
            after2 = driver.execute_script("return window.scrollY || window.pageYOffset || 0;") or 0
            if after2 != before:
                return True, f"Scrolled {direction} via docEl"
            # Last fallback: scroll any scrollable container
            driver.execute_script(f"""
                var containers = document.querySelectorAll(
                    'div[class*="scroll"], div[class*="overflow"], '
                    + 'div[style*="overflow"], main, article, section'
                );
                for (var i = 0; i < containers.length; i++) {{
                    var s = containers[i];
                    if (s.scrollHeight > s.clientHeight) {{
                        s.scrollTop += {amount};
                        return true;
                    }}
                }}
                return false;
            """)
            time.sleep(0.08)
            return True, f"Scrolled {direction} (container fallback)"
        except Exception as e:
            return False, f"Scroll failed: {e}"

    el = resolve_ref(driver, ref, ref_map) if ref else None
    if not el and verb not in ("SCROLL", "VERIFY"):
        # Try fallback: re-scan and retry
        return False, f"Ref {ref} not found on page"

    info = ref_map.get(ref, {})
    label = info.get("name", "") or ""

    if verb == "CLICK":
        return _do_click(driver, el, label, ref)

    if verb == "TYPE":
        if not value:
            return False, "TYPE requires a value"
        return _do_type(driver, el, value, label, ref)

    if verb == "SELECT":
        if not value:
            return False, "SELECT requires option text"
        return _do_select(driver, el, value, label, ref)

    if verb == "CHECK":
        return _do_check(driver, el, label, ref)

    if verb == "UPLOAD":
        file_key = value if value else "resume"
        file_path = ""
        if upload_paths:
            file_path = upload_paths.get(file_key, upload_paths.get("resume", ""))
        if not file_path or not os.path.isfile(file_path):
            return False, f"Upload file not found: {file_key} -> {file_path}"
        return _do_upload(driver, el, file_path, label, ref)

    if verb == "VERIFY":
        return _do_verify(driver, value, ref_map)

    return False, f"Unknown verb: {verb}"


def _do_click(driver, el: WebElement, label: str, ref: str) -> ActionResult:
    # Strategy 1: scroll + Selenium click (works on standard inputs/buttons)
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center', behavior:'instant'});", el)
        el.click()
        return True, f"Clicked [{ref}] \"{_sanitize(label)}\""
    except Exception:
        pass

    # Strategy 2: CDP Input.dispatchMouseEvent (most reliable for React/Vue SPAs)
    try:
        rect = driver.execute_script("""
            var r = arguments[0].getBoundingClientRect();
            return {x: r.x + r.width/2, y: r.y + r.height/2, w: r.width, h: r.height};
        """, el)
        if rect and rect.get("w", 0) > 0 and rect.get("h", 0) > 0:
            cx, cy = rect["x"], rect["y"]
            driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
                "type": "mousePressed", "x": cx, "y": cy,
                "button": "left", "clickCount": 1,
            })
            driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": cx, "y": cy,
                "button": "left", "clickCount": 1,
            })
            return True, f"Clicked [{ref}] \"{_sanitize(label)}\" (CDP)"
    except Exception:
        pass

    # Strategy 3: JS click
    try:
        driver.execute_script("""
            var el = arguments[0];
            ['mousedown', 'mouseup', 'click'].forEach(function(t) {
                el.dispatchEvent(new MouseEvent(t, {bubbles: true, cancelable: true, view: window}));
            });
        """, el)
        return True, f"Clicked [{ref}] \"{_sanitize(label)}\" (JS+MouseEvent)"
    except Exception as e:
        return False, f"Click failed: {e}"


def _do_type(driver, el: WebElement, value: str, label: str, ref: str) -> ActionResult:
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center', behavior:'instant'});", el)
        time.sleep(0.03)

        # Focus the element
        try:
            driver.execute_script("arguments[0].focus(); arguments[0].click();", el)
        except Exception:
            try:
                el.click()
            except Exception:
                pass

        def _clear_field():
            try:
                el.clear()
            except Exception:
                pass
            try:
                driver.execute_script("arguments[0].value = '';", el)
            except Exception:
                pass

        def _read_value() -> str:
            try:
                return driver.execute_script("""
                    var el = arguments[0];
                    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') return el.value;
                    return el.textContent || '';
                """, el) or ""
            except Exception:
                return ""

        def _verify(got: str) -> bool:
            """Check if value is already in field, avoiding double-type."""
            if not got:
                return False
            v = value.strip().lower()
            g = got.strip().lower()
            return v in g or g in v

        _clear_field()

        # Strategy 1: React-friendly native value setter
        set_ok = driver.execute_script("""
            var el = arguments[0];
            var val = arguments[1];
            var tag = el.tagName.toLowerCase();
            var type = (el.getAttribute('type') || '').toLowerCase();
            if (tag === 'input' || tag === 'textarea') {
                var nativeSetter = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value'
                );
                if (nativeSetter && nativeSetter.set) {
                    nativeSetter.set.call(el, val);
                } else {
                    el.value = val;
                }
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                el.dispatchEvent(new Event('blur', {bubbles: true}));
                return true;
            }
            if (el.isContentEditable) {
                el.textContent = val;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                return true;
            }
            return false;
        """, el, value)
        if set_ok:
            got = _read_value()
            if _verify(got):
                return True, f"Typed \"{_sanitize(value, 40)}\" into [{ref}] \"{_sanitize(label, 30)}\""
            _clear_field()

        # Strategy 2: CDP Input.insertText
        try:
            driver.execute_cdp_cmd("Input.insertText", {"text": value})
            got = _read_value()
            if _verify(got):
                return True, f"Typed \"{_sanitize(value, 40)}\" into [{ref}] (CDP-insertText)"
        except Exception:
            pass
        _clear_field()

        # Strategy 3: send_keys
        try:
            el.send_keys(Keys.CONTROL + "a" + Keys.DELETE)
        except Exception:
            pass
        try:
            el.send_keys(value)
            got = _read_value()
            if _verify(got):
                return True, f"Typed \"{_sanitize(value, 40)}\" into [{ref}] (send_keys)"
        except Exception:
            pass
        _clear_field()

        # Strategy 4: CDP character-by-character
        _human_type_text(driver, value)

        return True, f"Typed \"{_sanitize(value, 40)}\" into [{ref}] (human-type)"
    except Exception as e:
        return False, f"TYPE failed: {e}"


def _do_select(driver, el: WebElement, option: str, label: str, ref: str) -> ActionResult:
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center', behavior:'instant'});", el)
        from selenium.webdriver.support.ui import Select
        select = Select(el)
        try:
            select.select_by_visible_text(option)
        except Exception:
            select.select_by_value(option)
        return True, f"Selected \"{_sanitize(option, 30)}\" in [{ref}]"
    except Exception as e:
        return False, f"SELECT failed: {e}"


def _do_check(driver, el: WebElement, label: str, ref: str) -> ActionResult:
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center', behavior:'instant'});", el)
        checked = el.is_selected()
        if not checked:
            el.click()
            return True, f"Checked [{ref}] \"{_sanitize(label)}\""
        return True, f"[{ref}] already checked"
    except Exception as e:
        return False, f"CHECK failed: {e}"


def _do_upload(driver, el: WebElement, file_path: str, label: str, ref: str) -> ActionResult:
    abs_path = os.path.abspath(file_path)
    try:
        # Find the actual file input
        file_input = driver.execute_script("""
            var ref = arguments[0];
            var all = document.querySelectorAll('input[type="file"]');
            for (var i = 0; i < all.length; i++) {
                if (all[i].offsetParent !== null) return all[i];
            }
            for (var i = 0; i < all.length; i++) {
                var r = all[i].getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return all[i];
            }
            return all[0] || null;
        """, el if el else None)
        if file_input:
            file_input.send_keys(abs_path)
            return True, f"Uploaded {os.path.basename(file_path)}"
    except Exception as e:
        return False, f"Upload failed: {e}"
    # Fallback: send_keys on the element itself
    try:
        el.send_keys(abs_path)
        return True, f"Uploaded {os.path.basename(file_path)} (fallback)"
    except Exception as e:
        return False, f"Upload failed: {e}"


# ── Label Injection + Screenshot Capture ──────────────────────────────────

def _inject_labels(driver, ref_map: dict) -> Path | None:
    """Overlay [eN] anchor labels on a screenshot using Pillow.

    Takes a screenshot, draws red [eN] badges at each element's viewport
    coordinates (from AX tree), and returns the labeled image path.
    This is purely Python-side image manipulation — no HTML injection needed,
    works with iframes, modals, shadow DOM, and any page complexity.
    """
    clean_path = _capture_screenshot(driver)
    if not clean_path:
        return None

    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        print("[inject_labels] Pillow not available — returning clean screenshot")
        return clean_path

    try:
        img = Image.open(clean_path)
        draw = ImageDraw.Draw(img)
        _vw, _vh = img.size

        # Load a legible font if available
        _font = None
        for _fn in ("C:/Windows/Fonts/consola.ttf", "C:/Windows/Fonts/arial.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
                     "/usr/share/fonts/TTF/DejaVuSansMono.ttf"):
            try:
                _font = ImageFont.truetype(_fn, 14)
                break
            except Exception:
                continue
        _font_name = getattr(_font, "font", "default") if _font else "default"

        # Determine text measurement method (Pillow compat: <10 uses textsize, >=10 uses textbbox)
        _has_textbbox = hasattr(draw, "textbbox")

        placed = 0
        for ref in sorted(ref_map, key=lambda r: int(r[1:])):
            info = ref_map[ref]
            x = info.get("x")
            y = info.get("y")
            if x is None or y is None:
                continue
            if x < 0 or y < 0 or x > _vw or y > _vh:
                continue

            label = f"[{ref}]"
            if _has_textbbox:
                tw, th = draw.textbbox((0, 0), label, font=_font)[2:4]
            else:
                tw, th = draw.textsize(label, font=_font)

            pad = 2
            rx, ry = x, y - th - pad * 2
            draw.rectangle([rx, ry, rx + tw + pad * 2, ry + th + pad], fill="#e53935")
            draw.text((rx + pad, ry + pad - 1), label, fill="white", font=_font)
            placed += 1

        labeled_path = clean_path.with_stem(clean_path.stem + "_lbld")
        img.save(labeled_path)
        try:
            os.unlink(str(clean_path))
        except Exception:
            pass
        print(f"[inject_labels] font={_font_name} textbbox={_has_textbbox} "
              f"img={_vw}x{_vh} placed={placed}/{len(ref_map)}")
        return labeled_path
    except Exception as _ex:
        print(f"[inject_labels] Pillow overlay FAILED: {_ex}")
        return clean_path


def _remove_labels(driver):
    try:
        driver.execute_script("""
            var c = document.getElementById('__ax_badge_container');
            if (c) c.remove();
        """)
    except Exception:
        pass


def _capture_screenshot(driver) -> Path | None:
    try:
        _tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        driver.save_screenshot(_tmp.name)
        _tmp.close()
        return Path(_tmp.name)
    except Exception:
        return None


def _compact_history(entries: list[str]) -> str:
    """Summarize old action history entries to save context budget.

    Counts actions by type and returns a short summary string.
    This is our equivalent of Claude Code's micro-compact and Codex CLI's
    /responses/compact — preserves the gist, drops verbose details.
    """
    if not entries:
        return "no actions"
    counts: dict[str, int] = {}
    ok_count = 0
    fail_count = 0
    for e in entries:
        for verb in ("TYPE", "CLICK", "SELECT", "CHECK", "UPLOAD", "SCROLL", "VERIFY", "DONE"):
            if f" {verb} " in e or e.startswith(f"T"):
                parts = e.split(": ", 1)
                action_part = parts[-1] if len(parts) > 1 else e
                for v in action_part.split():
                    if v in ("TYPE", "CLICK", "SELECT", "CHECK", "UPLOAD", "SCROLL", "VERIFY", "DONE"):
                        counts[v] = counts.get(v, 0) + 1
                        break
                break
        if "FAIL" in e or "✗" in e:
            fail_count += 1
        elif "✓" in e:
            ok_count += 1
    parts = [f"{k}={v}" for k, v in sorted(counts.items())]
    parts.append(f"ok={ok_count}")
    if fail_count:
        parts.append(f"fail={fail_count}")
    return ", ".join(parts)


def _execute_with_retry(driver, verb: str, ref: str, value: str, ref_map: dict,
                        profile_facts: str, upload_paths: dict | None,
                        log: Callable = print) -> tuple[bool, str]:
    """Execute action with retry-and-escalate strategy (Codex ToolOrchestrator pattern).

    CLICK actions get 3 escalating strategies before failure.
    TYPE/actions get 2 strategies (primary → fallback).
    All others pass through to execute_action directly.

    Returns (ok, message).
    """
    if verb != "CLICK":
        return execute_action(driver, verb, ref, value, ref_map,
                              profile_facts, upload_paths)

    # Strategy 1: Normal execute_action (resolve_ref → native click)
    ok, msg = execute_action(driver, "CLICK", ref, value, ref_map,
                             profile_facts, upload_paths)
    if ok:
        return True, msg

    log(f"[retry] CLICK {ref} failed ({msg}), trying strategy 2 (JS click)")

    # Strategy 2: JS-based click on resolved element
    el = resolve_ref(driver, ref, ref_map)
    if el is not None:
        try:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'}); "
                                  "arguments[0].click();", el)
            return True, "JS click"
        except Exception as e:
            log(f"[retry] JS click failed: {e}")

    # Strategy 3: Find element by position from ref_map and click via CDP
    log(f"[retry] JS click failed, trying strategy 3 (CDP coordinates)")
    try:
        info = ref_map.get(ref, {})
        cx = info.get("x")
        cy = info.get("y")
        if cx is not None and cy is not None:
            _do_click_via_cdp(driver, int(cx) + 5, int(cy) + 5)
            return True, f"CDP click at {cx},{cy}"
    except Exception as e:
        log(f"[retry] CDP click failed: {e}")

    return False, msg  # Return original error


def _do_click_via_cdp(driver, x: int, y: int):
    """Click at viewport coordinates via CDP Input.dispatchMouseEvent.

    Raises on failure — caller's retry loop handles fallback strategies.
    """
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": x, "y": y, "button": "left",
        "clickCount": 1,
    })
    driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
        "type": "mouseReleased", "x": x, "y": y, "button": "left",
        "clickCount": 1,
    })


def run_agent_loop(
    driver,
    llm_ask: Callable[[str, str, list | None], str],
    *,
    goal: str,
    profile_facts: str = "",
    upload_paths: dict | None = None,
    max_turns: int = 40,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    log: Callable = print,
) -> str:
    """Unified agent loop for both Easy Apply and External Apply.

    Args:
      driver: Selenium ChromeDriver for the job page
      llm_ask: fn(prompt, screenshot_b64, image_paths) -> str
      goal: description of what to do
      profile_facts: candidate profile text for context
      upload_paths: dict of upload file paths
      max_turns: max iterations before returning "fail"
      system_prompt: LLM system prompt
      log: logging function

    Returns "done", "stuck", or "fail".
    """
    # Clean any leftover temp screenshots from previous runs
    try:
        import tempfile as _tf
        _td = Path(_tf.gettempdir())
        for _old in _td.glob("tmp*.png"):
            try:
                _old.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass

    action_history: list[str] = []
    no_progress = 0
    last_action_sig = ""
    repeat_count = 0
    # Context budget — compact history when it exceeds threshold
    MAX_HISTORY_TOKENS = 3000
    _history_token_cost = 0

    for turn in range(1, max_turns + 1):
        _clear_cache()
        cleanup_markers(driver)

        # 1. SCAN the page
        ax_text, ref_map = scan_ax_tree(driver)
        if not ref_map or len(ref_map) < 3:
            dom_text, dom_map = scan_dom(driver)
            if dom_map:
                ax_text, ref_map = dom_text, dom_map
                log(f"[agent] Turn {turn}: DOM scan ({len(ref_map)} elements) — AX tree was sparse")
            else:
                # Fallback: try scanning inside iframes (common ATS pattern)
                _iframe_found = _try_iframe_scan(driver)
                if _iframe_found:
                    log(f"[agent] Turn {turn}: found elements inside iframe, re-scanning")
                    # Re-scan now that page context may have changed
                    ax_text, ref_map = scan_ax_tree(driver)
                    if ref_map and len(ref_map) >= 2:
                        log(f"[agent] Turn {turn}: AX scan after iframe switch — {len(ref_map)} elements")
                if not ref_map or len(ref_map) < 2:
                    # Before giving up, try re-running CTA detection
                    _cta = detect_and_click_cta(driver, log)
                    if _cta:
                        log(f"[agent] Turn {turn}: clicked delayed CTA \"{_cta}\" — re-scanning")
                        wait_for_page_stable(driver, timeout=1.0)
                        ax_text, ref_map = scan_ax_tree(driver)
                if not ref_map or len(ref_map) < 2:
                    # Last resort: scan ALL visible text on the page
                    log(f"[agent] Turn {turn}: AX+DOM scans empty, trying scan_text (visible text)")
                    text_text, text_map = scan_text(driver)
                    if text_map and len(text_map) >= 2:
                        ax_text, ref_map = text_text, text_map
                        _sample = list(ref_map.keys())[:5]
                        _sample_str = "; ".join(f"{r}:{ref_map[r].get('name','')[:30]}" for r in _sample)
                        log(f"[agent] Turn {turn}: scan_text found {len(ref_map)} visible elements — e.g. {_sample_str}")
                if not ref_map or len(ref_map) < 2:
                    # Try Easy Apply modal-specific scan (position:fixed modals)
                    _modal_text, _modal_map = easy_apply_scan_modal(driver)
                    if _modal_map and len(_modal_map) >= 2:
                        ax_text, ref_map = _modal_text, _modal_map
                        log(f"[agent] Turn {turn}: Easy Apply modal scan — {len(ref_map)} elements found")
                if not ref_map or len(ref_map) < 2:
                    # CDP deep scan that pierces closed shadow DOM
                    log(f"[agent] Turn {turn}: trying CDP deep scan (pierces shadow DOM)")
                    _deep_text, _deep_map = _deep_dom_scan(driver)
                    if _deep_map and len(_deep_map) >= 2:
                        ax_text, ref_map = _deep_text, _deep_map
                        log(f"[agent] Turn {turn}: CDP deep scan — {len(ref_map)} elements ({sum(1 for v in _deep_map.values() if v.get('backendNodeId'))} with backendNodeId)")
                if not ref_map or len(ref_map) < 2:
                    _log_page_diagnostic(driver, log)
                    log(f"[agent] Turn {turn}: no elements found on page")
                    time.sleep(0.3)
                    no_progress += 1
                    if no_progress >= 5:
                        return "stuck"
                    continue
        else:
            log(f"[agent] Turn {turn}: AX scan — {len(ref_map)} elements")

        # 2. BUILD prompt with page state (filled fields + what values + remaining)
        text_roles = {"textbox", "combobox", "searchbox", "textarea", "text input", "editabletext", "text"}
        filled_fields = [info for info in ref_map.values()
                         if info.get("role") in text_roles and info.get("value")]
        empty_fields = [info for info in ref_map.values()
                        if info.get("role") in text_roles and not info.get("value")]

        filled_summary = ""
        if filled_fields:
            filled_summary = "Filled fields:\n" + "\n".join(
                f"  [{r}] {info.get('name','')} = \"{_sanitize(info['value'], 30)}\""
                for r, info in ref_map.items()
                if info.get("role") in text_roles and info.get("value")
            ) + "\n\n"

        prompt = (
            f"{system_prompt}\n\n"
            f"Goal: {goal}\n\n"
            f"Page state: {len(filled_fields)} field(s) filled, {len(empty_fields)} field(s) empty, "
            f"{len(ref_map)} total interactive elements.\n\n"
            f"{filled_summary}"
            f"Interactive elements (with viewport positions @x,y):\n{ax_text}\n\n"
        )
        if profile_facts:
            prompt += f"Candidate profile:\n{profile_facts}\n\n"
        if action_history:
            # Context compaction: when history exceeds threshold, summarize old entries
            _history_text = "\n".join(action_history)
            _history_token_cost = len(_history_text)
            if _history_token_cost > MAX_HISTORY_TOKENS and turn > 5:
                # Keep newest 4 entries, summarize the rest
                _old = action_history[:-4]
                _new = action_history[-4:]
                _summary = _compact_history(_old)
                action_history = _new[:]
                action_history.insert(0, f"[compact: {_summary}]")
                log(f"[agent] Compacted action history: {_summary}")
            prompt += f"Recent actions:\n" + "\n".join(action_history[-8:]) + "\n\n"

        email_block = get_cached_emails()
        if email_block:
            prompt += f"{email_block}\n\n"

        prompt += "What are your next actions?"

        # 3. Capture screenshot and overlay [eN] anchor labels via Pillow
        screenshot_path = _inject_labels(driver, ref_map)
        image_paths = [screenshot_path] if screenshot_path else None

        # 4. ASK Gemini — text + screenshot with [eN] badges for visual anchoring
        try:
            reply = (llm_ask(prompt, "", image_paths) or "").strip()
        finally:
            # Clean up temp screenshot file immediately after Gemini has it
            if screenshot_path:
                try:
                    os.unlink(str(screenshot_path))
                    log(f"[agent] Deleted temp screenshot {screenshot_path.name}")
                except Exception:
                    pass
            screenshot_path = None  # prevent double-free

        log(f"[agent] Gemini: {_sanitize(reply, 150)}")

        # 7. PARSE actions (multiple per turn supported)
        actions = parse_actions(reply)
        if not actions:
            log(f"[agent] Could not parse any action from: {reply[:150]!r}")
            no_progress += 1
            if no_progress >= 3:
                return "stuck"
            continue

        # 8. EXECUTE all actions in batch
        for verb, ref, value in actions:
            if verb == "DONE":
                log(f"[agent] Gemini says DONE — submitting.")
                return "done"
            if verb == "STUCK":
                log(f"[agent] Gemini says STUCK.")
                return "stuck"
            if verb == "WAIT":
                try:
                    _sec = float(value)
                    log(f"[agent] WAIT {_sec}s")
                    time.sleep(_sec)
                    ok, msg = True, f"waited {_sec}s"
                except Exception as e:
                    ok, msg = False, str(e)
                # Log and continue without calling _execute_with_retry
                log(f"[agent] {'✓' if ok else '✗'} WAIT: {msg}")
                # Track progress for WAIT
                if ok:
                    no_progress = 0
                # Skip the _execute_with_retry and logging below
                _skip_remaining = True
            else:
                _skip_remaining = False

            if not _skip_remaining:
                ok, msg = _execute_with_retry(driver, verb, ref, value, ref_map,
                                              profile_facts, upload_paths, log)
                log(f"[agent] {'✓' if ok else '✗'} {verb} {ref or ''}: {msg}")

            # Human-like delay between actions (longer after page clicks)
            if verb in ("TYPE", "SELECT", "CHECK", "UPLOAD"):
                _human_delay(FIELD_DELAY_MIN, FIELD_DELAY_MAX)
            elif verb == "CLICK":
                _human_delay(PAGE_DELAY_MIN, PAGE_DELAY_MAX)

            # Track progress
            action_sig = f"{verb}:{ref}:{value}"
            if action_sig == last_action_sig:
                repeat_count += 1
            else:
                repeat_count = 0
            last_action_sig = action_sig

            if ok:
                no_progress = 0
                action_history.append(f"T{turn}: {verb} {ref} \"{_sanitize(value or '', 30)}\"")
            else:
                no_progress += 1
                action_history.append(f"T{turn}: FAIL {verb} {ref}: {msg[:60]}")

            # Detect loops
            if repeat_count >= 5:
                log(f"[agent] Repeated action {action_sig!r} 5 times — stuck.")
                return "stuck"
            if no_progress >= 5:
                log(f"[agent] {no_progress} consecutive failures — stuck.")
                return "stuck"

            time.sleep(0.03)

        # Small settle between turn batches
        time.sleep(0.05)

    log(f"[agent] Max turns ({max_turns}) reached.")
    return "fail"


def parse_action(text: str) -> tuple[str, str, str]:
    """Parse a single action line from Gemini.

    Searches for action keywords ANYWHERE in the text (Gemini may include
    explanations before the action). Returns (verb, ref, value).
    Grammar:
      CLICK [eN]         CLICK [eN] "label"
      TYPE [eN] "value"
      SELECT [eN] "option"
      CHECK [eN]
      UPLOAD [eN] resume
      SCROLL down         SCROLL up
      WAIT 2              WAIT 5   (wait N seconds for page to update)
      VERIFY email        VERIFY sms
      DONE                 STUCK
    """
    if not text or not isinstance(text, str):
        return ("", "", "")
    s = text.strip()
    if not s:
        return ("", "", "")

    quotes = re.findall(r'"([^"]*)"', s)
    ref_match = re.search(r'\[e(\d+)\]', s)
    ref = f"e{ref_match.group(1)}" if ref_match else ""

    # Search for DONE/STUCK keywords anywhere in text
    if re.search(r'\bDONE\b', s):
        return ("DONE", "", "")
    if re.search(r'\bSTUCK\b', s):
        return ("STUCK", "", "")

    # Search for known action patterns anywhere in text
    # Order matters: more specific patterns first
    action_patterns = [
        (r'\bSCROLL\s+(down|up)\b', lambda m: ("SCROLL", "", m.group(1).lower())),
        (r'\bWAIT\s+(\d+)\b', lambda m: ("WAIT", "", m.group(1))),
        (r'\bTYPE\s+\[e(\d+)\]\s+"([^"]*)"', lambda m: ("TYPE", f"e{m.group(1)}", m.group(2))),
        (r'\bSELECT\s+\[e(\d+)\]\s+"([^"]*)"', lambda m: ("SELECT", f"e{m.group(1)}", m.group(2))),
        (r'\bCLICK\s+\[e(\d+)\]', lambda m: ("CLICK", f"e{m.group(1)}", quotes[0] if quotes else "")),
        (r'\bCHECK\s+\[e(\d+)\]', lambda m: ("CHECK", f"e{m.group(1)}", "")),
        (r'\bUPLOAD\s+\[e(\d+)\]', lambda m: (
            "UPLOAD", f"e{m.group(1)}",
            quotes[0] if quotes else (s.split()[-1] if len(s.split()) > 1 else "resume")
        )),
        (r'\bVERIFY\s+(email|sms)\b', lambda m: ("VERIFY", "", m.group(1).lower())),
    ]

    for pattern, extractor in action_patterns:
        m = re.search(pattern, s)
        if m:
            return extractor(m)

    return ("", "", "")


def parse_actions(text: str) -> list[tuple[str, str, str]]:
    """Parse MULTIPLE action lines from Gemini.

    Splits by newline and parses each non-empty line individually.
    Returns list of (verb, ref, value) tuples. Empty if no actions found.
    """
    if not text or not isinstance(text, str):
        return []
    actions: list[tuple[str, str, str]] = []
    for line in text.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        verb, ref, value = parse_action(line)
        if verb:
            actions.append((verb, ref, value))
    if not actions:
        # Fallback: try parsing the full text as one action
        verb, ref, value = parse_action(text)
        if verb:
            actions.append((verb, ref, value))
    return actions


# ── Easy Apply Specific Helpers ─────────────────────────────────────────────

def easy_apply_detect_modal(driver) -> WebElement | None:
    """Find the LinkedIn Easy Apply modal element using JS-based detection.

    Uses shadow-piercing text extraction and input queries because the
    modal's artdeco components use shadow DOM — innerText and querySelector
    do NOT cross shadow boundaries.
    """
    try:
        modal = driver.execute_script("""
            function isVisible(el) {
                if (!el) return false;
                var cs = window.getComputedStyle(el);
                return cs.display !== 'none' && cs.visibility !== 'hidden';
            }
            function deepText(root) {
                if (!root || root.nodeType === 3) return root ? root.textContent : '';
                var t = '';
                if (root.shadowRoot) t += deepText(root.shadowRoot);
                for (var c = root.firstChild; c; c = c.nextSibling)
                    t += deepText(c);
                return t;
            }
            function hasFormFields(root) {
                if (!root) return false;
                var sel = 'input:not([type=hidden]):not([disabled]), textarea:not([disabled]), select:not([disabled]), [role="combobox"]:not([disabled]), [role="textbox"]:not([disabled])';
                if (root.querySelector(sel)) return true;
                if (root.shadowRoot && root.shadowRoot.querySelector(sel)) return true;
                for (var i = 0; i < root.children.length; i++)
                    if (hasFormFields(root.children[i])) return true;
                return false;
            }
            var sels = [
                'div.jobs-easy-apply-modal',
                'div.jobs-easy-apply-content',
                '[data-test-modal]',
                '[aria-label="Easy Apply"]',
                'div.artdeco-modal[role="dialog"]',
                'artdeco-modal[role="dialog"]',
                '[role="dialog"]',
            ];
            for (var i = 0; i < sels.length; i++) {
                var el = document.querySelector(sels[i]);
                if (el && isVisible(el)) return el;
            }
            // Any visible dialog with apply keywords via shadow-piercing deepText
            var dialogs = document.querySelectorAll('[role="dialog"]');
            for (var i = 0; i < dialogs.length; i++) {
                var d = dialogs[i];
                if (!isVisible(d)) continue;
                var txt = deepText(d).toLowerCase();
                if (txt.indexOf('apply to') !== -1 || txt.indexOf('contact info') !== -1
                    || txt.indexOf('submit application') !== -1 || txt.indexOf('easy apply') !== -1
                    || txt.indexOf('resume') !== -1 || txt.indexOf('next') !== -1
                    || txt.indexOf('review your') !== -1) {
                    return d;
                }
                if (hasFormFields(d)) return d;
            }
            return null;
        """)
        if modal:
            return modal
    except Exception:
        pass
    # Fallback: Selenium-based detection (expanded selectors)
    for sel in (
        'div.jobs-easy-apply-modal',
        'div.jobs-easy-apply-content',
        'div.artdeco-modal[role="dialog"]',
        '[data-test-modal]',
        '[aria-modal="true"]',
        '[role="dialog"]',
    ):
        try:
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            for el in els:
                try:
                    if el.is_displayed() and el.size.get("width", 0) > 200:
                        return el
                except Exception:
                    continue
        except Exception:
            continue
    return None


def easy_apply_click_primary(driver) -> tuple[bool, str]:
    """Click the primary forward button in the Easy Apply modal.

    Priority: Submit > Review > Next/Continue > Save.
    Never clicks Back/Dismiss/Close.
    Returns (clicked, aria_label).
    """
    modal = easy_apply_detect_modal(driver)
    if not modal:
        return False, ""
    try:
        result = driver.execute_script("""
            var modal = arguments[0];
            var footer = modal.querySelector('footer, .jobs-easy-apply-footer, [class*="footer"]') || modal;
            var btns = footer.querySelectorAll('button, [role="button"]');
            var primaryAria = [
                "submit application", "review your application", "review",
                "continue to next step", "next", "save", "done",
            ];
            var skipAria = ["back", "dismiss", "close", "discard", "save this"];
            var best = null, bestScore = 99;
            for (var i = 0; i < btns.length; i++) {
                var b = btns[i];
                if (b.disabled) continue;
                var bs = window.getComputedStyle(b);
                if (bs.display === 'none' || bs.visibility === 'hidden') continue;
                var aria = (b.getAttribute('aria-label') || '').toLowerCase().trim();
                var txt = (b.innerText || '').toLowerCase().trim();
                var key = aria || txt;
                if (!key) continue;
                var skip = false;
                for (var j = 0; j < skipAria.length; j++) {
                    if (key.indexOf(skipAria[j]) !== -1) { skip = true; break; }
                }
                if (skip) continue;
                for (var j = 0; j < primaryAria.length; j++) {
                    if (key === primaryAria[j] || key.indexOf(primaryAria[j]) !== -1) {
                        if (j < bestScore) { bestScore = j; best = b; }
                        break;
                    }
                }
            }
            if (!best) return null;
            try { best.scrollIntoView({block:'center'}); } catch(e) {}
            try { best.click(); }
            catch(e) { try { best.dispatchEvent(new MouseEvent('click', {bubbles:true})); } catch(ex) {} }
            return best.getAttribute('aria-label') || best.innerText || '';
        """, modal)
        if result:
            return True, str(result).strip()
    except Exception:
        pass
    return False, ""


def easy_apply_scan_modal(driver) -> tuple[str, dict]:
    """AX-scan just the Easy Apply modal (scope-limited).

    Returns (formatted_text, ref_map) for elements inside the modal only.
    """
    modal = easy_apply_detect_modal(driver)
    if not modal:
        return "", {}
    modal_el = modal

    # Use JS to scope the AX tree (not possible with CDP directly),
    # but we can fall back to DOM scan scoped to the modal.
    try:
        elements = driver.execute_script("""
            var modal = arguments[0];
            if (!modal) return [];
            var inputs = modal.querySelectorAll(
                'input:not([type=hidden]):not([disabled]), '
                + 'textarea:not([disabled]), '
                + 'select:not([disabled]), '
                + 'button:not([disabled]), '
                + '[role=textbox]:not([disabled]), '
                + '[role=combobox]:not([disabled]), '
                + '[role=checkbox]:not([disabled]), '
                + '[role=radio]:not([disabled])'
            );
            var results = [];
            for (var i = 0; i < inputs.length; i++) {
                var el = inputs[i];
                var label = '';
                if (el.getAttribute('aria-label')) label = el.getAttribute('aria-label');
                else if (el.placeholder) label = el.placeholder;
                else if (el.id) {
                    var lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                    if (lbl) label = lbl.textContent.replace(/[*]/g, '').trim();
                }
                if (!label) {
                    var parent = el.closest('label, .fb-form-element, [class*="form"]');
                    if (parent) {
                        var txt = parent.textContent.replace(/[*]/g, '').trim();
                        label = txt.substring(0, 80);
                    }
                }
                var val = '';
                if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') val = el.value || '';
                var elType = el.getAttribute('type') || el.tagName.toLowerCase();
                results.push({
                    role: el.getAttribute('role') || elType,
                    name: label || '',
                    required: el.hasAttribute('required') || el.getAttribute('aria-required') === 'true',
                    value: val,
                    tag: el.tagName,
                    id: el.id || '',
                });
            }
            return results;
        """, modal_el)
    except Exception:
        return "", {}

    if not elements:
        return "", {}

    ref_map = {}
    lines = []
    for i, info in enumerate(elements, 1):
        ref = f"e{i}"
        ref_map[ref] = info
        name_str = f" \"{info['name']}\"" if info["name"] else ""
        req_str = " required" if info["required"] else ""
        val_str = f" [{info['value']}]" if info.get("value") else ""
        lines.append(f"  [{ref}] {info['role']}{name_str}{val_str}{req_str}")

    return "\n".join(lines), ref_map


def easy_apply_autofill_known(driver, profile_dict: dict | None) -> int:
    """Pre-fill known fields in the Easy Apply modal from profile_dict.

    Returns count of fields filled.
    """
    if not profile_dict:
        return 0
    _, ref_map = easy_apply_scan_modal(driver)
    if not ref_map:
        return 0
    filled = 0
    for ref, info in ref_map.items():
        lbl = (info.get("name") or "").strip().rstrip("*✱").strip().lower()
        if not lbl:
            continue
        val = _resolve_label(lbl, profile_dict)
        if not val:
            continue
        el = resolve_ref(driver, ref, ref_map)
        if el is None:
            continue
        # Only fill empty fields
        try:
            existing = driver.execute_script(
                "return arguments[0].value || arguments[0].textContent || '';", el
            ) or ""
            if existing.strip():
                continue
        except Exception:
            pass
        ok, _ = _do_type(driver, el, val, lbl, ref)
        if ok:
            filled += 1
    return filled


def _resolve_label(label: str, pd: dict) -> str | None:
    """Map a form field label to a value from profile_dict."""
    if not label or not pd:
        return None
    if any(kw in label for kw in ("email", "e-mail")):
        return pd.get("email") or pd.get("secondary_email") or ""
    if "phone" in label or "mobile" in label or "cell" in label:
        return pd.get("phone") or ""
    if "first name" in label or "first" in label:
        fn = pd.get("first_name") or (pd.get("name", "").split()[0] if pd.get("name") else "")
        return fn
    if "last name" in label or "last" in label:
        parts = (pd.get("name") or "").split()
        return pd.get("last_name") or (parts[-1] if len(parts) > 1 else "")
    if "full name" in label or "your name" in label:
        return pd.get("name") or f"{pd.get('first_name','')} {pd.get('last_name','')}"
    if "linkedin" in label:
        return pd.get("linkedin_url") or ""
    if "github" in label:
        return pd.get("github_url") or ""
    if "portfolio" in label or "website" in label or "personal" in label:
        return pd.get("portfolio_url") or ""
    if "city" in label:
        return pd.get("city") or pd.get("current_city") or ""
    if "state" in label:
        return pd.get("state") or ""
    if "zip" in label or "postal" in label or "post code" in label:
        return pd.get("zip_code") or ""
    if "address" in label or "street" in label:
        return pd.get("address_line_1") or ""
    if "university" in label or "school" in label or "college" in label or "education" in label:
        return pd.get("current_university") or ""
    if "degree" in label:
        return pd.get("current_degree") or ""
    if "graduation" in label or "grad year" in label:
        return str(pd.get("graduation_year") or "")
    if "gpa" in label:
        return str(pd.get("gpa") or "")
    if "location" in label:
        return pd.get("current_location") or f"{pd.get('city','')}, {pd.get('state','')}"
    if "pronoun" in label:
        return pd.get("pronouns") or ""
    return None


# ── Easy Apply Flow ─────────────────────────────────────────────────────────

def easy_apply_flow(
    driver, profile_dict: dict | None, llm_ask: Callable | None,
    upload_paths: dict | None = None, log: Callable = print,
) -> str:
    """CDP-based fast-path for LinkedIn Easy Apply modal.

    Steps:
      0. Check if modal is already open (skips click if so)
      1. Click "Easy Apply" button on job page via CDP
      2. Wait for modal dialog
      3. Loop until done:
         - CDP/JS scan modal for all form fields (shadow-piercing)
         - Pre-fill known fields from profile_dict
         - Use llm_ask for unknown text fields
         - Click Next/Review/Submit
      4. Detect confirmation page

    Returns "done", "stuck", or "fail".
    """
    # ── Diagnostics accumulator ──
    _diag_fields_found = 0
    _diag_filled_auto = 0
    _diag_filled_llm = 0
    _diag_llm_called = False
    _diag_primary_btn_ever = False
    _diag_modal_closed = False
    _diag_last_progress: int | None = None

    # ── Step 0: Modal already open? ──
    modal = easy_apply_detect_modal(driver)
    if modal:
        log("[easy] Modal already open — skipping click")
    else:
        # ── Step 1: Click Easy Apply ──
        btn_text = _click_easy_apply_button(driver, log)
        if not btn_text:
            log("[easy] No Easy Apply button found on page")
            _capture_diagnostics("easy", "stuck", "no_easy_apply_button",
                fail_detail="Easy Apply button not found by any selector",
                steps_taken=0)
            return "stuck"
        # ── Step 2: Wait for modal ──
        modal = _wait_for_modal(driver, timeout=6.0, log=log)
        if not modal:
            log("[easy] Modal did not appear after clicking Easy Apply")
            _capture_diagnostics("easy", "stuck", "modal_not_open",
                fail_detail="Easy Apply clicked but modal did not appear within 6s",
                steps_taken=0)
            return "stuck"

    # ── Step 3: Multi-step form loop ──
    MAX_STEPS = 10
    no_progress = 0
    last_progress = -1
    filled_fields: set[str] = set()

    for step in range(1, MAX_STEPS + 1):
        modal = easy_apply_detect_modal(driver)
        if not modal:
            log(f"[easy] Step {step}: modal closed — checking if done")
            done, reason = detect_application_done(driver)
            if done:
                _capture_diagnostics("easy", "done", "modal_closed_done",
                    fail_detail="Modal closed and confirmation detected",
                    fields_found=_diag_fields_found,
                    fields_filled_auto=_diag_filled_auto,
                    fields_filled_llm=_diag_filled_llm,
                    llm_called=_diag_llm_called,
                    progress_pct=_diag_last_progress,
                    steps_taken=step,
                    primary_btn_found=_diag_primary_btn_ever,
                    modal_closed=True)
                return "done"
            _diag_modal_closed = True
            _capture_diagnostics("easy", "stuck", "modal_closed",
                fail_detail=f"Modal closed unexpectedly at step {step}",
                fields_found=_diag_fields_found,
                fields_filled_auto=_diag_filled_auto,
                fields_filled_llm=_diag_filled_llm,
                llm_called=_diag_llm_called,
                progress_pct=_diag_last_progress,
                steps_taken=step,
                primary_btn_found=_diag_primary_btn_ever,
                modal_closed=True)
            return "stuck"

        # Scan fields inside modal
        fields = _scan_modal_fields(driver, modal)
        if not fields:
            # Fallback: scan full document (modal might not be the right root)
            log(f"[easy] Step {step}: modal scan empty — trying full-document scan")
            fields = _scan_modal_fields(driver, None)
            if not fields:
                log(f"[easy] Step {step}: no fields found in modal")
                time.sleep(0.5)
                no_progress += 1
                if no_progress >= 3:
                    _capture_diagnostics("easy", "stuck", "fields_not_found",
                        fail_detail=f"No form fields after 3 scans (step {step})",
                        fields_found=_diag_fields_found,
                        fields_filled_auto=_diag_filled_auto,
                        fields_filled_llm=_diag_filled_llm,
                        llm_called=_diag_llm_called,
                        progress_pct=_diag_last_progress,
                        steps_taken=step,
                        primary_btn_found=_diag_primary_btn_ever,
                        modal_closed=_diag_modal_closed)
                    return "stuck"
                continue

        log(f"[easy] Step {step}: {len(fields)} fields in modal")
        _diag_fields_found += len(fields)

        # Pre-fill from profile_dict
        prefill_count = 0
        llm_count = 0
        for f in fields:
            if f["ref"] in filled_fields:
                continue
            val = _resolve_label(f["label"], profile_dict or {})
            if val:
                _fill_field_cdp(driver, f, val)
                filled_fields.add(f["ref"])
                prefill_count += 1
        if prefill_count:
            log(f"[easy] Step {step}: pre-filled {prefill_count} fields")
        _diag_filled_auto += prefill_count

        # Use LLM for remaining text fields
        llm_used_this_step = False
        if llm_ask and any(
            f["type"] in ("text", "textarea", "combobox")
            and f["ref"] not in filled_fields
            for f in fields
        ):
            unknown = [
                f for f in fields
                if f["type"] in ("text", "textarea", "combobox")
                and f["ref"] not in filled_fields
            ]
            prompt = _build_field_prompt(unknown, profile_dict)
            screenshot_b64 = _capture_screenshot(driver)
            answer = llm_ask(prompt, screenshot_b64, None)
            parsed = _parse_field_values(answer)
            for ref, val in parsed.items():
                match = next((f for f in unknown if f["ref"] == ref), None)
                if match and val:
                    _fill_field_cdp(driver, match, val)
                    filled_fields.add(ref)
                    llm_count += 1
            log(f"[easy] Step {step}: LLM filled {llm_count} fields")
            llm_used_this_step = True
        if llm_used_this_step:
            _diag_llm_called = True
        _diag_filled_llm += llm_count

        # Click primary button
        clicked = _click_modal_primary(driver)
        log(f"[easy] Step {step}: primary button click {'OK' if clicked else 'NO BTN'}")
        if clicked:
            _diag_primary_btn_ever = True
        time.sleep(0.8)
        wait_for_page_stable(driver, timeout=1.0)

        # Check progress
        new_progress = _get_modal_progress(driver)
        if new_progress is not None:
            if new_progress == last_progress:
                no_progress += 1
                if no_progress >= 3:
                    log(f"[easy] Progress stuck at {new_progress}%")
                    _capture_diagnostics("easy", "stuck", "progress_stuck",
                        fail_detail=f"Progress stuck at {new_progress}% for 3+ steps",
                        fields_found=_diag_fields_found,
                        fields_filled_auto=_diag_filled_auto,
                        fields_filled_llm=_diag_filled_llm,
                        llm_called=_diag_llm_called,
                        progress_pct=new_progress,
                        steps_taken=step,
                        primary_btn_found=_diag_primary_btn_ever,
                        modal_closed=_diag_modal_closed)
                    return "stuck"
            else:
                no_progress = 0
                log(f"[easy] Progress: {last_progress}% -> {new_progress}%")
            last_progress = new_progress
            _diag_last_progress = new_progress

        # Check done/confirmation
        done, reason = detect_application_done(driver)
        if done:
            log(f"[easy] Done: {reason}")
            _capture_diagnostics("easy", "done", "confirmation_page",
                fail_detail=f"Confirmation page detected: {reason}",
                fields_found=_diag_fields_found,
                fields_filled_auto=_diag_filled_auto,
                fields_filled_llm=_diag_filled_llm,
                llm_called=_diag_llm_called,
                progress_pct=_diag_last_progress,
                steps_taken=step,
                primary_btn_found=_diag_primary_btn_ever,
                modal_closed=_diag_modal_closed)
            return "done"

        if not easy_apply_detect_modal(driver) and not _has_next_button(driver):
            log("[easy] Modal closed and no next button — done")
            _capture_diagnostics("easy", "done", "modal_closed_no_next",
                fail_detail="Modal closed and no next form page detected",
                fields_found=_diag_fields_found,
                fields_filled_auto=_diag_filled_auto,
                fields_filled_llm=_diag_filled_llm,
                llm_called=_diag_llm_called,
                progress_pct=_diag_last_progress,
                steps_taken=step,
                primary_btn_found=_diag_primary_btn_ever,
                modal_closed=True)
            return "done"

    log("[easy] Max steps reached — stuck")
    _capture_diagnostics("easy", "stuck", "max_steps",
        fail_detail=f"Max steps reached ({MAX_STEPS})",
        fields_found=_diag_fields_found,
        fields_filled_auto=_diag_filled_auto,
        fields_filled_llm=_diag_filled_llm,
        llm_called=_diag_llm_called,
        progress_pct=_diag_last_progress,
        steps_taken=MAX_STEPS,
        primary_btn_found=_diag_primary_btn_ever,
        modal_closed=_diag_modal_closed)
    return "stuck"


def _click_easy_apply_button(driver, log: Callable) -> str:
    """CDP-click the Easy Apply button on LinkedIn job page."""
    try:
        result = driver.execute_script(r"""
            var sels = [
                'a[data-view-name="job-apply-button"]',
                'button.jobs-apply-button',
                '.jobs-apply-button button',
                'button:has(span:contains("Easy Apply"))',
                '[aria-label*="Easy Apply"]',
            ];
            for (var i = 0; i < sels.length; i++) {
                var els = document.querySelectorAll(sels[i]);
                for (var j = 0; j < els.length; j++) {
                    var el = els[j];
                    if (el.offsetParent === null) continue;
                    var cs = window.getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    if (parseFloat(cs.opacity) < 0.1) continue;
                    var txt = (el.innerText || el.getAttribute('aria-label') || '').trim();
                    if (txt.toLowerCase().indexOf('easy apply') === -1) continue;
                    el.scrollIntoView({block:'center'});
                    var r = el.getBoundingClientRect();
                    var cx = r.left + r.width/2, cy = r.top + r.height/2;
                    return JSON.stringify({ found: true, text: txt.substring(0,80), x: cx, y: cy });
                }
            }
            return JSON.stringify({ found: false });
        """)
        data = json.loads(result)
        if data.get("found"):
            x, y = data["x"], data["y"]
            _do_click_via_cdp(driver, x, y, "left")
            _human_delay(0.3, 0.6)
            log(f"[easy] CDP-clicked Easy Apply at ({x:.0f},{y:.0f})")
            return data["text"]
    except Exception as e:
        log(f"[easy] Easy Apply click failed: {e}")
    return ""


def _wait_for_modal(driver, timeout: float = 6.0, log: Callable = print):
    """Wait for Easy Apply modal to appear."""
    end = time.time() + timeout
    while time.time() < end:
        modal = easy_apply_detect_modal(driver)
        if modal:
            return modal
        time.sleep(0.2)
    return None


def _scan_modal_fields(driver, modal=None) -> list[dict]:
    """Scan for all interactive form fields with labels.

    Recursively traverses shadow roots (open) and slot-assigned content
    because LinkedIn's artdeco-* components use open shadow DOM with
    <slot> elements — standard querySelectorAll stops at shadow boundaries
    and regular children traversal misses slot-projected elements.

    If modal is None, scans the full document (most robust).
    """
    try:
        return json.loads(driver.execute_script(r"""
            var modal = arguments[0];
            function isVisible(el) {
                if (!el) return false;
                var cs = window.getComputedStyle(el);
                return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0;
            }
            function deepText(root) {
                if (!root || root.nodeType === 3) return root ? root.textContent : '';
                var t = '';
                if (root.shadowRoot) t += deepText(root.shadowRoot);
                for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                return t;
            }
            function deepQueryAll(root, sel) {
                var r = [];
                try { r = r.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                if (root.shadowRoot) {
                    r = r.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                    for (var i = 0; i < root.shadowRoot.children.length; i++)
                        r = r.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                }
                for (var i = 0; i < root.children.length; i++)
                    r = r.concat(deepQueryAll(root.children[i], sel));
                if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                    var assigned = root.assignedElements();
                    for (var a = 0; a < assigned.length; a++)
                        r = r.concat(deepQueryAll(assigned[a], sel));
                }
                return r;
            }
            function deepClosest(el, sel) {
                while (el) {
                    try { if (el.matches(sel)) return el; } catch(e) {}
                    var gn = el.getRootNode ? el.getRootNode() : null;
                    if (gn && gn instanceof ShadowRoot) el = gn.host;
                    else el = el.parentElement;
                }
                return null;
            }
            function deepLabel(el) {
                var aria = el.getAttribute('aria-label');
                if (aria) return aria;
                var lid = el.getAttribute('aria-labelledby');
                if (lid) { var lbl = document.getElementById(lid); if (lbl) return deepText(lbl).trim(); }
                var id = el.id;
                if (id) { var fl = document.querySelector('label[for="' + CSS.escape(id) + '"]'); if (fl) return deepText(fl).trim(); }
                var p = deepClosest(el, 'label');
                if (p) return deepText(p).trim();
                var parent = el.parentElement;
                for (var d = 0; d < 5 && parent; d++) {
                    var prev = parent.previousElementSibling;
                    if (prev) { var pt = deepText(prev).trim(); if (pt) return pt; }
                    try {
                        var children = parent.querySelectorAll(':scope > *');
                        for (var c = 0; c < children.length; c++) {
                            if (children[c] === el) break;
                            var ct = deepText(children[c]).trim();
                            if (ct) return ct;
                        }
                    } catch(e) {}
                    parent = parent.parentElement;
                }
                var placeholder = el.getAttribute('placeholder');
                if (placeholder) return placeholder;
                var title = el.getAttribute('title');
                if (title) return title;
                return '';
            }
            if (!window.__easy_apply_field_els) window.__easy_apply_field_els = [];
            window.__easy_apply_field_els = [];
            var results = [];
            var root = modal || document.documentElement;
            var inputs = deepQueryAll(root, 'input:not([type=hidden]), textarea, select, [role="combobox"], [role="textbox"], [role="listbox"], [role="checkbox"], [role="radio"]');
            for (var i = 0; i < inputs.length; i++) {
                var el = inputs[i];
                if (!isVisible(el)) continue;
                var tag = el.tagName.toLowerCase();
                var type = (el.getAttribute('type') || tag).toLowerCase();
                var role = el.getAttribute('role') || '';
                var ftype = type;
                if (role === 'combobox' || role === 'listbox') ftype = 'combobox';
                if (role === 'checkbox') ftype = 'checkbox';
                if (role === 'radio') { continue; }
                if (role === 'textbox') ftype = 'text';
                if (tag === 'textarea') ftype = 'textarea';
                if (tag === 'select') ftype = 'select';
                if (type === 'file') ftype = 'upload';
                if (type === 'checkbox') ftype = 'checkbox';
                if (type === 'radio') continue;
                var label = deepLabel(el);
                window.__easy_apply_field_els.push(el);
                results.push({
                    ref: 'e' + (i + 1),
                    label: label,
                    type: ftype,
                    required: el.hasAttribute('required') || el.getAttribute('aria-required') === 'true',
                    id: el.id || '',
                    placeholder: el.getAttribute('placeholder') || '',
                    value: el.value || '',
                    tag: tag,
                    _idx: window.__easy_apply_field_els.length - 1,
                });
            }
            // Radio groups
            var radios = deepQueryAll(modal, 'input[type="radio"]');
            var groups = {};
            for (var i = 0; i < radios.length; i++) {
                var r = radios[i];
                if (!isVisible(r)) continue;
                var name = r.getAttribute('name') || '__orphan';
                if (!groups[name]) groups[name] = { options: [], legend: '' };
                var parent = deepClosest(r, 'fieldset');
                if (parent) {
                    var leg = parent.querySelector('legend');
                    if (leg && !groups[name].legend) groups[name].legend = deepText(leg).trim();
                }
                var optId = r.id;
                var optLabel = null;
                if (optId) { try { optLabel = document.querySelector('label[for="' + CSS.escape(optId) + '"]'); } catch(e) {} }
                var optText = optLabel ? deepText(optLabel).trim() : (r.parentElement ? deepText(r.parentElement).trim() : '');
                groups[name].options.push({ value: r.value, text: optText, checked: r.checked });
            }
            for (var name in groups) {
                var g = groups[name];
                if (g.options.length === 0) continue;
                results.push({
                    ref: 'e' + (results.length + 1),
                    label: g.legend || name,
                    type: 'radio',
                    required: true,
                    id: '',
                    placeholder: '',
                    value: '',
                    tag: 'input',
                    options: g.options,
                });
            }
            return JSON.stringify(results);
        """, modal))
    except Exception:
        return []


def _fill_field_cdp(driver, field: dict, value: str):
    """Fill a form field using CDP.

    Uses JS-stored element references (window.__easy_apply_field_els)
    for shadow-DOM elements. Falls back to _find_field_el for light DOM.
    All operations for text fields happen in a single JS call to avoid stale refs.
    """
    if not value:
        return
    try:
        _idx = field.get("_idx")
        if _idx is not None:
            el_found = bool(driver.execute_script("""
                var refs = window.__easy_apply_field_els;
                return refs && refs[arguments[0]] != null;
            """, _idx))
            if not el_found:
                return
        ftype = field["type"]
        if ftype in ("text", "textarea"):
            # Single JS call: focus, set value, dispatch events
            driver.execute_script("""
                var refs = window.__easy_apply_field_els;
                var el = arguments[0] != null && refs ? refs[arguments[0]] : null;
                if (!el) { el = arguments[2]; if (!el) return; }
                el.focus();
                el.value = arguments[1];
                el.dispatchEvent(new Event('input', {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                el.dispatchEvent(new Event('blur', {bubbles:true}));
            """, _idx, value, None if _idx is not None else _find_field_el(driver, field))

        elif ftype == "combobox":
            # Combobox needs character-by-character typing to trigger autocomplete
            driver.execute_script("""
                var refs = window.__easy_apply_field_els;
                var el = arguments[0] != null && refs ? refs[arguments[0]] : null;
                if (!el) { el = arguments[2]; if (!el) return; }
                el.focus(); el.click();
                el.value = '';
            """, _idx, None if _idx is not None else _find_field_el(driver, field))
            _human_type_text(driver, value)
            time.sleep(0.5)
            driver.execute_script("""
                var refs = window.__easy_apply_field_els;
                var el = arguments[0] != null && refs ? refs[arguments[0]] : null;
                if (!el) { el = arguments[1]; if (!el) return; }
                el.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true}));
                el.dispatchEvent(new KeyboardEvent('keyup', {key:'Enter', bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
            """, _idx, None if _idx is not None else _find_field_el(driver, field))
        elif ftype == "select":
            driver.execute_script("""
                var refs = window.__easy_apply_field_els;
                var el = arguments[0] != null && refs ? refs[arguments[0]] : null;
                if (!el) { el = arguments[2]; if (!el) return; }
                var val = arguments[1];
                for (var i = 0; i < el.options.length; i++) {
                    if (el.options[i].value === val || el.options[i].text.indexOf(val) !== -1) {
                        el.selectedIndex = i;
                        break;
                    }
                }
                el.dispatchEvent(new Event('change', {bubbles:true}));
            """, _idx, value, None if _idx is not None else _find_field_el(driver, field))
        elif ftype == "checkbox":
            driver.execute_script("""
                var refs = window.__easy_apply_field_els;
                var el = refs ? refs[arguments[0]] : null;
                if (!el) { el = arguments[1]; if (!el) return; }
                var checked = typeof arguments[2] === 'string' && ['true','yes','1','check','checked'].indexOf(arguments[2].toLowerCase()) !== -1;
                if (el.checked !== checked) el.click();
            """, _idx, _find_field_el(driver, field) if _idx is None else None, value)
        elif ftype == "radio":
            driver.execute_script("""
                var opts = arguments[0];
                var val = arguments[1].toLowerCase();
                for (var i = 0; i < opts.length; i++) {
                    if (opts[i].value.toLowerCase() === val || (opts[i].text || '').toLowerCase().indexOf(val) !== -1) {
                        opts[i].click(); break;
                    }
                }
            """, field.get("options", []), value)
        elif ftype == "upload" and value:
            el = _find_field_el(driver, field)
            if el:
                el.send_keys(value)
    except Exception:
        pass


def _find_field_el(driver, field: dict):
    """Find a field element by ref or selector."""
    try:
        eid = field.get("id", "")
        if eid:
            return driver.find_element(By.ID, eid)
        label = field.get("label", "")
        ftype = field.get("type", "")
        placeholder = field.get("placeholder", "")
        if placeholder:
            sel = f"input[placeholder='{placeholder.replace(chr(39), chr(92)+chr(39))}'], textarea[placeholder='{placeholder.replace(chr(39), chr(92)+chr(39))}']"
            return driver.find_element(By.CSS_SELECTOR, sel)
        if label:
            sel = f'input[aria-label="{label}"], textarea[aria-label="{label}"], select[aria-label="{label}"], [role="combobox"][aria-label="{label}"]'
            try:
                return driver.find_element(By.CSS_SELECTOR, sel)
            except Exception:
                pass
            try:
                return driver.find_element(By.XPATH, f"//label[contains(text(),'{label}')]/following::input[1]")
            except Exception:
                pass
    except Exception:
        pass
    return None


def _build_field_prompt(fields: list[dict], profile_dict: dict | None) -> str:
    """Build a concise prompt for LLM to fill unknown text fields."""
    parts = ["Fill each field with the best value from the candidate profile below."]
    if profile_dict:
        parts.append(f"Candidate profile: {json.dumps(profile_dict)}")
    parts.append("Fields to fill:")
    for f in fields:
        label = f.get("label", "") or f.get("placeholder", "") or f.get("type", "field")
        req = " (required)" if f.get("required") else ""
        parts.append(f'  {f["ref"]}: "{label}"{req}')
    parts.append("Output one value per line:")
    for f in fields:
        parts.append(f'  {f["ref"]}: <value>')
    return "\n".join(parts)


def _parse_field_values(answer: str) -> dict:
    """Parse LLM response like 'e3: "John"' into {ref: value}."""
    result = {}
    for line in answer.split("\n"):
        line = line.strip()
        m = re.match(r"(e\d+)\s*[:=]\s*\"(.*)\"", line)
        if m:
            result[m.group(1)] = m.group(2)
            continue
        m = re.match(r"(e\d+)\s*[:=]\s*(.*)", line)
        if m and m.group(2).strip():
            result[m.group(1)] = m.group(2).strip()
    return result


def _click_modal_primary(driver) -> bool:
    """Click the primary action button in the modal (Next/Review/Submit/Done).

    Uses shadow-piercing deepQueryAll (with slot handling + Array.from)
    to find buttons inside shadow roots (LinkedIn artdeco-* components).
    Uses the SAME comprehensive selectors as easy_apply_detect_modal.
    NEVER falls back to full-document scan — that would click unrelated page buttons.

    The button text priority is: submit > review > continue > next > done.
    "save" is NOT included to avoid matching LinkedIn's page-level "Save" button.
    """
    try:
        result = driver.execute_script(r"""
            function deepText(root) {
                if (!root || root.nodeType === 3) return root ? root.textContent : '';
                var t = '';
                if (root.shadowRoot) t += deepText(root.shadowRoot);
                for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                return t;
            }
            function deepQueryAll(root, sel) {
                var r = [];
                try { r = r.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                if (root.shadowRoot) {
                    r = r.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                    for (var i = 0; i < root.shadowRoot.children.length; i++)
                        r = r.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                }
                for (var i = 0; i < root.children.length; i++)
                    r = r.concat(deepQueryAll(root.children[i], sel));
                if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                    var assigned = root.assignedElements();
                    for (var a = 0; a < assigned.length; a++)
                        r = r.concat(deepQueryAll(assigned[a], sel));
                }
                return r;
            }
            // Match same selectors as easy_apply_detect_modal
            var modalSels = [
                'div.jobs-easy-apply-modal',
                'div.jobs-easy-apply-content',
                '[data-test-modal]',
                '[aria-label="Easy Apply"]',
                'div.artdeco-modal[role="dialog"]',
                'artdeco-modal[role="dialog"]',
                '[role="dialog"]',
            ];
            var modal = null;
            for (var si = 0; si < modalSels.length; si++) {
                var candidates = document.querySelectorAll(modalSels[si]);
                for (var cj = 0; cj < candidates.length; cj++) {
                    var cs = window.getComputedStyle(candidates[cj]);
                    if (cs.display !== 'none' && cs.visibility !== 'hidden') {
                        modal = candidates[cj];
                        break;
                    }
                }
                if (modal) break;
            }
            if (!modal) return JSON.stringify({ok:false, msg:'no modal found'});
            // Find buttons ONLY within the modal (never search document.documentElement)
            var btns = deepQueryAll(modal, 'button:not([disabled]), [role="button"]:not([disabled])');
            // Priority order: submit > review > continue > next > done
            var primaryTexts = ['submit application', 'submit', 'review your application', 'review', 'continue to next step', 'next', 'done'];
            var skipTexts = ['back', 'dismiss', 'close', 'discard', 'save'];
            var best = null;
            for (var i = 0; i < btns.length; i++) {
                var b = btns[i];
                if (b.disabled) continue;
                var cs = window.getComputedStyle(b);
                if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                if (parseFloat(cs.opacity) < 0.1) continue;
                var aria = (b.getAttribute('aria-label') || '').toLowerCase().trim();
                var txt = deepText(b).toLowerCase().trim();
                var key = aria || txt;
                if (!key) continue;
                if (skipTexts.some(function(s) { return key.indexOf(s) !== -1; })) continue;
                var isPrimary = primaryTexts.some(function(p) { return key.indexOf(p) !== -1; });
                if (isPrimary && (!best || primaryTexts.indexOf(key) < primaryTexts.indexOf(best.key))) {
                    best = { el: b, key: key };
                }
            }
            // Fallback: any visible non-skip button inside the modal
            if (!best) {
                for (var i = 0; i < btns.length; i++) {
                    var b = btns[i];
                    if (b.disabled) continue;
                    var cs = window.getComputedStyle(b);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    var aria2 = (b.getAttribute('aria-label') || '').toLowerCase().trim();
                    var txt2 = deepText(b).toLowerCase().trim();
                    var key2 = aria2 || txt2;
                    if (!key2) continue;
                    if (skipTexts.some(function(s) { return key2.indexOf(s) !== -1; })) continue;
                    best = { el: b, key: key2 };
                    break;
                }
            }
            if (!best) return JSON.stringify({ok:false, msg:'no primary btn in modal'});
            best.el.scrollIntoView({block:'center'});
            best.el.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
            return JSON.stringify({ok:true, btn:best.key});
        """)
        data = json.loads(result)
        if data.get("ok"):
            _human_delay(0.5, 1.0)
            return True
    except Exception:
        pass
    return False


def _get_modal_progress(driver) -> int | None:
    """Extract progress percentage from modal (e.g., '33%' from footer).

    Uses shadow-piercing deepText because the modal's header area
    (where progress text appears) is inside artdeco shadow DOM.
    """
    try:
        result = driver.execute_script(r"""
            var modal = document.querySelector('.jobs-easy-apply-modal, [role="dialog"][aria-modal="true"], .artdeco-modal');
            if (!modal) return null;
            function deepText(root) {
                if (!root || root.nodeType === 3) return root ? root.textContent : '';
                var t = '';
                if (root.shadowRoot) t += deepText(root.shadowRoot);
                for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                return t;
            }
            var txt = deepText(modal);
            var m = txt.match(/(\d{1,3})\s*%\s*(complete|done)?/i);
            if (m) return parseInt(m[1]);
            // Check progress bar
            var bar = modal.querySelector('progress, [role="progressbar"]');
            if (bar) {
                var val = parseFloat(bar.getAttribute('value'));
                var max = parseFloat(bar.getAttribute('max'));
                if (!isNaN(val) && !isNaN(max) && max > 0) return Math.round(val / max * 100);
            }
            return null;
        """)
        return result
    except Exception:
        return None


def _has_next_button(driver) -> bool:
    """Check if any next/submit button exists on the page."""
    try:
        return bool(driver.execute_script(r"""
            var btns = document.querySelectorAll('button, [role="button"]');
            var texts = ['next', 'continue', 'submit', 'review', 'save', 'done', 'apply'];
            for (var i = 0; i < btns.length; i++) {
                var b = btns[i];
                if (b.disabled) continue;
                var txt = (b.innerText || b.getAttribute('aria-label') || '').toLowerCase().trim();
                if (!txt) continue;
                if (texts.some(function(t) { return txt.indexOf(t) !== -1; })) return true;
            }
            return false;
        """))
    except Exception:
        return False


# ── External Apply Flow ────────────────────────────────────────────────────

def external_apply_flow(
    driver, profile_dict: dict | None, llm_ask: Callable,
    upload_paths: dict | None = None, log: Callable = print,
    max_turns: int = 40,
) -> str:
    """Agent-driven External Apply flow for any third-party ATS.

    Steps:
      1. Detect and click the Apply/External button on LinkedIn
      2. Wait for new tab/window (popup or redirect)
      3. Switch to ATS page context
      4. Try Google sign-in if available
      5. Run agent loop to fill and submit
      6. Handle email/SMS verification
      7. Detect confirmation

    Returns "done", "stuck", or "fail".
    """
    # ── Diagnostics accumulator ──
    _diag_fields_found = 0
    _diag_filled_auto = 0
    _diag_agent_turns = 0
    _diag_cta_found = True

    # ── Step 1: Click external apply button ──
    original_window = driver.current_window_handle
    btn_info = _click_external_apply_button(driver, log)
    if not btn_info:
        log("[ext] No external Apply button found — trying CTA detection")
        cta = detect_and_click_cta(driver, log)
        if not cta:
            _diag_cta_found = False
            _capture_diagnostics("external", "stuck", "no_cta_button",
                fail_detail="No external Apply or CTA button found on LinkedIn page",
                steps_taken=0)
            return "stuck"
        btn_info = cta

    # ── Step 2: Wait for new tab ──
    new_tab = _wait_for_new_tab(driver, original_window, timeout=8.0, log=log)
    if new_tab:
        driver.switch_to.window(new_tab)
        log(f"[ext] Switched to new tab: {driver.title[:60]}")
        wait_for_page_stable(driver, timeout=3.0)
    else:
        log("[ext] No new tab — page may have redirected in same window")

    # ── Step 3: Try Google sign-in if available ──
    _try_google_sign_in(driver, log)

    # ── Step 4: Wait for form ──
    wait_for_form(driver, timeout=5.0)

    # ── Step 5: Pre-fill known fields ──
    _prefill_from_profile(driver, profile_dict, log)

    # ── Step 6: Run agent loop on ATS page ──
    goal = _build_external_goal_prompt(profile_dict)
    uploads = dict(upload_paths or {})
    result = run_agent_loop(
        driver=driver,
        llm_ask=llm_ask,
        goal=goal,
        profile_facts=json.dumps(profile_dict) if profile_dict else "",
        upload_paths=uploads,
        max_turns=max_turns,
        log=log,
    )
    _diag_agent_turns = max_turns

    if result == "done":
        confirmed, reason = detect_application_done(driver)
        if confirmed:
            log(f"[ext] Confirmation detected: {reason}")
        _capture_diagnostics("external", "done", "agent_done",
            fail_detail=f"Agent loop completed (confirmed={confirmed})",
            fields_found=_diag_fields_found,
            fields_filled_auto=_diag_filled_auto,
            steps_taken=_diag_agent_turns)
        return "done"

    if result == "stuck":
        log("[ext] Agent stuck")
        _capture_diagnostics("external", "stuck", "agent_stuck",
            fail_detail="Agent loop reported stuck",
            fields_found=_diag_fields_found,
            fields_filled_auto=_diag_filled_auto,
            steps_taken=_diag_agent_turns)
        return "stuck"

    log("[ext] Agent failed")
    _capture_diagnostics("external", "fail", "agent_failed",
        fail_detail=f"Agent loop failed after {max_turns} turns",
        fields_found=_diag_fields_found,
        fields_filled_auto=_diag_filled_auto,
        steps_taken=_diag_agent_turns)
    return "fail"


def _click_external_apply_button(driver, log: Callable) -> str:
    """Find and click the external Apply button on LinkedIn."""
    try:
        result = driver.execute_script(r"""
            var sels = [
                'a[data-view-name="job-apply-button"]',
                'button[data-view-name="job-apply-button"]',
                '.jobs-apply-button button',
                'main a[href*="apply"]',
                '[aria-label*="Apply"]',
            ];
            for (var i = 0; i < sels.length; i++) {
                var els = document.querySelectorAll(sels[i]);
                for (var j = 0; j < els.length; j++) {
                    var el = els[j];
                    if (el.offsetParent === null) continue;
                    var cs = window.getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    var txt = (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase();
                    // Must be "Apply" but NOT "Easy Apply"
                    if (txt.indexOf('easy apply') !== -1) continue;
                    if (txt.indexOf('apply') === -1) continue;
                    el.scrollIntoView({block:'center'});
                    el.click();
                    return txt.substring(0, 60);
                }
            }
            return '';
        """)
        if result:
            log(f"[ext] Clicked external Apply: '{result[:40]}'")
            _human_delay(0.5, 1.0)
            return result
    except Exception:
        pass
    return ""


def _wait_for_new_tab(driver, original_window: str, timeout: float = 8.0, log: Callable = print):
    """Wait for a new tab/window to open."""
    end = time.time() + timeout
    while time.time() < end:
        windows = driver.window_handles
        for w in windows:
            if w != original_window:
                return w
        time.sleep(0.3)
    return None


def _try_google_sign_in(driver, log: Callable):
    """Look for Google sign-in buttons on the page and click if found."""
    try:
        result = driver.execute_script(r"""
            var sels = [
                'button:has([aria-label*="Google"])',
                '[aria-label*="Sign in with Google"]',
                '[aria-label*="Continue with Google"]',
                '[aria-label*="Google SSO"]',
                'button:has(img[alt*="Google"])',
                '[class*="google"] button',
                'button[class*="google"]',
                'a[href*="google"]',
            ];
            for (var i = 0; i < sels.length; i++) {
                var btns = document.querySelectorAll(sels[i]);
                for (var j = 0; j < btns.length; j++) {
                    var b = btns[j];
                    if (b.offsetParent === null) continue;
                    var cs = window.getComputedStyle(b);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    b.click();
                    return true;
                }
            }
            return false;
        """)
        if result:
            log("[ext] Clicked Google sign-in")
            _human_delay(1.0, 2.0)
    except Exception:
        pass


def _prefill_from_profile(driver, profile_dict: dict | None, log: Callable) -> int:
    """Pre-fill known form fields from profile_dict using AX + DOM scans."""
    if not profile_dict:
        return 0
    _, ref_map = scan_ax_tree(driver, include_offscreen=True)
    if not ref_map:
        _, ref_map = scan_dom(driver)
    if not ref_map:
        return 0
    TEXT_ROLES = {"textbox", "textarea", "combobox", "searchbox", "text input", "editabletext", "text"}
    filled = 0
    for ref in sorted(ref_map, key=lambda r: int(r[1:])):
        info = ref_map[ref]
        role = (info.get("role") or "").lower()
        name = (info.get("name") or "").lower()
        if role not in TEXT_ROLES:
            continue
        val = _resolve_label(name, profile_dict)
        if val:
            el = resolve_ref(driver, ref, ref_map)
            if el is not None:
                try:
                    el.clear()
                    el.send_keys(val)
                    filled += 1
                except Exception:
                    pass
    if filled:
        log(f"[ext] Pre-filled {filled} fields from profile")
    return filled


def _build_external_goal_prompt(profile_dict: dict | None) -> str:
    """Build the goal prompt for external apply agent loop."""
    profile_json = json.dumps(profile_dict) if profile_dict else "(not provided)"
    return f"""You are on an external job application page. Fill every form field using the candidate profile below.

Candidate profile: {profile_json}

Output one action per line, multiple actions per turn:
  TYPE [e1] "value"
  CLICK [e2]
  SELECT [e3] "option"

To enter text the bot pastes the value first, then types it, then falls back to
keyboard keys — always prefer TYPE to enter any text.

Rules:
1. Output MULTIPLE actions per turn (fill ALL visible fields before clicking Next).
2. Fill required fields first. Use SCROLL down to see more fields.
3. After typing into combobox/dropdown, click the matching option that appears.
4. If offered Google sign-in, choose it. If offered email OR SMS verification, choose EMAIL.
5. Upload resume when you see file/upload fields.
6. When ALL fields filled and no Next/Submit, reply DONE. On CAPTCHA/login wall, reply STUCK.
7. Never click navigation links (Home, About, Privacy, etc.).
"""


# ── CTA Detection (existing, preserved) ────────────────────────────────────

def detect_and_click_cta(driver, log: Callable = print) -> str:
    """Multi-strategy pre-form CTA detection.

    Tries (in order):
      0. Skip if form already present (light or shadow DOM)
      1. Text-based JS query (existing, works for most CTAs)
      2. AX-tree scan for buttons with 'apply'/'submit'/'start' in name
      3. Broad direct-DOM scan for any visible button with apply-related text
      4. scan_text nuclear option — any visible clickable element with apply text

    Returns the clicked button text or ''.
    """
    # Skip all CTA detection if form fields already visible
    if has_real_form(driver):
        log("[cta] Form fields already present — skipping CTA detection")
        return ""

    # Skip all CTA detection if Easy Apply modal is already open
    try:
        _modal = easy_apply_detect_modal(driver)
        if _modal is not None:
            log("[cta] Easy Apply modal already open — skipping CTA detection")
            return ""
    except Exception:
        pass

    # Strategy 1: Text-based JS query
    result = _cta_text_based(driver)
    if result:
        return result

    # Strategy 2: AX-tree scan for apply-related buttons
    result = _cta_ax_based(driver, log)
    if result:
        return result

    # Strategy 3: Broad DOM scan — any visible clickable with apply-like text
    result = _cta_broad_dom_scan(driver)
    if result:
        return result

    # Strategy 4: scan_text nuclear — any visible clickable with apply text
    result = _cta_text_nuclear(driver)
    if result:
        return result

    return ""


def _cta_text_nuclear(driver) -> str:
    """Nuclear option: scan ALL visible elements for apply-like text, click via CDP."""
    try:
        return driver.execute_script(r"""
            var phrases = ["apply", "submit", "register", "sign up", "start", "begin", "continue", "interested"];
            var all = document.querySelectorAll('*');
            for (var i = 0; i < all.length; i++) {
                var el = all[i];
                if (el.offsetParent === null) continue;
                var r = el.getBoundingClientRect();
                if (r.width < 20 || r.height < 15) continue;
                if (r.top > window.innerHeight * 3) continue;
                var s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden') continue;
                if (parseFloat(s.opacity) < 0.1) continue;
                var txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase();
                if (!txt || txt.length > 120) continue;
                for (var j = 0; j < phrases.length; j++) {
                    if (txt.indexOf(phrases[j]) !== -1) {
                        try { el.scrollIntoView({block:'center'}); } catch(e) {}
                        try { el.click(); } catch(e) {
                            el.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
                        }
                        return txt.substring(0, 80);
                    }
                }
            }
            return "";
        """) or ""
    except Exception:
        return ""


def _cta_text_based(driver) -> str:
    """Original text-based CTA detection (phrases + CSS selectors)."""
    try:
        return driver.execute_script(r"""
            var phrases = [
                "apply for this job", "apply for this position", "apply for this role",
                "apply to this job", "apply for job", "apply for position",
                "start your application", "start application", "begin application",
                "begin", "get started", "continue to application", "continue application",
                "proceed to application", "i'm interested", "i am interested",
                "apply now", "apply online", "apply", "submit application",
                "apply for this internship", "apply for internship",
            ];
            var nodes = document.querySelectorAll(
                "button, a[role='button'], a[href*='apply'], a[href*='application'], "
                + "input[type='submit'], input[type='button'], div[role='button'], "
                + "span[role='button'], [class*='apply'], [class*='btn-'], "
                + "[id*='apply'], [data-apply]"
            );
            function isVisibleCTA(el) {
                if (!el || el.disabled) return false;
                if (el.offsetParent === null) return false;
                var r = el.getBoundingClientRect();
                if (r.width < 30 || r.height < 18) return false;
                if (r.width * r.height > 200000) return false;
                if (r.top > window.innerHeight * 3) return false;
                var s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden') return false;
                if (parseFloat(s.opacity) < 0.1) return false;
                if (el.closest('footer, nav, [role="navigation"]')) return false;
                return true;
            }
            for (var pass = 0; pass < 2; pass++) {
                for (var j = 0; j < phrases.length; j++) {
                    var p = phrases[j];
                    for (var i = 0; i < nodes.length; i++) {
                        var el = nodes[i];
                        if (!isVisibleCTA(el)) continue;
                        var txt = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase();
                        if (!txt || txt.length > 60) continue;
                        var hit = (pass === 0) ? (txt === p) : (txt.indexOf(p) !== -1);
                        if (hit) {
                            try { el.scrollIntoView({block:'center'}); } catch(e) {}
                            try { el.click(); } catch(e) { el.dispatchEvent(new MouseEvent('click', {bubbles:true})); }
                            return txt.substring(0, 60);
                        }
                    }
                }
            }
            return "";
        """) or ""
    except Exception:
        return ""


def _cta_ax_based(driver) -> str:
    """Find apply buttons via AX tree — catches elements text-based selectors miss."""
    try:
        ax_text, ref_map = scan_ax_tree(driver, include_offscreen=False)
        if not ref_map:
            return ""
        for ref in sorted(ref_map, key=lambda r: int(r[1:])):
            info = ref_map[ref]
            role = (info.get("role") or "").lower()
            name = (info.get("name") or "").lower()
            if role not in ("button", "link", "menuitem"):
                continue
            # Check if name looks like an apply CTA
            apply_keywords = ("apply", "submit", "start", "begin", "continue", "interested", "register", "sign up")
            if any(kw in name for kw in apply_keywords):
                el = resolve_ref(driver, ref, ref_map)
                if el is not None:
                    try:
                        el.scroll_into_view() if hasattr(el, 'scroll_into_view') else None
                        el.click()
                        return f"[ax] {name}"
                    except Exception:
                        try:
                            driver.execute_script("arguments[0].click();", el)
                            return f"[ax] {name}"
                        except Exception:
                            continue
        return ""
    except Exception:
        return ""


def _cta_broad_dom_scan(driver) -> str:
    """Broad DOM scan: any visible clickable element with apply-like text or class."""
    try:
        return driver.execute_script(r"""
            var phrases = ["apply", "submit", "register", "sign up", "start", "begin", "continue"];
            var all = document.querySelectorAll(
                'button, a, input[type="submit"], input[type="button"], '
                + '[role="button"], [class*="btn"], [class*="button"], '
                + '[class*="cta"], [class*="apply"]'
            );
            for (var i = 0; i < all.length; i++) {
                var el = all[i];
                if (el.disabled) continue;
                if (el.offsetParent === null) continue;
                var r = el.getBoundingClientRect();
                if (r.width < 30 || r.height < 18) continue;
                if (r.top > window.innerHeight * 3) continue;
                var s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden') continue;
                if (parseFloat(s.opacity) < 0.1) continue;
                var txt = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase();
                for (var j = 0; j < phrases.length; j++) {
                    if (txt.indexOf(phrases[j]) !== -1) {
                        try { el.scrollIntoView({block:'center'}); } catch(e) {}
                        try { el.click(); } catch(e) { el.dispatchEvent(new MouseEvent('click', {bubbles:true})); }
                        return txt.substring(0, 60);
                    }
                }
            }
            return "";
        """) or ""
    except Exception:
        return ""


def wait_for_form(driver, timeout: float = 5.0) -> bool:
    """Wait until the page has 2+ visible form fields or timeout.

    Returns True if form appeared within timeout.
    """
    end = time.time() + timeout
    while time.time() < end:
        if has_real_form(driver):
            return True
        time.sleep(0.3)
    return False


def has_real_form(driver) -> bool:
    """Check if the page has 2+ visible form fields.

    Uses shadow-piercing deepQueryAll + getComputedStyle (not offsetParent)
    to handle shadow DOM + position:fixed elements (modals/overlays).
    """
    try:
        return bool(driver.execute_script("""
            function isVisible(el) {
                if (!el) return false;
                var cs = window.getComputedStyle(el);
                return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0;
            }
            function deepQueryAll(root, sel) {
                var r = [];
                try { r = r.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                if (root.shadowRoot) {
                    r = r.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                    for (var i = 0; i < root.shadowRoot.children.length; i++)
                        r = r.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                }
                for (var i = 0; i < root.children.length; i++)
                    r = r.concat(deepQueryAll(root.children[i], sel));
                if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                    var assigned = root.assignedElements();
                    for (var a = 0; a < assigned.length; a++)
                        r = r.concat(deepQueryAll(assigned[a], sel));
                }
                return r;
            }
            var inputs = deepQueryAll(document, 'input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=checkbox]):not([type=radio]), textarea, select');
            var count = 0;
            for (var i = 0; i < inputs.length; i++) {
                if (isVisible(inputs[i])) {
                    count++;
                    if (count >= 2) return true;
                }
            }
            return false;
        """))
    except Exception:
        return False


def detect_application_done(driver) -> tuple[bool, str]:
    """Check if the page looks like a done/confirmation page.

    Returns (is_done, reason).
    """
    try:
        return bool(driver.execute_script("""
            var txt = document.body.innerText.toLowerCase();
            var doneSignals = [
                'application submitted', 'thank you for applying',
                'your application has been', 'we received your application',
                'application received', 'successfully submitted',
                'application complete', 'you have applied',
                'we have received', 'thank you for your interest',
            ];
            for (var i = 0; i < doneSignals.length; i++) {
                if (txt.indexOf(doneSignals[i]) !== -1) return true;
            }
            // URL signals
            var url = window.location.href.toLowerCase();
            if (url.indexOf('confirmation') !== -1) return true;
            if (url.indexOf('apply-success') !== -1) return true;
            if (url.indexOf('application-submit') !== -1) return true;
            return false;
        """)), "confirmation_page"
    except Exception:
        return False, ""


# ── Night Mode Helpers ──────────────────────────────────────────────────────

def wait_for_page_stable(driver, timeout: float = 2.0, poll: float = 0.1):
    """Wait for page readyState === 'complete' and DOM stable."""
    end = time.time() + timeout
    last_html = ""
    stable_polls = 0
    while time.time() < end:
        try:
            ready = driver.execute_script("return document.readyState;") or ""
            if ready != "complete":
                time.sleep(poll)
                continue
            cur = driver.execute_script("return document.body ? document.body.innerHTML.length : 0;") or 0
            if cur == last_html:
                stable_polls += 1
                if stable_polls >= 2:
                    return
            else:
                stable_polls = 0
            last_html = cur
        except Exception:
            pass
        time.sleep(poll)


# ── PDF Text Extraction ──────────────────────────────────────────────────────

def read_pdf_text(pdf_path: str, max_chars: int = 5000) -> str:
    """Extract text from a PDF file using PyPDF2.

    Returns up to max_chars characters (first pages = resume content)."""
    if not pdf_path or not os.path.isfile(pdf_path):
        return ""
    if not _HAS_PYPDF2:
        return f"[PDF: {os.path.basename(pdf_path)} — PyPDF2 not installed, cannot extract text]"
    try:
        text_parts = []
        with open(pdf_path, "rb") as fh:
            reader = PyPDF2.PdfReader(fh)
            for page in reader.pages:
                if sum(len(p) for p in text_parts) >= max_chars:
                    break
                t = (page.extract_text() or "").strip()
                if t:
                    text_parts.append(t)
        result = "\n".join(text_parts)
        if len(result) > max_chars:
            result = result[:max_chars] + "\n[... truncated]"
        return result
    except Exception as e:
        return f"[PDF error reading {os.path.basename(pdf_path)}: {e}]"


# ══════════════════════════════════════════════════════════════════════════
# Diagnostic System — structured failure capture for both apply flows
# ══════════════════════════════════════════════════════════════════════════

@dataclass
class ApplyDiagnostics:
    """Structured diagnostic data captured at every flow exit point.

    Store in _last_diagnostics dict; retrieve via get_last_diagnostics().
    The caller (general_auto_apply) can read this after each job to adapt.
    """
    flow: str                # "easy" or "external"
    result: str              # "done", "stuck", "fail"
    fail_step: str           # machine-readable stage that failed
    fail_detail: str         # human-readable explanation
    fields_found: int        # total fields across all steps
    fields_filled_auto: int  # fields filled from profile
    fields_filled_llm: int   # fields filled via LLM
    llm_called: bool         # whether LLM was invoked
    progress_pct: int | None = None   # last known progress
    steps_taken: int = 0     # loop iterations used
    primary_btn_found: bool = False   # whether primary button was detected
    modal_closed: bool = False        # whether modal closed unexpectedly
    screenshot_b64: str | None = None
    timestamp: float = 0.0

    @property
    def success(self) -> bool:
        return self.result == "done"

    @property
    def summary(self) -> str:
        btn = "+btn" if self.primary_btn_found else "-btn"
        return (f"[diag:{self.flow}] result={self.result} step={self.fail_step} "
                f"fields={self.fields_found}/{self.fields_filled_auto}+{self.fields_filled_llm} "
                f"steps={self.steps_taken} {btn} progress={self.progress_pct}% "
                f"close={self.modal_closed} llm={self.llm_called} detail={self.fail_detail}")


# Module-level storage — last diagnostic for each flow type
_last_diagnostics: dict[str, ApplyDiagnostics] = {}


def get_last_diagnostics(flow: str = "") -> ApplyDiagnostics | None:
    """Retrieve the last captured diagnostics for a flow type.

    Args:
        flow: "easy", "external", or "" for best-available.
    """
    if flow:
        return _last_diagnostics.get(flow)
    return _last_diagnostics.get("easy") or _last_diagnostics.get("external")


def _save_diagnostics(diag: ApplyDiagnostics):
    """Store diagnostics globally for later retrieval by caller."""
    _last_diagnostics[diag.flow] = diag


def _capture_diagnostics(
    flow: str,
    result: str,
    fail_step: str,
    fail_detail: str = "",
    fields_found: int = 0,
    fields_filled_auto: int = 0,
    fields_filled_llm: int = 0,
    llm_called: bool = False,
    progress_pct: int | None = None,
    steps_taken: int = 0,
    primary_btn_found: bool = False,
    modal_closed: bool = False,
    screenshot_b64: str | None = None,
) -> ApplyDiagnostics:
    """Create diagnostic record, store globally, and return it."""
    diag = ApplyDiagnostics(
        flow=flow,
        result=result,
        fail_step=fail_step,
        fail_detail=fail_detail,
        fields_found=fields_found,
        fields_filled_auto=fields_filled_auto,
        fields_filled_llm=fields_filled_llm,
        llm_called=llm_called,
        progress_pct=progress_pct,
        steps_taken=steps_taken,
        primary_btn_found=primary_btn_found,
        modal_closed=modal_closed,
        screenshot_b64=screenshot_b64,
        timestamp=time.time(),
    )
    _save_diagnostics(diag)
    return diag


def act_on_diagnostics(diag: ApplyDiagnostics) -> dict:
    """Analyze diagnostic data and return improvement recommendations.

    Returns a dict with keys:
      - action: suggestion type ("retry", "fallback", "adjust", "skip", "none")
      - reason: human-readable explanation of the analysis
      - adjustments: dict of parameter overrides for next attempt
    """
    rec: dict = {"action": "none", "reason": "", "adjustments": {}}

    if diag.success:
        return rec

    # ── Easy Apply ──
    if diag.fail_step == "no_easy_apply_button":
        rec["action"] = "fallback"
        rec["reason"] = "Easy Apply button not found — job may be external-apply only"
        rec["adjustments"] = {"force_external_apply": True, "skip_job": False}

    elif diag.fail_step == "modal_not_open":
        rec["action"] = "retry"
        rec["reason"] = "Easy Apply clicked but modal didn't open — non-standard button or slow page"
        rec["adjustments"] = {"modal_wait_timeout": 10, "click_method": "js_dispatch"}

    elif diag.fail_step == "modal_closed":
        rec["action"] = "fallback"
        rec["reason"] = "Modal closed unexpectedly — job may have been removed or redirected"
        rec["adjustments"] = {"skip_job": True}

    elif diag.fail_step == "fields_not_found":
        rec["action"] = "fallback"
        rec["reason"] = f"No form fields after {diag.steps_taken} scans — non-standard modal rendering"
        rec["adjustments"] = {"use_agent_loop": True}

    elif diag.fail_step == "progress_stuck":
        rec["action"] = "adjust"
        rec["reason"] = f"Progress stuck at {diag.progress_pct}% — primary button click failed or fields invalid"
        rec["adjustments"] = {"primary_btn_fallback": "ax_tree", "skip_job": True}

    elif diag.fail_step == "max_steps":
        rec["action"] = "adjust"
        rec["reason"] = (f"Max steps reached: {diag.fields_found} fields exist, "
                         f"{diag.fields_filled_auto + diag.fields_filled_llm} filled, "
                         f"button found={diag.primary_btn_found}")
        rec["adjustments"] = {"use_agent_loop": True, "skip_job": True}

    # ── External Apply ──
    elif diag.fail_step == "no_cta_button":
        rec["action"] = "skip"
        rec["reason"] = "No CTA/Apply button found on external ATS page"
        rec["adjustments"] = {"skip_job": True}

    elif diag.fail_step == "agent_stuck":
        rec["action"] = "retry"
        rec["reason"] = f"Agent loop stuck after {diag.steps_taken} turns"
        rec["adjustments"] = {"max_turns": max(diag.steps_taken * 2, 40), "retry_count": 1}

    elif diag.fail_step == "agent_failed":
        rec["action"] = "skip"
        rec["reason"] = f"Agent loop failed after max turns"
        rec["adjustments"] = {"skip_job": True}

    return rec


def _click_page_primary(driver) -> bool:
    """Find and click the primary action button on an external ATS page.

    Searches the full document for buttons/links with submit/apply/next/continue keywords
    using shadow-piercing deepQueryAll. Returns True if clicked.
    """
    try:
        result = driver.execute_script(r"""
            function deepText(root) {
                if (!root || root.nodeType === 3) return root ? root.textContent : '';
                var t = '';
                if (root.shadowRoot) t += deepText(root.shadowRoot);
                for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                return t;
            }
            function deepQueryAll(root, sel) {
                var r = [];
                try { r = r.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                if (root.shadowRoot) {
                    r = r.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                    for (var i = 0; i < root.shadowRoot.children.length; i++)
                        r = r.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                }
                for (var i = 0; i < root.children.length; i++)
                    r = r.concat(deepQueryAll(root.children[i], sel));
                if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                    var assigned = root.assignedElements();
                    for (var a = 0; a < assigned.length; a++)
                        r = r.concat(deepQueryAll(assigned[a], sel));
                }
                return r;
            }
            var candidates = deepQueryAll(document, 'button, a, input[type="submit"], input[type="button"], [role="button"]');
            var priority = ['submit', 'apply', 'next', 'continue', 'review', 'done', 'send', 'save', 'register', 'sign up', 'create account'];
            var best = null, bestScore = -1;
            for (var i = 0; i < candidates.length; i++) {
                var el = candidates[i];
                var cs = window.getComputedStyle(el);
                if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) <= 0) continue;
                var txt = deepText(el).trim().toLowerCase();
                if (!txt) txt = (el.getAttribute('value') || '').trim().toLowerCase();
                if (!txt) txt = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                if (!txt) continue;
                for (var p = 0; p < priority.length; p++) {
                    if (txt.indexOf(priority[p]) !== -1) {
                        var score = priority.length - p;
                        if (score > bestScore) { bestScore = score; best = el; }
                        break;
                    }
                }
            }
            if (best) {
                best.click();
                return true;
            }
            return false;
        """)
        return bool(result)
    except Exception:
        return False

def _capture_som_screenshot(driver, fields: list[dict]) -> str:
    """Draw visual anchor labels [e1],[e2],... on fields -> screenshot -> remove labels.

    Uses window.__easy_apply_field_els (populated by _scan_modal_fields).
    Each field dict must have a '_idx' key matching the storage index.
    Returns base64-encoded PNG of the labeled page.
    """
    import base64, tempfile
    from pathlib import Path
    try:
        driver.execute_script("""
            var fields = arguments[0];
            var oldOv = document.getElementById('__som_label_overlay');
            if (oldOv) oldOv.remove();
            var oldOutlines = document.querySelectorAll('[data-som-outline]');
            for (var i = 0; i < oldOutlines.length; i++) {
                oldOutlines[i].style.outline = oldOutlines[i].getAttribute('data-som-outline') || '';
                oldOutlines[i].removeAttribute('data-som-outline');
            }
            var ov = document.createElement('div');
            ov.id = '__som_label_overlay';
            ov.style.cssText = 'position:fixed;top:0;left:0;width:100%;height:100%;pointer-events:none;z-index:999999;';
            document.body.appendChild(ov);
            var stored = window.__easy_apply_field_els || [];
            for (var i = 0; i < fields.length; i++) {
                var f = fields[i];
                var el = stored[f._idx];
                if (!el) continue;
                var r = el.getBoundingClientRect();
                if (r.width < 5 || r.height < 5) continue;
                var origOutline = el.style.outline || '';
                el.setAttribute('data-som-outline', origOutline);
                el.style.outline = '2px solid #FF4500';
                el.style.outlineOffset = '1px';
                var badge = document.createElement('div');
                var labelColor = f.required ? '#FF4500' : '#2196F3';
                badge.style.cssText = 'position:fixed;top:' + Math.max(0, r.top - 22) + 'px;left:' + r.left + 'px;'
                    + 'background:' + labelColor + ';color:white;font:bold 13px/18px monospace;'
                    + 'padding:1px 5px;border-radius:4px;z-index:999999;'
                    + 'pointer-events:none;white-space:nowrap;box-shadow:0 1px 3px rgba(0,0,0,0.3);';
                badge.textContent = f.ref || ('e' + (i + 1));
                ov.appendChild(badge);
            }
        """, fields)
    except Exception:
        pass

    ss_b64 = ""
    try:
        _tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        driver.save_screenshot(_tmp.name)
        _tmp.close()
        ss_b64 = base64.b64encode(Path(_tmp.name).read_bytes()).decode("utf-8")
        try: os.unlink(_tmp.name)
        except Exception: pass
    except Exception:
        pass

    try:
        driver.execute_script("""
            var ov = document.getElementById('__som_label_overlay');
            if (ov) ov.remove();
            var els = document.querySelectorAll('[data-som-outline]');
            for (var i = 0; i < els.length; i++) {
                els[i].style.outline = els[i].getAttribute('data-som-outline') || '';
                els[i].removeAttribute('data-som-outline');
            }
        """)
    except Exception:
        pass

    return ss_b64


def scan_all_interactive(driver) -> tuple[str, list[dict]]:
    """Comprehensive whole-page scan for ALL interactive elements.

    Uses JS DOM traversal + CDP AX tree fallback to find every interactive
    element regardless of tag:
      - Standard form controls (input, textarea, select)
      - ARIA interactive roles (combobox, textbox, listbox, checkbox, radio, button, link, ...)
      - contenteditable elements
      - Links, buttons
      - Elements with cursor:pointer and click handlers (custom dropdowns, Lever-style)
      - Elements inside shadow roots

    Stores elements in window.__easy_apply_field_els for SOM overlay drawing.
    Returns (summary_text, fields_list) where fields_list has:
      {ref, label, type, required, placeholder, value, id, tag, _idx}
    """
    import json
    fields: list[dict] = []
    try:
        raw = driver.execute_script(r"""
            var results = [];
            var seen = new Set();

            function isVisible(el) {
                try {
                    var cs = window.getComputedStyle(el);
                    return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0;
                } catch(e) { return false; }
            }

            function getLabel(el) {
                var al = el.getAttribute('aria-label');
                if (al && al.trim()) return al.trim();
                var alb = el.getAttribute('aria-labelledby');
                if (alb) {
                    var ref = document.getElementById(alb);
                    if (ref) return (ref.textContent || '').trim().substring(0, 100);
                }
                var id = el.id;
                if (id) {
                    try {
                        var lbl = document.querySelector('label[for="' + CSS.escape(id) + '"]');
                        if (lbl) return (lbl.textContent || '').trim().substring(0, 100);
                    } catch(e) {}
                }
                var p = el.closest('label');
                if (p) return (p.textContent || '').trim().substring(0, 100);
                var ph = el.getAttribute('placeholder');
                if (ph) return ph.trim();
                var prev = el.previousElementSibling;
                if (prev) {
                    var pt = (prev.textContent || '').trim();
                    if (pt && pt.length < 120) return pt;
                }
                var name = el.getAttribute('name');
                if (name) return name;
                return '';
            }

            function getFtype(el) {
                var tag = (el.tagName || '').toLowerCase();
                var type = (el.getAttribute('type') || tag).toLowerCase();
                var role = (el.getAttribute('role') || '').toLowerCase();
                if (['combobox','listbox'].includes(role)) return 'combobox';
                if (role === 'textbox') return 'text';
                if (['checkbox','switch'].includes(role)) return 'checkbox';
                if (role === 'radio') return 'radio';
                if (['button','menuitem','tab'].includes(role)) return 'button';
                if (role === 'link') return 'link';
                if (role === 'searchbox') return 'text';
                if (role === 'slider') return 'range';
                if (role === 'spinbutton') return 'number';
                if (tag === 'textarea') return 'textarea';
                if (tag === 'select') return 'select';
                if (type === 'file') return 'upload';
                if (['checkbox','radio'].includes(type)) return type;
                if (['submit','button','reset'].includes(type)) return 'button';
                if (tag === 'a') return 'link';
                if (tag === 'button') return 'button';
                if (el.getAttribute('contenteditable') === 'true') return 'text';
                if (tag === 'input') return 'text';
                return 'unknown';
            }

            function isInteractive(el) {
                if (!el || el.nodeType !== 1) return false;
                var tag = (el.tagName || '').toLowerCase();
                var role = (el.getAttribute('role') || '').toLowerCase();
                var type = (el.getAttribute('type') || '').toLowerCase();
                if (['input','textarea','select','button','a'].includes(tag)) return true;
                var iRoles = ['combobox','textbox','listbox','checkbox','radio','button','link',
                    'slider','switch','tab','menuitem','option','searchbox','spinbutton'];
                if (iRoles.includes(role)) return true;
                if (el.getAttribute('contenteditable') === 'true') return true;
                if (el.onclick || el.getAttribute('ng-click') || el.getAttribute('@click')) return true;
                if (el.getAttribute('tabindex') !== null && el.getAttribute('tabindex') !== '-1') return true;
                try {
                    var cs = window.getComputedStyle(el);
                    if (cs.cursor === 'pointer' && ['div','span','li','td'].includes(tag)) return true;
                } catch(e) {}
                return false;
            }

            function walkTree(root) {
                if (!root) return;
                var items = [];
                try { items = Array.from(root.querySelectorAll('*')); } catch(e) {}
                for (var i = 0; i < items.length; i++) {
                    var el = items[i];
                    if (!isInteractive(el)) continue;
                    if (!isVisible(el)) continue;
                    if (seen.has(el)) continue;
                    seen.add(el);
                    var r = el.getBoundingClientRect();
                    if (r.width < 3 || r.height < 3) continue;
                    var label = getLabel(el);
                    var ftype = getFtype(el);
                    results.push({
                        label: label,
                        type: ftype,
                        required: el.hasAttribute('required') || el.getAttribute('aria-required') === 'true',
                        placeholder: el.getAttribute('placeholder') || '',
                        value: (el.value || el.textContent || '').substring(0, 200),
                        id: el.id || '',
                        tag: el.tagName.toLowerCase(),
                    });
                    window.__easy_apply_field_els.push(el);
                }
                for (var i = 0; i < items.length; i++) {
                    if (items[i].shadowRoot) walkTree(items[i].shadowRoot);
                }
            }

            window.__easy_apply_field_els = [];
            walkTree(document);

            for (var i = 0; i < results.length; i++) {
                results[i].ref = 'e' + (i + 1);
            }
            return JSON.stringify(results);
        """)
        if raw:
            fields = json.loads(raw)
            idx = 0
            for f in fields:
                f['_idx'] = idx
                idx += 1
    except Exception:
        fields = []

    # AX tree fallback
    if not fields:
        try:
            ax_tree = driver.execute_cdp_cmd("Accessibility.getFullAXTree", {"fetchRelatives": True})
            idx = 0
            AX_INTERACTIVE = {"textbox","combobox","listbox","checkbox","radio","button",
                              "link","searchbox","slider","switch","tab","menuitem",
                              "spinbutton","treeitem","menuitemcheckbox","menuitemradio"}
            for node in ax_tree.get("nodes", []):
                role = (node.get("role", {}).get("value", "") or "").lower()
                if role not in AX_INTERACTIVE:
                    continue
                bnode_id = node.get("backendDOMNodeId") or node.get("backendNodeId") or 0
                if not bnode_id:
                    continue
                props = node.get("properties", []) or []
                name = ""
                for p in props:
                    if p.get("name") == "name":
                        pv = p.get("value", {})
                        name = str(pv.get("value", "")) if isinstance(pv, dict) else str(pv)
                idx += 1
                ref = f"e{idx}"
                fields.append({
                    "ref": ref, "label": name, "type": role,
                    "required": False, "placeholder": "", "value": "",
                    "id": "", "tag": "", "_idx": idx - 1, "_bnodeId": bnode_id,
                })
        except Exception:
            pass

    if not fields:
        return "", []

    lines = [f'[{f["ref"]}] {f["type"]} "{f["label"][:50]}"' for f in fields]
    return "\n".join(lines), fields


def _upload_file_direct(driver, file_path: str) -> bool:
    """Upload a file by injecting into ALL file inputs on the page.

    Uses send_keys on every matching file input element.
    Also tries clicking visible upload buttons as fallback.
    Returns True if at least one upload succeeded.
    """
    import os, time
    if not file_path or not os.path.isfile(file_path):
        return False
    file_path = os.path.abspath(file_path)

    # Method 1: Find ALL input[type=file], make visible, send_keys
    try:
        count = driver.execute_script("""
            var inputs = document.querySelectorAll('input[type="file"]');
            for (var i = 0; i < inputs.length; i++) {
                inputs[i].style.setProperty('display', 'block', 'important');
                inputs[i].style.setProperty('visibility', 'visible', 'important');
                inputs[i].style.setProperty('opacity', '1', 'important');
                inputs[i].style.setProperty('position', 'fixed', 'important');
                inputs[i].style.setProperty('top', (10 + i * 50) + 'px', 'important');
                inputs[i].style.setProperty('left', '10px', 'important');
                inputs[i].style.setProperty('zIndex', '99999', 'important');
                inputs[i].style.setProperty('width', '200px', 'important');
                inputs[i].style.setProperty('height', '40px', 'important');
            }
            return inputs.length;
        """)
        if count and int(count) > 0:
            from selenium.webdriver.common.by import By
            inputs = driver.find_elements(By.CSS_SELECTOR, 'input[type="file"]')
            sent = 0
            for inp in inputs:
                try:
                    inp.send_keys(file_path)
                    sent += 1
                except Exception:
                    pass
            if sent > 0:
                return True
    except Exception:
        pass

    # Method 2: Click visible upload/resume button, then send_keys
    try:
        clicked = driver.execute_script("""
            var candidates = document.querySelectorAll('button, a, [role="button"], div, span, label');
            for (var i = 0; i < candidates.length; i++) {
                var txt = (candidates[i].textContent || '').toLowerCase().trim();
                if (txt.includes('upload') || txt.includes('resume') || txt.includes('attach') || txt.includes('cover letter')) {
                    try {
                        var cs = window.getComputedStyle(candidates[i]);
                        if (cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity) > 0) {
                            candidates[i].click();
                            return true;
                        }
                    } catch(e) {}
                }
            }
            return false;
        """)
        if clicked:
            time.sleep(1.0)
            from selenium.webdriver.common.by import By
            inputs = driver.find_elements(By.CSS_SELECTOR, 'input[type="file"]')
            if inputs:
                inputs[0].send_keys(file_path)
                return True
    except Exception:
        pass

    return False

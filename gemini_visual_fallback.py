"""
gemini_visual_fallback.py

Reusable helpers for the Gemini-via-browser visual fallback used by the
auto-apply bot. The same code is exercised by test_gemini_signin_image.py
and called from general_auto_apply.py when the page is stuck.

Capture policy (per user feedback 2026-05-22):
  - Easy Apply: ONE screenshot of the modal. Modal already fits one
    viewport in 99% of cases; multi-shot scrolls produced duplicates.
  - External Apply: ONE screenshot of the current viewport only.
    No scrolling, no multi-shot — a single visible-portion capture
    per turn so Gemini sees only the current page portion.

Public surface:
  paste_images_into_gemini(driver, composer, image_paths) -> int
      Copy each image to the OS clipboard via PowerShell and Ctrl+V it into
      the Gemini composer. Auto-dismisses the first-time consent dialog.
      Returns the number of images that produced an attachment chip.

  capture_fullpage_screenshots(driver, out_dir) -> list[Path]
      Scroll the page in viewport-height steps; one PNG per scroll position.

  capture_modal_screenshots(driver, modal_el, out_dir) -> list[(Path,label)]
      Scroll WITHIN a modal (Easy Apply popup) and label each shot with its
      view position ("current view", "scrolled down N step(s)", ...).

  minimize_console_window() / restore_console_window()
      Win32 helpers so the terminal doesn't show up in the screenshots.

  minimize_browser(driver) / restore_browser(driver)
      Selenium wrappers, with Win32 SetForegroundWindow restore so the
      browser actually comes back to the front (CDP-only restore can leave
      a Chrome window buried below other apps).

  find_composer(driver)
      Locate Gemini's text input. Same selectors as the test script.

  dismiss_consent_dialog(driver) -> bool
      Click "Agree" on Gemini's first-time "Creating content from images
      and files" dialog if it's currently open. Returns True on click.

The module deliberately has no hard dependency on undetected-chromedriver
or anything beyond stdlib + selenium, so it can be imported from either
the test script (vanilla Chrome) or general_auto_apply.py (uc.Chrome).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import base64
import time
from pathlib import Path

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys


# ──────────────────────────────────────────────────────────────────────────────
# Composer / page DOM helpers
# ──────────────────────────────────────────────────────────────────────────────

_COMPOSER_SELECTORS = [
    "rich-textarea div[contenteditable='true']",
    "div[contenteditable='true']",
    "textarea",
    "[aria-label*='prompt']",
    "[aria-label*='Enter']",
    ".ql-editor",
    "div.input-area [contenteditable]",
]


def find_composer(driver):
    for sel in _COMPOSER_SELECTORS:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                if el.is_displayed():
                    return el
        except Exception:
            continue
    return None


# ──────────────────────────────────────────────────────────────────────────────
# Consent-dialog auto-dismiss
# ──────────────────────────────────────────────────────────────────────────────

_DISMISS_CONSENT_JS = r"""
function _walk(root, out) {
    if (!root) return;
    try {
        if (root.querySelectorAll) {
            var ns = root.querySelectorAll('*');
            for (var i = 0; i < ns.length; i++) out.push(ns[i]);
        }
    } catch (e) {}
    try { if (root.shadowRoot) _walk(root.shadowRoot, out); } catch (e) {}
    try {
        var kids = root.children || [];
        for (var j = 0; j < kids.length; j++) _walk(kids[j], out);
    } catch (e) {}
}
var all = [];
_walk(document, all);
var agreeBtn = null;
var bestLen = Infinity;
for (var i = 0; i < all.length; i++) {
    var b = all[i];
    var tag = (b.tagName || '').toLowerCase();
    if (tag !== 'button' && (b.getAttribute && b.getAttribute('role')) !== 'button') continue;
    var lab = ((b.getAttribute && b.getAttribute('aria-label') || '') + ' '
            + (b.innerText || b.textContent || '')).toLowerCase().trim();
    if (!lab) continue;
    if (lab === 'agree' || lab === 'i agree' || lab === 'accept'
        || lab === 'continue' || lab === 'ok' || lab === 'got it' || lab === 'understood') {
        if (lab.length < bestLen) {
            var r;
            try { r = b.getBoundingClientRect(); } catch (e) { continue; }
            if (!r || r.width < 2 || r.height < 2) continue;
            agreeBtn = b;
            bestLen = lab.length;
        }
    }
}
var pageText = (document.body.innerText || '').toLowerCase();
var hasConsent = (pageText.indexOf('creating content from images') !== -1
               || pageText.indexOf('rights to any images or files') !== -1
               || pageText.indexOf("comply with google's") !== -1
               || pageText.indexOf('prohibited use policy') !== -1);
if (agreeBtn && hasConsent) {
    try { agreeBtn.click(); return true; } catch (e) {}
}
return false;
"""


def dismiss_consent_dialog(driver) -> bool:
    try:
        return bool(driver.execute_script(_DISMISS_CONSENT_JS))
    except Exception:
        return False


# ──────────────────────────────────────────────────────────────────────────────
# Attachment-chip detection
# ──────────────────────────────────────────────────────────────────────────────

_COUNT_CHIPS_JS = r"""
function _walk(root, out) {
    if (!root) return;
    try {
        if (root.querySelectorAll) {
            var sels = [
                'uploader-thumbnail', 'thumbnail', 'attachment-chip',
                '[class*="attachment-chip" i]',
                '[class*="thumbnail-container" i]',
                '[class*="upload-container" i] img',
                '[data-test-id*="thumbnail"]',
                'button[aria-label*="Remove" i]',
                'button[aria-label*="remove file" i]',
                'button[aria-label*="remove image" i]',
                'button[aria-label*="remove attachment" i]',
            ];
            for (var s = 0; s < sels.length; s++) {
                try {
                    var els = root.querySelectorAll(sels[s]);
                    for (var i = 0; i < els.length; i++) out.push(els[i]);
                } catch (e) {}
            }
            try {
                var imgs = root.querySelectorAll('img');
                for (var k = 0; k < imgs.length; k++) {
                    var src = imgs[k].src || '';
                    if (src.indexOf('blob:') === 0 || src.indexOf('data:image') === 0) {
                        out.push(imgs[k]);
                    }
                }
            } catch (e) {}
        }
    } catch (e) {}
    try { if (root.shadowRoot) _walk(root.shadowRoot, out); } catch (e) {}
    try {
        var kids = root.children || [];
        for (var j = 0; j < kids.length; j++) _walk(kids[j], out);
    } catch (e) {}
}
var out = [];
_walk(document, out);
var seen = new Set();
var n = 0;
for (var i = 0; i < out.length; i++) {
    var el = out[i];
    var r;
    try { r = el.getBoundingClientRect(); } catch (e) { continue; }
    if (!r || r.width < 4 || r.height < 4) continue;
    var key = Math.round(r.x) + ',' + Math.round(r.y) + ',' + Math.round(r.width) + ',' + Math.round(r.height);
    if (seen.has(key)) continue;
    seen.add(key);
    n++;
}
return n;
"""


def count_attachment_chips(driver) -> int:
    try:
        return driver.execute_script(_COUNT_CHIPS_JS) or 0
    except Exception:
        return 0


_CLEAR_COMPOSER_ATTACHMENTS_JS = r"""
var composer = arguments[0];
if (!composer) return 0;
var cr;
try { cr = composer.getBoundingClientRect(); } catch (e) { return 0; }
var buttons = Array.from(document.querySelectorAll('button[aria-label]'));
var removed = 0;
for (var i = 0; i < buttons.length; i++) {
    var button = buttons[i];
    var label = (button.getAttribute('aria-label') || '').toLowerCase();
    if (label.indexOf('remove file') < 0 &&
        label.indexOf('remove image') < 0 &&
        label.indexOf('remove attachment') < 0) continue;
    var r;
    try { r = button.getBoundingClientRect(); } catch (e) { continue; }
    if (!r || r.width < 2 || r.height < 2) continue;
    // Gemini's unsent attachment tray is directly above the bottom composer.
    // Do not touch similarly named controls in older chat messages.
    if (r.bottom < cr.top - 520 || r.top > cr.bottom + 80) continue;
    try { button.click(); removed++; } catch (e) {}
}
return removed;
"""


def clear_composer_attachments(driver, composer) -> int:
    """Remove stale unsent Gemini attachment chips near the active composer."""
    try:
        return int(driver.execute_script(_CLEAR_COMPOSER_ATTACHMENTS_JS, composer) or 0)
    except Exception:
        return 0


# ──────────────────────────────────────────────────────────────────────────────
# Clipboard image-paste (Windows)
# ──────────────────────────────────────────────────────────────────────────────


def _copy_image_to_clipboard_windows(image_path: Path) -> bool:
    from browser_input_policy import browser_scoped_only
    if browser_scoped_only():
        return False
    if sys.platform != "win32" or not image_path.exists():
        return False
    escaped = str(image_path.resolve()).replace("'", "''")
    ps_cmd = (
        "Add-Type -AssemblyName System.Drawing;"
        "Add-Type -AssemblyName System.Windows.Forms;"
        f"$img = [System.Drawing.Image]::FromFile('{escaped}');"
        "[System.Windows.Forms.Clipboard]::SetImage($img);"
        "$img.Dispose();"
        "Write-Output 'OK'"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return r.returncode == 0 and "OK" in (r.stdout or "")
    except Exception:
        return False


def _focus_and_paste(driver, composer) -> bool:
    from browser_input_policy import browser_scoped_only
    if browser_scoped_only(driver):
        return False
    try:
        composer.click()
        time.sleep(0.1)
    except Exception:
        pass
    try:
        ActionChains(driver).key_down(Keys.CONTROL).send_keys("v").key_up(
            Keys.CONTROL
        ).perform()
        return True
    except Exception:
        try:
            composer.send_keys(Keys.CONTROL, "v")
            return True
        except Exception:
            return False


# Module-level result of the last paste_images_into_gemini call so callers
# (e.g. _run_visual_fallback in general_auto_apply.py) can detect a 0-pasted
# round-trip without changing the gemini.ask() return signature.
_last_paste_count: int = -1  # -1 = no paste attempted yet


def _js_paste_images(driver, composer, image_paths: list) -> int:
    """FAST tier (user 2026-06-12: "ss paste takes time — make it fast"):
    attach ALL images in ONE synthetic paste event. Builds a DataTransfer of
    File objects from base64 inside the page and dispatches ClipboardEvent
    'paste' on the composer — no OS clipboard, no window focus, no per-image
    serialization. Returns chips landed (0 → caller falls back to the OS
    clipboard loop)."""
    import base64

    payload = []
    for img in image_paths:
        if isinstance(img, str):
            img = Path(img)
        try:
            payload.append([img.name, base64.b64encode(img.read_bytes()).decode()])
        except Exception:
            continue
    if not payload:
        return 0
    chips_before = count_attachment_chips(driver)
    try:
        n_files = driver.execute_script(
            r"""
            var pairs = arguments[0], composer = arguments[1];
            var dt = new DataTransfer();
            for (var i = 0; i < pairs.length; i++) {
                var bin = atob(pairs[i][1]);
                var arr = new Uint8Array(bin.length);
                for (var j = 0; j < bin.length; j++)
                    arr[j] = bin.charCodeAt(j);
                dt.items.add(new File([arr], pairs[i][0],
                                      {type: 'image/png'}));
            }
            composer.focus();
            composer.dispatchEvent(new ClipboardEvent('paste', {
                clipboardData: dt, bubbles: true, cancelable: true}));
            return dt.files.length;
        """,
            payload,
            composer,
        )
    except Exception:
        return 0
    if not n_files:
        return 0
    want = chips_before + len(payload)
    deadline = time.time() + 12.0
    landed = chips_before
    while time.time() < deadline:
        time.sleep(0.1)
        dismiss_consent_dialog(driver)
        landed = count_attachment_chips(driver)
        if landed >= want:
            break
    # A single file can render a thumbnail, wrapper and remove control.
    return min(n_files, max(0, landed - chips_before))


def paste_images_into_gemini(driver, composer, image_paths: list[Path]) -> int:
    """Attach images to the Gemini composer.

    FAST PATH: one synthetic JS paste event carrying every image at once (no
    OS clipboard / focus dependency, all images upload in parallel).
    FALLBACK: the original per-image OS clipboard + Ctrl+V loop when the JS
    paste lands zero chips. Auto-dismisses the first-time "Creating content
    from images and files" dialog if it appears. Returns the count of images
    that produced an attachment chip. Also stored on the module-level
    `_last_paste_count` for callers who can't plumb the count through their
    existing gemini-ask wrapper.
    """
    global _last_paste_count
    _last_paste_count = 0
    if sys.platform != "win32":
        return 0
    if not image_paths or composer is None:
        return 0
    removed = clear_composer_attachments(driver, composer)
    if removed:
        time.sleep(0.15)
    if os.environ.get("AUTO_APPLY_JS_IMAGE_PASTE", "1") != "0":
        n = _js_paste_images(driver, composer, list(image_paths))
        if n > 0:
            _last_paste_count = n
            return n
        # 0 chips → Gemini ignored the synthetic paste; OS loop below.
    from browser_input_policy import browser_scoped_only
    if browser_scoped_only(driver):
        return 0
    # Always attempt paste — the model supports images; transient failures
    # (focus race, clipboard contention) should not permanently disable it.
    pasted = 0
    any_landed = False
    for img in image_paths:
        # Callers pass str paths (e.g. visual driver full-page segments) —
        # coerce so .exists() never crashes the whole multi-image paste.
        if isinstance(img, str):
            img = Path(img)
        if not img.exists():
            continue
        landed = False
        for _attempt in range(2):  # primary + 1 retry
            chips_before = count_attachment_chips(driver)
            if not _copy_image_to_clipboard_windows(img):
                continue
            time.sleep(0.08)
            if not _focus_and_paste(driver, composer):
                continue
            # Fast 0.1s chip poll (same ~12s cap) — the chip usually lands
            # in <1s; the old 0.3s steps added dead time to EVERY Gemini
            # turn (user 2026-06-11: speed pass).
            for _ in range(120):
                time.sleep(0.1)
                if dismiss_consent_dialog(driver):
                    # One-shot; don't re-paste — Gemini doesn't drop the
                    # in-flight paste on the first dismissal in practice.
                    time.sleep(0.5)
                if count_attachment_chips(driver) > chips_before:
                    landed = True
                    break
            if landed:
                break
            # Pause before retry so a slow upload isn't double-counted.
            time.sleep(0.4)
        if landed:
            any_landed = True
            pasted += 1
    # Model supports images — always attempt paste each call.
    _last_paste_count = pasted
    return pasted


# ──────────────────────────────────────────────────────────────────────────────
# Screenshot capture (full page + modal)
# ──────────────────────────────────────────────────────────────────────────────


def _safe_int(driver, js: str, default: int) -> int:
    try:
        v = driver.execute_script(js)
        return int(v) if v else default
    except Exception:
        return default


def _png_hash(path: Path) -> str:
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()
    except Exception:
        return ""


# ── Forbidden-phrase redaction in screenshots ─────────────────────────────
# Same list as the text censor in general_auto_apply.py; duplicated here so
# this module can stand alone. Per user 2026-05-23 — phrases like
# "AI not allowed" / "LLM not allowed" / "prohibited" must NOT be visible
# in screenshots either. We DON'T crop; we OVERLAY a solid black rect with
# "[REDACTED]" text over the element's bounding box via CSS before capture,
# then revert after capture.
_FORBIDDEN_SCREENSHOT_PHRASES = (
    "ai is not allowed",
    "ai is prohibited",
    "ai not allowed",
    "llm is not allowed",
    "llm is prohibited",
    "llm not allowed",
    "use of ai is not allowed",
    "use of ai is prohibited",
    "use of llm is not allowed",
    "use of llm is prohibited",
    "use of ai or llm is not allowed",
    "use of ai or llm is prohibited",
    "do not use ai",
    "do not use llm",
    "no ai assistance",
    "no llm assistance",
    "ai-generated responses are not allowed",
    "ai-generated responses prohibited",
    "without ai assistance",
    "without the use of ai",
    "without the use of llm",
    "chatgpt is not allowed",
    "chatgpt is prohibited",
)

_SCREENSHOT_REDACTION_MARKER_ATTR = "data-job-tailor-redacted"


def apply_screenshot_redactions(driver) -> int:
    """Inject CSS that COVERS (does not crop) every visible text node whose
    content contains any forbidden phrase. The element gets a solid black
    background + `color: black` so the text is invisible in screenshots,
    plus a `data-job-tailor-redacted` marker so we can revert it later.

    Returns the number of elements redacted. Call before `save_screenshot()`
    and pair with `revert_screenshot_redactions()` after the capture.
    Per user 2026-05-23 — don't crop, just put something over those phrases
    so they're not visible.
    """
    try:
        n = driver.execute_script(
            r"""
        var phrases = arguments[0];
        var marker = arguments[1];
        var hits = 0;
        // Walk text nodes; flag the closest "block-ish" ancestor so the
        // overlay covers the whole offending paragraph, not just a span.
        var walker = document.createTreeWalker(
            document.body, NodeFilter.SHOW_TEXT, null, false
        );
        var nodes = [];
        while (walker.nextNode()) nodes.push(walker.currentNode);
        for (var i = 0; i < nodes.length; i++) {
            var node = nodes[i];
            var t = (node.textContent || '').toLowerCase();
            if (!t.trim()) continue;
            var matched = false;
            for (var p = 0; p < phrases.length; p++) {
                if (t.indexOf(phrases[p]) !== -1) { matched = true; break; }
            }
            if (!matched) continue;
            var el = node.parentElement;
            if (!el) continue;
            // Walk up to a block-ish ancestor (max 4 hops).
            var blockEl = el;
            for (var hop = 0; hop < 4; hop++) {
                var disp = window.getComputedStyle(blockEl).display;
                if (disp === 'block' || disp === 'flex' || disp === 'grid'
                    || blockEl.tagName === 'LI' || blockEl.tagName === 'P'
                    || blockEl.tagName === 'DIV') break;
                if (!blockEl.parentElement) break;
                blockEl = blockEl.parentElement;
            }
            if (blockEl.getAttribute(marker)) continue;  // already redacted
            // Save original inline styles so we can revert.
            blockEl.setAttribute(marker, '1');
            blockEl.setAttribute(marker + '-bg', blockEl.style.background || '');
            blockEl.setAttribute(marker + '-color', blockEl.style.color || '');
            blockEl.setAttribute(marker + '-text', blockEl.style.textShadow || '');
            blockEl.style.background = '#000';
            blockEl.style.color = '#000';
            blockEl.style.textShadow = 'none';
            hits++;
        }
        return hits;
        """,
            list(_FORBIDDEN_SCREENSHOT_PHRASES),
            _SCREENSHOT_REDACTION_MARKER_ATTR,
        )
        return int(n or 0)
    except Exception:
        return 0


def revert_screenshot_redactions(driver) -> None:
    """Undo `apply_screenshot_redactions` — restore original inline styles."""
    try:
        driver.execute_script(
            r"""
        var marker = arguments[0];
        var els = document.querySelectorAll('[' + marker + ']');
        for (var i = 0; i < els.length; i++) {
            var el = els[i];
            el.style.background = el.getAttribute(marker + '-bg') || '';
            el.style.color = el.getAttribute(marker + '-color') || '';
            el.style.textShadow = el.getAttribute(marker + '-text') || '';
            el.removeAttribute(marker);
            el.removeAttribute(marker + '-bg');
            el.removeAttribute(marker + '-color');
            el.removeAttribute(marker + '-text');
        }
        """,
            _SCREENSHOT_REDACTION_MARKER_ATTR,
        )
    except Exception:
        pass


def capture_fullpage_screenshots(
    driver, out_dir: Path, max_shots: int = 20
) -> list[Path]:
    """Scroll the page in SMALL increments and save one PNG per step.

    Per user feedback 2026-05-22: take a screenshot, scroll a little,
    screenshot, scroll a little more — the goal is to cover the ENTIRE
    page with overlapping shots so no field or button at the boundary
    between two views is missed. Step size is 50% of the viewport
    height so consecutive shots share ~50% overlap.

    Duplicates (same SHA-1 as a previously kept shot) are discarded so
    the visual-fallback never pastes the same view twice. Returns the
    list of unique image paths in scroll order (top first).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    page_h = _safe_int(driver, "return document.documentElement.scrollHeight", 1000)
    vh = _safe_int(driver, "return window.innerHeight", 800)
    # 50% of viewport → ~50% overlap between consecutive shots.
    # Floor at 200px so very short viewports still make forward progress.
    step = max(int(vh * 0.5), 200)

    try:
        driver.execute_script("window.scrollTo(0, 0);")
        time.sleep(0.3)
    except Exception:
        pass

    # Apply forbidden-phrase redactions BEFORE the scroll-loop so every
    # screenshot covers any "AI not allowed" / "LLM prohibited" disclaimers.
    # Reverted at the end so the page returns to its original appearance.
    _redacted_n = apply_screenshot_redactions(driver)
    if _redacted_n:
        print(
            f"[visual-fallback] Redacted {_redacted_n} forbidden-phrase element(s) before capture."
        )

    paths: list[Path] = []
    try:
        seen_hashes: set[str] = set()
        pos = 0
        idx = 0
        stuck_scroll_at: int = -1
        stuck_scroll_streak = 0
        while pos < page_h and idx < max_shots:
            try:
                driver.execute_script(f"window.scrollTo(0, {pos});")
            except Exception:
                break
            time.sleep(0.45)
            idx += 1
            p = out_dir / f"page_{idx:02d}.png"
            try:
                driver.save_screenshot(str(p))
            except Exception:
                break

            h = _png_hash(p)
            if h and h in seen_hashes:
                # Same view as before — drop and stop if it's the bottom of the page.
                try:
                    p.unlink(missing_ok=True)
                except Exception:
                    pass
            else:
                if h:
                    seen_hashes.add(h)
                paths.append(p)

            # Did we reach the bottom OR is the page refusing to scroll further?
            try:
                cur_scroll = _safe_int(
                    driver, "return window.scrollY || window.pageYOffset || 0;", pos
                )
            except Exception:
                cur_scroll = pos
            if cur_scroll + vh >= page_h - 5:
                break
            if cur_scroll == stuck_scroll_at:
                stuck_scroll_streak += 1
                if stuck_scroll_streak >= 2:
                    break  # Scroll position frozen → can't go further.
            else:
                stuck_scroll_at = cur_scroll
                stuck_scroll_streak = 0
            pos += step
    finally:
        # Revert redactions so the page looks normal for subsequent local actions.
        if _redacted_n:
            revert_screenshot_redactions(driver)

    try:
        driver.execute_script("window.scrollTo(0, 0);")
    except Exception:
        pass
    return paths


def capture_viewport_screenshot(driver, out_dir: Path) -> list[Path]:
    """Capture a single screenshot of the current viewport only.

    Per user feedback: for external apply, capture ONE screenshot
    of only the current visible portion of the web page — no
    scrolling, no multi-shot. Uses CDP Page.captureScreenshot
    with fromViewport=True so Gemini sees exactly the visible
    page; falls back to the default full-page screenshot if CDP
    is unavailable.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    _redacted_n = apply_screenshot_redactions(driver)
    if _redacted_n:
        print(
            f"[visual-fallback] Redacted {_redacted_n} forbidden-phrase "
            f"element(s) before capture."
        )
    p = out_dir / "viewport_01.png"
    try:
        resp = driver.execute_cdp_cmd(
            "Page.captureScreenshot", {"format": "png", "fromViewport": True}
        )
        png_bytes = base64.b64decode(resp["data"])
        with open(p, "wb") as _f:
            _f.write(png_bytes)
    except Exception:
        try:
            driver.save_screenshot(str(p))
        except Exception:
            if _redacted_n:
                revert_screenshot_redactions(driver)
            return []
    if _redacted_n:
        revert_screenshot_redactions(driver)
    return [p]


def capture_modal_screenshots(
    driver, modal, out_dir: Path, max_shots: int = 8
) -> list[tuple[Path, str]]:
    """Capture ONE screenshot of the LinkedIn Easy Apply modal, scrolled
    to the BOTTOM first so the Next / Review / Submit action buttons are
    in frame.

    Per user feedback 2026-05-22: Easy Apply only needs one screenshot.
    Per user feedback 2026-05-23: when Gemini said STUCK, it was because
    the modal had scrolled to the top and the action buttons were below
    the fold. Scrolling to bottom guarantees those buttons are visible —
    Gemini's STUCK rate drops because it can now SEE the Next/Submit
    button it should click.

    `max_shots` is accepted for backwards compatibility but ignored.
    """
    _ = max_shots  # unused; kept for API compatibility
    out_dir.mkdir(parents=True, exist_ok=True)
    # Scroll modal to bottom so Next/Submit/Review buttons land in frame.
    try:
        driver.execute_script(
            "arguments[0].scrollTop = arguments[0].scrollHeight;",
            modal,
        )
        time.sleep(0.4)
    except Exception:
        pass
    # Redact forbidden phrases before capture (per user 2026-05-23).
    _redacted_n = apply_screenshot_redactions(driver)
    if _redacted_n:
        print(
            f"[visual-fallback] Redacted {_redacted_n} forbidden-phrase element(s) in modal."
        )
    p = out_dir / "modal_01.png"
    try:
        try:
            modal.screenshot(str(p))
        except Exception:
            try:
                driver.save_screenshot(str(p))
            except Exception:
                return []
    finally:
        if _redacted_n:
            revert_screenshot_redactions(driver)
    if not p.exists() or p.stat().st_size < 100:
        return []
    return [
        (
            p,
            "Easy Apply modal scrolled to BOTTOM (Next/Submit buttons "
            "should be visible in this view)",
        )
    ]


# ──────────────────────────────────────────────────────────────────────────────
# Window minimize / restore (Win32)
# ──────────────────────────────────────────────────────────────────────────────

_SW_MINIMIZE = 6
_SW_RESTORE = 9
_SW_SHOWNORMAL = 1


def minimize_console_window() -> None:
    """Minimize the Python process's console window (Windows only)."""
    from browser_input_policy import browser_scoped_only
    if browser_scoped_only():
        return
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, _SW_MINIMIZE)
    except Exception:
        pass


def restore_console_window() -> None:
    """Restore the Python process's console window (Windows only)."""
    from browser_input_policy import browser_scoped_only
    if browser_scoped_only():
        return
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, _SW_RESTORE)
    except Exception:
        pass


def minimize_browser(driver) -> None:
    """Minimize a Selenium-controlled browser window."""
    try:
        driver.minimize_window()
    except Exception:
        try:
            driver.set_window_position(-32000, -32000)
        except Exception:
            pass


def restore_browser(driver) -> None:
    """Restore a previously-minimized browser window."""
    try:
        driver.set_window_state("normal")
    except Exception:
        try:
            driver.set_window_position(0, 0)
            driver.set_window_size(1100, 900)
        except Exception:
            pass


# ──────────────────────────────────────────────────────────────────────────────
# High-level visual fallback
# ──────────────────────────────────────────────────────────────────────────────


def build_easy_apply_prompt(image_labels: list[str], action_vocab: str) -> str:
    """Prompt for Easy Apply visual fallback.

    image_labels is one string per attached screenshot describing which
    portion of the modal it shows ("current view (top of modal)",
    "scrolled down 1 step", etc).
    """
    parts = [
        "I'm filling a LinkedIn Easy Apply modal and got stuck — the modal hasn't",
        "changed across the last few automated scans. Below are screenshots of the",
        "modal at different scroll positions:",
        "",
    ]
    for i, label in enumerate(image_labels, 1):
        parts.append(f"  Screenshot {i}: {label}")
    parts += [
        "",
        "Look at the modal contents and figure out what action would advance it",
        "(filling a missing required field, picking a dropdown option, clicking",
        "the Next / Review / Submit button, etc.).",
        "",
        "If the action targets a field/button visible in a screenshot that is NOT",
        "the current view, emit a SCROLL action FIRST so the page brings it into",
        "view, then the actual action. For example:",
        "    SCROLL down",
        '    CLICK "Next"',
        "",
        "Reply with ONLY action lines (one per line) in this vocabulary:",
        action_vocab,
        "",
        "No prose. No explanations. Just actions.",
    ]
    return "\n".join(parts)


def build_external_apply_prompt(num_shots: int, action_vocab: str) -> str:
    parts = [
        f"I'm filling an external job-application form and got stuck — the page",
        f"hasn't changed across the last few automated scans. Attached are",
        f"{num_shots} top-to-bottom screenshots of the page in scroll order.",
        "",
        "Identify what's needed to advance the form (filling a missing required",
        "field, fixing a validation error, clicking the visible Submit / Apply /",
        "Continue button, etc.). If the action targets a button or field that's",
        "not in the FIRST screenshot, emit SCROLL down first, then the action.",
        "",
        "Reply with ONLY action lines (one per line) in this vocabulary:",
        action_vocab,
        "",
        "No prose. No explanations. Just actions.",
    ]
    return "\n".join(parts)

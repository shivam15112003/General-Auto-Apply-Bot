"""Deterministic LinkedIn Easy Apply driver — open-source consensus algorithm.

User 2026-05-29: "not use SOM, search online learn how Easy Apply bots work,
understand, then implement a new logic."

Researched against (2026-05-29):
  - LukasBures/linkedin-easy-apply-bot (apply_flow_service.py) — actively maintained
  - madingess/EasyApplyBot (linkedineasyapply.py)
  - wodsuz/EasyApplyJobsBot

Zero SOM. Zero Gemini calls. Pure CSS-selector state machine using LinkedIn's
own internal QA test attributes (`data-live-test-easy-apply-*-button`) plus
its progress meter as the source-of-truth for "did the step advance".

Algorithm per loop:
  1. Detect state by button precedence:
       done > submit > review > next > modal_no_cta > outside_modal
  2. If `done`: applied — exit.
  3. Fill required fields (radios, selects, text inputs, phone) from applicant.
  4. Upload resume / cover letter if file inputs are present.
  5. Uncheck "follow company" on the submit step.
  6. Click the action button for the current state.
  7. Wait for the artdeco progress meter to advance (8s).
Hard caps: 25 loops, 30s without a transition.

Public entry point:
  run_easy_apply(driver, applicant, *, jid, log=print,
                 resume_path=None, cover_letter_path=None) -> EasyApplyResult
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webelement import WebElement


# ──────────────────────────────────────────────────────────────────────────
# Selectors — verbatim from the open-source consensus (2026-05-29 research)
# ──────────────────────────────────────────────────────────────────────────

_MODAL_SEL = (
    # 2026-05-29 user diag showed `class_easy_apply=0, artdeco_modal_tag=0,
    # data_test_modal=0, role_dialog=1` — LinkedIn now ships a markup variant
    # where the only modal marker is bare [role='dialog']. Even the most-current
    # open-source bots (LukasBures March 2026) miss this. Order: most-specific
    # selectors first so they win when present; the bare role=dialog catch-all
    # is last and is the safety net.
    "div.jobs-easy-apply-modal, "
    "div.jobs-easy-apply-modal__content, "
    "div[data-test-modal], "
    "[data-test-modal-id='easy-apply'], "
    "[aria-label*='apply' i][role='dialog'], "
    "dialog[open], "
    "[aria-modal='true'], "
    "[role='dialog']"
)

# LinkedIn's own QA hooks for footer buttons — most stable identifier when
# present. Falls back to aria-label text, then visible button text — that last
# tier catches the case where LinkedIn ships a markup variant WITHOUT the
# data-attributes (which is what the user saw on 2026-05-29 Exituity).
_NEXT_SELECTORS = (
    "button[data-live-test-easy-apply-next-button]",
    "button[data-easy-apply-next-button]",
    "button[aria-label*='Continue to next step']",
    "button[aria-label*='Continue' i]",
    "button[aria-label*='Next' i]",
    # Open-source consensus footer selectors (Easy Apply renders the primary
    # CTA as artdeco-button--primary inside a footer). Used when LinkedIn
    # ships a markup variant WITHOUT data-attributes / specific aria-labels;
    # we rely on visible text matching (_NEXT_TEXTS) to confirm intent before
    # clicking. Order: most-specific footer scope first.
    ".jobs-easy-apply-footer button.artdeco-button--primary",
    "footer button.artdeco-button--primary",
    "button.artdeco-button--primary[type='button']",
    ".artdeco-modal__actionbar button.artdeco-button--primary",
)
_REVIEW_SELECTORS = (
    "button[data-live-test-easy-apply-review-button]",
    "button[aria-label*='Review your application']",
    "button[aria-label*='Review' i]",
    ".jobs-easy-apply-footer button.artdeco-button--primary",
    "footer button.artdeco-button--primary",
    "button.artdeco-button--primary[type='button']",
)
_SUBMIT_SELECTORS = (
    "button[data-live-test-easy-apply-submit-button]",
    "button[aria-label*='Submit application']",
    "button[aria-label*='Submit' i]",
    ".jobs-easy-apply-footer button.artdeco-button--primary",
    "footer button.artdeco-button--primary",
    "button.artdeco-button--primary[type='submit']",
    "button.artdeco-button--primary[type='button']",
)

# Visible button-TEXT fallbacks — used when no selector matches. These are the
# strings LinkedIn renders inside the button itself. Lowercase comparison.
# Expanded 2026-06-03: include "continue applying" (some Easy Apply variants),
# the bare "save and continue" wording (test environments), and "send" /
# "send application" (Easy Apply variant for some companies).
_NEXT_TEXTS = ("continue to next step", "next", "continue",
               "continue applying", "save and continue")
_REVIEW_TEXTS = ("review your application", "review", "review application")
_SUBMIT_TEXTS = ("submit application", "submit", "send application", "send")

_PROGRESS_SEL = "progress.artdeco-completeness-meter-linear__progress-element"
_PROGRESS_REGION_SEL = "div[role='region'][aria-label*='progress']"

# Form-section groupings (radios live inside these).
_FORM_GROUP_SEL = (
    ".jobs-easy-apply-form-section__grouping, fieldset, .fb-form-element"
)

# Validation errors — used to decide whether to retry vs bail.
_VALIDATION_ERR_SEL = (
    ".artdeco-inline-feedback__message, .jobs-easy-apply-form-error, [role='alert']"
)

# Resume / cover letter / transcript file inputs. LinkedIn's Easy Apply
# upload widget uses `jobs-document-upload-file-input-upload-<kind>` for the
# id, so an attribute-substring match catches every variant we see in the wild.
_RESUME_INPUT_SEL = (
    "input[type='file'][id*='resume' i], "
    "input[type='file'][name*='resume' i], "
    "input[type='file'][aria-label*='resume' i], "
    "input[type='file'][accept*='resume' i]"
)
_COVER_INPUT_SEL = (
    "input[type='file'][id*='cover' i], "
    "input[type='file'][name*='cover' i], "
    "input[type='file'][aria-label*='cover' i], "
    "input[type='file'][accept*='cover' i]"
)
_TRANSCRIPT_INPUT_SEL = (
    "input[type='file'][id*='upload-transcript'], "
    "input[type='file'][id*='transcript'], "
    "input[type='file'][name*='transcript'], "
    "input[type='file'][aria-label*='transcript' i]"
)

# Confirmation markers in page body text once the application is submitted.
_CONFIRMATION_MARKERS = (
    "application submitted",
    "application was sent",
    "your application was sent",
    "submitted application",
)


# ──────────────────────────────────────────────────────────────────────────
# Types
# ──────────────────────────────────────────────────────────────────────────

class State(Enum):
    DONE = "done"
    SUBMIT = "submit"
    REVIEW = "review"
    NEXT = "next"
    MODAL_NO_CTA = "modal_no_cta"
    OUTSIDE_MODAL = "outside_modal"


@dataclass
class EasyApplyResult:
    status: str  # "applied" | "skipped" | "handoff" | "failed"
    reason: str
    loops: int = 0
    final_progress: Optional[int] = None
    states_seen: list = field(default_factory=list)


# ──────────────────────────────────────────────────────────────────────────
# Driver helpers
# ──────────────────────────────────────────────────────────────────────────

def _find_first_visible(driver, selectors: tuple[str, ...]) -> Optional[WebElement]:
    """Return the first VISIBLE element matching any of `selectors`, or None.
    Iterates in selector order, then per-element to pick the first visible
    match. Mirrors `_find_clickable` in the LukasBures reference."""
    for sel in selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                try:
                    if el.is_displayed() and el.is_enabled():
                        return el
                except Exception:
                    continue
        except Exception:
            continue
    return None


def _find_modal(driver) -> Optional[WebElement]:
    """Find the visible Easy Apply modal.

    Tier 1: respect the caller-pinned `window.__easy_apply_scope_el` that the
            deterministic post-click code already sets — that pin survived
            until SOM looked at it on 2026-05-29 (diag: `pinned_connected:True`).
    Tier 2: selector cascade (most specific first; catches bare role='dialog').
    Tier 3: footer-button climb — if a Submit/Review/Next button is visible,
            climb to the nearest ≥400×300 ancestor with form inputs and
            return that. Bullet-proofs against LinkedIn dropping every modal
            marker. Returns body as a last resort so the driver has SOME scope.
    """
    # Tier 1: caller-pinned scope (still attached + visible + reasonable size).
    try:
        pinned = driver.execute_script(r"""
            var p = window.__easy_apply_scope_el;
            if (!p || !p.isConnected) return null;
            var s = getComputedStyle(p);
            if (s.display === 'none' || s.visibility === 'hidden') return null;
            if (parseFloat(s.opacity||'1') < 0.05) return null;
            var r = p.getBoundingClientRect();
            if (r.width < 200 || r.height < 200) return null;
            return p;
        """)
        if pinned is not None:
            return pinned
    except Exception:
        pass
    # Tier 2: selector-based.
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, _MODAL_SEL):
            try:
                if not el.is_displayed():
                    continue
                sz = el.size
                if sz.get('width', 0) >= 200 and sz.get('height', 0) >= 100:
                    return el
            except Exception:
                continue
    except Exception:
        pass
    # Tier 3: footer-button climb (any Easy Apply button → its modal ancestor).
    try:
        modal_anc = driver.execute_script(r"""
            function vis(el){
                if (!el) return false;
                var s = getComputedStyle(el);
                if (s.display==='none' || s.visibility==='hidden') return false;
                var r = el.getBoundingClientRect();
                return r.width >= 10 && r.height >= 10;
            }
            var btn = document.querySelector(arguments[0]);
            if (!btn) return null;
            var anc = btn.parentElement, hops = 0;
            while (anc && hops < 12) {
                if (vis(anc)) {
                    var r = anc.getBoundingClientRect();
                    if (r.width >= 400 && r.height >= 300
                            && anc.querySelector('input,textarea,select,button')) {
                        return anc;
                    }
                }
                anc = anc.parentElement; hops++;
            }
            return document.body || null;
        """, ", ".join(_NEXT_SELECTORS + _REVIEW_SELECTORS + _SUBMIT_SELECTORS))
        if modal_anc is not None:
            return modal_anc
    except Exception:
        pass
    return None


def _find_button_by_text(driver, texts: tuple[str, ...],
                         include_disabled: bool = False) -> Optional[WebElement]:
    """Find a button by visible innerText / aria-label matching any of `texts`.

    `include_disabled` is critical: the user 2026-05-29 Exituity run showed
    `next_aria=0, next_data_attr=0` even though the Apply modal was open —
    most likely the Next button was DISABLED at modal-open time (LinkedIn
    only enables Next once required fields are filled). The previous version
    skipped disabled buttons → driver returned outside_modal → bailed to
    broken legacy. State detection now passes include_disabled=True so it
    KNOWS the form has a Next/Submit step pending; the click path passes
    include_disabled=False so we only click enabled buttons. The driver fills
    required fields in between which un-disables the button."""
    # 2026-06-03: also walks nested same-origin iframes — LinkedIn ships some
    # Easy Apply variants with form fields in the outer iframe and the footer
    # buttons in a sub-iframe (or vice-versa). The walker collects buttons
    # from EVERY visible same-origin frame's document, not just the current
    # one, then matches by text. Coordinates are not needed (we just need a
    # clickable WebElement reference; once returned, the parent caller may
    # need to switch_to.frame before clicking — handled by `_safe_click`).
    try:
        return driver.execute_script(r"""
            var texts = arguments[0].map(function(t){ return t.toLowerCase(); });
            var includeDisabled = arguments[1];
            function visBtn(b){
                try {
                    var s = getComputedStyle(b);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                } catch(e) { return false; }
                return true;
            }
            function matchText(b, texts) {
                var t = ((b.innerText||b.textContent||'') + ' ' +
                         (b.getAttribute('aria-label')||'')).toLowerCase().trim();
                if (!t) return false;
                for (var j = 0; j < texts.length; j++) {
                    var w = texts[j];
                    if (t === w) return true;
                    if (t.indexOf(w) === 0) return true;
                    if ((' ' + t + ' ').indexOf(' ' + w + ' ') !== -1) return true;
                }
                return false;
            }
            function scan(doc){
                try {
                    var btns = doc.querySelectorAll('button, [role="button"]');
                    for (var i = 0; i < btns.length; i++) {
                        var b = btns[i];
                        try {
                            if (!visBtn(b)) continue;
                            if (!includeDisabled) {
                                if (b.disabled || b.getAttribute('aria-disabled') === 'true') continue;
                            }
                            if (matchText(b, texts)) return b;
                        } catch (e) { continue; }
                    }
                } catch(e) {}
                // Recurse into same-origin iframes inside this document.
                try {
                    var frames = doc.querySelectorAll('iframe');
                    for (var k = 0; k < frames.length; k++) {
                        try {
                            var inner = frames[k].contentDocument;
                            if (!inner) continue;
                            var found = scan(inner);
                            if (found) return found;
                        } catch (e) {}
                    }
                } catch(e) {}
                return null;
            }
            return scan(document);
        """, list(texts), include_disabled)
    except Exception:
        return None


def _find_action_button(driver, selectors: tuple[str, ...],
                        texts: tuple[str, ...],
                        include_disabled: bool = False) -> Optional[WebElement]:
    """Selector-based find first; text-based fallback. Returns first hit.
    `include_disabled` is forwarded — state detection uses True; click uses False."""
    el = _find_first_visible(driver, selectors)
    if el is not None:
        # When include_disabled=False we still want to skip a selector-matched
        # but disabled button so the caller distinguishes "exists+disabled" from
        # "exists+clickable".
        try:
            if not include_disabled and (
                    not el.is_enabled() or el.get_attribute("aria-disabled") == "true"):
                # Fall through to text fallback (will catch it as enabled-only
                # there, or not at all).
                pass
            else:
                return el
        except Exception:
            return el
    return _find_button_by_text(driver, texts, include_disabled=include_disabled)


def _current_context_has_easy_apply_form(driver) -> bool:
    """Return True when the current browsing context contains the form body."""
    try:
        return bool(driver.execute_script(r"""
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 4 && r.height >= 4;
                } catch(e) { return false; }
            }
            function deepText(root) {
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    if (root.shadowRoot) t += deepText(root.shadowRoot);
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++) t += deepText(assigned[a]);
                    }
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e) {}
                return t;
            }
            function deepQueryAll(root, sel) {
                var out = [];
                if (!root) return out;
                try { out = out.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                try {
                    if (root.shadowRoot) {
                        out = out.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                        for (var i = 0; i < root.shadowRoot.children.length; i++)
                            out = out.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                    }
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++)
                            out = out.concat(deepQueryAll(assigned[a], sel));
                    }
                    for (var j = 0; j < root.children.length; j++)
                        out = out.concat(deepQueryAll(root.children[j], sel));
                } catch(e) {}
                return out;
            }
            var body = document.body;
            if (!body) return false;
            function hasMarkerIn(text) {
                return text.indexOf('apply to') !== -1 ||
                    text.indexOf('contact info') !== -1 ||
                    text.indexOf('mobile phone') !== -1 ||
                    text.indexOf('phone country code') !== -1 ||
                    text.indexOf('email address') !== -1 ||
                    text.indexOf('resume') !== -1 ||
                    text.indexOf('cover letter') !== -1 ||
                    text.indexOf('easy apply') !== -1 ||
                    text.indexOf('review your application') !== -1 ||
                    text.indexOf('submit application') !== -1;
            }
            // FAST PATH (2026-06-10): native innerText + plain selector —
            // this check runs at the top of EVERY loop iteration; the
            // recursive deepText walk cost hundreds of ms per call. Only
            // fall back to the deep shadow-DOM walk when the cheap pass
            // finds nothing (SDUI shadow-root variants).
            var fastText = (body.innerText || '').toLowerCase();
            if (hasMarkerIn(fastText)) {
                var fastFields = body.querySelectorAll(
                    'input, textarea, select, [role="combobox"], fieldset');
                for (var fi = 0; fi < fastFields.length; fi++) {
                    if (visible(fastFields[fi])) return true;
                }
            }
            var text = deepText(body).toLowerCase();
            if (!hasMarkerIn(text)) return false;
            var fields = deepQueryAll(body,
                'input, textarea, select, [role="combobox"], fieldset'
            ).filter(visible).length;
            return fields > 0;
        """))
    except Exception:
        return False


def _switch_to_easy_apply_form_context(driver, log: Optional[Callable] = None) -> bool:
    """Switch into the iframe that contains Easy Apply form fields, if any.

    Check current context first, then default_content, then accessible iframes.
    The unified driver may click footer buttons from the parent modal, so this
    helper must be able to recover back into the form frame afterward.
    """
    if _current_context_has_easy_apply_form(driver):
        return True

    try:
        driver.switch_to.default_content()
    except Exception:
        pass

    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    except Exception:
        frames = []

    for idx, frame in enumerate(frames):
        try:
            if not frame.is_displayed():
                continue
            size = frame.size or {}
            if size.get("width", 0) < 250 or size.get("height", 0) < 150:
                continue
        except Exception:
            continue
        try:
            driver.switch_to.default_content()
            driver.switch_to.frame(frame)
            if _current_context_has_easy_apply_form(driver):
                try:
                    driver.execute_script("window.__easy_apply_scope_el = document.body;")
                except Exception:
                    pass
                if log:
                    log(f"[easy-apply] using Easy Apply form iframe index={idx}")
                return True
        except Exception:
            continue

    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    if _current_context_has_easy_apply_form(driver):
        try:
            driver.execute_script("window.__easy_apply_scope_el = document.body;")
        except Exception:
            pass
        return False
    return False


def _find_action_button_any_context(driver, selectors: tuple[str, ...],
                                    texts: tuple[str, ...],
                                    include_disabled: bool = False) -> Optional[WebElement]:
    """Find an action button in the current frame, parent document, or iframes.

    LinkedIn often puts form fields in an iframe while the footer CTA lives in
    the parent modal. The returned element is left in the context where it was
    found so `_safe_click` can click it immediately.
    """
    btn = _find_action_button(driver, selectors, texts, include_disabled=include_disabled)
    if btn is not None:
        return btn

    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    btn = _find_action_button(driver, selectors, texts, include_disabled=include_disabled)
    if btn is not None:
        return btn

    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    except Exception:
        frames = []
    for frame in frames:
        try:
            if not frame.is_displayed():
                continue
            size = frame.size or {}
            if size.get("width", 0) < 250 or size.get("height", 0) < 150:
                continue
            driver.switch_to.default_content()
            driver.switch_to.frame(frame)
            btn = _find_action_button(driver, selectors, texts, include_disabled=include_disabled)
            if btn is not None:
                return btn
        except Exception:
            continue
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    return None


_PRIMARY_BUTTON_FALLBACK_SELECTORS = (
    # Canonical Easy Apply bot pattern (madingess / nicolomantini): single
    # class catches Next / Review / Submit. Text reading classifies which.
    ".jobs-easy-apply-footer button.artdeco-button--primary",
    "footer button.artdeco-button--primary",
    ".artdeco-modal__actionbar button.artdeco-button--primary",
    "button.artdeco-button--primary[type='submit']",
    "button.artdeco-button--primary[type='button']",
    "button.artdeco-button--primary",
    # SDUI / obfuscated-class variants — fall back to position+role.
    "[class*='footer'] button[type='submit']",
    "[class*='footer'] button[aria-label*='Submit' i]",
    "[class*='footer'] button[aria-label*='Continue' i]",
    "[class*='footer'] button[aria-label*='Review' i]",
    "[class*='actionbar'] button",
)


def _find_any_visible_primary_button(driver) -> Optional[WebElement]:
    """Fast primary-button finder. Single JS call, class-agnostic.

    Uses text/aria-label matching against action keywords instead of CSS class
    selectors — LinkedIn SDUI obfuscates all class names.

    When window.__easy_apply_scope_el is set (non-iframe modal detected), the
    search is scoped to that element's descendants to avoid finding main-page
    buttons like "save job".

    Also scrolls all scrollable containers in the scope to the bottom first
    so buttons below the split-screen fold become visible.
    """
    try:
        el = driver.execute_script(r"""
            // Phase 0: determine search scope from __easy_apply_scope_el
            var scope = window.__easy_apply_scope_el || document;
            function deepText(root) {
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    if (root.shadowRoot) t += deepText(root.shadowRoot);
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++) t += deepText(assigned[a]);
                    }
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e) {}
                return t;
            }
            function deepQueryAll(root, sel) {
                var out = [];
                if (!root) return out;
                try { out = out.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                try {
                    if (root.shadowRoot) {
                        out = out.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                        for (var i = 0; i < root.shadowRoot.children.length; i++)
                            out = out.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                    }
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++)
                            out = out.concat(deepQueryAll(assigned[a], sel));
                    }
                    for (var j = 0; j < root.children.length; j++)
                        out = out.concat(deepQueryAll(root.children[j], sel));
                } catch(e) {}
                return out;
            }

            // Phase 1: scroll all scrollable containers to the bottom
            var all = deepQueryAll(scope, 'div, section, main, aside');
            for (var i = 0; i < all.length; i++) {
                try {
                    var s = getComputedStyle(all[i]);
                    var oy = s.overflowY || s.overflow || '';
                    if ((oy === 'auto' || oy === 'scroll') && all[i].scrollHeight > all[i].clientHeight + 4) {
                        all[i].scrollTop = all[i].scrollHeight;
                    }
                } catch(e) {}
            }
            try { window.scrollTo(0, document.body.scrollHeight); } catch(e) {}

            // Phase 2: find the REAL primary action button.
            // 2026-06-09 user log: previous version did `text.indexOf('next')`
            // which matched "nextiva_ai_engineer_intern_resume.pdf" — a
            // RESUME RADIO BUTTON containing the company name "Nextiva". The
            // bot then clicked the radio thinking it was Next → wrong resume
            // selected → submitted wrong document.
            //
            // Fixes:
            //   • Word-boundary regex (/\bnext\b/) instead of substring.
            //   • Scoring system: footer-located + artdeco-button--primary
            //     + button.tag wins over a list-item or radio match.
            //   • Reject candidates inside list items, radios, file pickers,
            //     resume cards.
            var KW = /\b(next|submit|review|continue|send)\b/i;
            var REJECT_INSIDE = /^(LI|UL|FIELDSET|LABEL)$/;
            function ancestorBad(el){
                var n = el, hops = 0;
                while (n && n !== document.body && hops < 8) {
                    var t = (n.tagName || '').toUpperCase();
                    if (REJECT_INSIDE.test(t)) return true;
                    var role = (n.getAttribute && n.getAttribute('role')) || '';
                    if (role === 'radio' || role === 'listitem' || role === 'option')
                        return true;
                    var cls = ((n.className || '') + '').toString().toLowerCase();
                    if (/resume-card|document-card|upload-card|resume-pill|file-upload-input|file-upload-card|resume-picker|document-picker/.test(cls))
                        return true;
                    n = n.parentElement; hops++;
                }
                return false;
            }
            // User 2026-06-09: "add color detection — all next/review/submit
            // etc are in blue color then it will not do mistake". LinkedIn's
            // primary CTA blue is rgb(10, 102, 194) / #0a66c2. Hover variant
            // is rgb(0, 65, 130). Generic "primary blue" predicate: blue is
            // dominant, red is low. Bg AND nearest-ancestor bg (covers cases
            // where the button is transparent and the wrapper is blue).
            function isLinkedInBlue(rgbStr){
                if (!rgbStr) return false;
                var m = rgbStr.match(/rgba?\((\d+)\s*,\s*(\d+)\s*,\s*(\d+)/);
                if (!m) return false;
                var r = parseInt(m[1]), g = parseInt(m[2]), bl = parseInt(m[3]);
                // Blue dominant: B >= 130, R <= 60, G <= 140, B significantly > R.
                return bl >= 130 && r <= 60 && g <= 140 && bl > r * 2;
            }
            function bgChainIsBlue(el){
                var n = el, hops = 0;
                while (n && n !== document.body && hops < 5) {
                    try {
                        var bg = getComputedStyle(n).backgroundColor;
                        if (isLinkedInBlue(bg)) return true;
                    } catch(e){}
                    n = n.parentElement; hops++;
                }
                return false;
            }
            function scoreCandidate(b, text){
                var sc = 0;
                if (KW.test(text)) sc += 10;
                if (/^(next|submit|review|continue)( application| step| your application| applying)?$/i.test(text.trim())) sc += 40;
                var cls = ((b.className || '') + '').toString().toLowerCase();
                if (cls.indexOf('artdeco-button--primary') !== -1) sc += 30;
                if (cls.indexOf('primary') !== -1) sc += 10;
                // Color detection — LinkedIn blue is the most reliable signal
                // (CTAs are always blue, list radios are white/grey).
                if (bgChainIsBlue(b)) sc += 50;
                // Footer ancestor lookup.
                var n = b, hops = 0, inFooter = false;
                while (n && n !== document.body && hops < 8) {
                    var ncls = ((n.className || '') + '').toString().toLowerCase();
                    if (ncls.indexOf('footer') !== -1 || ncls.indexOf('actionbar') !== -1
                            || ncls.indexOf('action-bar') !== -1) {
                        inFooter = true; break;
                    }
                    if (n.tagName === 'FOOTER') { inFooter = true; break; }
                    n = n.parentElement; hops++;
                }
                if (inFooter) sc += 25;
                if ((b.tagName || '').toUpperCase() === 'BUTTON') sc += 5;
                // LinkedIn-specific data attributes (most trustworthy).
                if (b.hasAttribute && (b.hasAttribute('data-live-test-easy-apply-next-button')
                        || b.hasAttribute('data-live-test-easy-apply-review-button')
                        || b.hasAttribute('data-live-test-easy-apply-submit-button'))) {
                    sc += 100;
                }
                return sc;
            }
            var cands = deepQueryAll(scope, 'button, [role="button"], input[type="submit"], input[type="button"]');
            var best = null;
            var bestScore = -1;
            for (var i = 0; i < cands.length; i++) {
                var b = cands[i];
                try {
                    var s = getComputedStyle(b);
                    if (s.display === 'none' || s.visibility === 'hidden') continue;
                    if (parseFloat(s.opacity || '1') < 0.05) continue;
                    var r = b.getBoundingClientRect();
                    if (r.width < 20 || r.height < 10) continue;
                    if (ancestorBad(b)) continue;
                    var text = ((deepText(b) || '') + ' ' + (b.getAttribute('aria-label') || '') + ' ' + (b.value || '')).toLowerCase().trim();
                    if (!text) continue;
                    if (!KW.test(text)) continue;  // hard requirement
                    var sc = scoreCandidate(b, text);
                    if (sc > bestScore) {
                        bestScore = sc;
                        best = b;
                    }
                } catch(e) { continue; }
            }
            if (best) {
                try { best.scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}
                return best;
            }
            return null;
        """)
        if el is not None:
            return el
    except Exception:
        pass

    return _find_action_button_any_context(
        driver,
        _SUBMIT_SELECTORS + _REVIEW_SELECTORS + _NEXT_SELECTORS,
        _SUBMIT_TEXTS + _REVIEW_TEXTS + _NEXT_TEXTS,
        include_disabled=False,
    )


_DEEP_EASY_APPLY_SURFACE_JS = r"""
    function visible(el){
        if (!el) return false;
        try {
            var s = getComputedStyle(el);
            if (s.display === 'none' || s.visibility === 'hidden') return false;
            if (parseFloat(s.opacity || '1') < 0.05) return false;
            var r = el.getBoundingClientRect();
            return r.width >= 8 && r.height >= 8;
        } catch(e) { return false; }
    }
    function deepText(root) {
        if (!root) return '';
        if (root.nodeType === 3) return root.textContent || '';
        var t = '';
        try {
            if (root.shadowRoot) t += deepText(root.shadowRoot);
            if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                var assigned = root.assignedElements ? root.assignedElements() : [];
                for (var a = 0; a < assigned.length; a++) t += deepText(assigned[a]);
            }
            for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
        } catch(e) {}
        return t;
    }
    function deepQueryAll(root, sel) {
        var out = [];
        if (!root) return out;
        try { out = out.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
        try {
            if (root.shadowRoot) {
                out = out.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                for (var i = 0; i < root.shadowRoot.children.length; i++)
                    out = out.concat(deepQueryAll(root.shadowRoot.children[i], sel));
            }
            if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                var assigned = root.assignedElements ? root.assignedElements() : [];
                for (var a = 0; a < assigned.length; a++)
                    out = out.concat(deepQueryAll(assigned[a], sel));
            }
            for (var j = 0; j < root.children.length; j++)
                out = out.concat(deepQueryAll(root.children[j], sel));
        } catch(e) {}
        return out;
    }
    function countVisible(root, sel) {
        return deepQueryAll(root, sel).filter(visible).length;
    }
    function actionButtons(root) {
        var btns = deepQueryAll(
            root,
            'button, [role="button"], input[type="submit"], input[type="button"], a[class*="button"]'
        );
        var n = 0;
        for (var i = 0; i < btns.length; i++) {
            if (!visible(btns[i])) continue;
            var t = (deepText(btns[i]) + ' ' + (btns[i].getAttribute('aria-label') || '') + ' ' +
                     (btns[i].value || '')).toLowerCase();
            if (t.indexOf('next') !== -1 || t.indexOf('continue') !== -1 ||
                    t.indexOf('review') !== -1 || t.indexOf('submit') !== -1 ||
                    t.indexOf('done') !== -1) n++;
        }
        return n;
    }
    function markerCount(text) {
        var markers = [
            'easy apply', 'apply to', 'contact info', 'mobile phone',
            'phone country code', 'email address', 'resume', 'cover letter',
            'review your application', 'submit application', 'next', 'continue'
        ];
        var n = 0;
        for (var i = 0; i < markers.length; i++) {
            if (text.indexOf(markers[i]) !== -1) n++;
        }
        return n;
    }
    function scoreCandidate(el, reason) {
        if (!el || !visible(el)) return null;
        var tag = (el.tagName || '').toLowerCase();
        if (tag === 'html' || tag === 'body') return null;
        var r = el.getBoundingClientRect();
        if (r.width < 180 || r.height < 100) return null;
        var cls = String(el.className || '').toLowerCase();
        var id = String(el.id || '').toLowerCase();
        var role = String(el.getAttribute('role') || '').toLowerCase();
        var ariaModal = String(el.getAttribute('aria-modal') || '').toLowerCase() === 'true';
        var aria = String(el.getAttribute('aria-label') || '').toLowerCase();
        var text = deepText(el).toLowerCase().replace(/\s+/g, ' ').trim();
        var markers = markerCount(text + ' ' + aria);
        var fields = countVisible(
            el,
            'input:not([type=hidden]), textarea, select, [role="combobox"], [role="textbox"], fieldset'
        );
        var uploads = countVisible(el, 'input[type=file], [id*="upload" i], [class*="upload" i]');
        var buttons = actionButtons(el);
        var shell = 0;
        if (cls.indexOf('jobs-easy-apply') !== -1) shell += 90;
        if (cls.indexOf('artdeco-modal') !== -1) shell += 85;
        if (cls.indexOf('modal') !== -1 || cls.indexOf('dialog') !== -1) shell += 35;
        if (id === 'root') shell += 12;
        if (role === 'dialog' || tag === 'dialog') shell += 85;
        if (ariaModal) shell += 85;
        if (aria.indexOf('easy apply') !== -1 || aria.indexOf('apply') !== -1) shell += 50;
        var area = (r.width * r.height) / Math.max(1, window.innerWidth * window.innerHeight);
        var cx = r.left + r.width / 2;
        var cy = r.top + r.height / 2;
        var dist = Math.abs(cx - window.innerWidth / 2) + Math.abs(cy - window.innerHeight / 2);
        var isPageRoot = tag === 'main' || tag === 'html' || tag === 'body';
        if (isPageRoot && shell < 80) return null;
        if (fields === 0 && uploads === 0 && buttons === 0 && markers < 2 && shell < 80) return null;
        if (id === 'root' && markers < 2 && fields < 2 && buttons < 1) return null;
        if (tag === 'main' && markers < 3 && fields < 2) return null;
        var score = shell + markers * 28 + fields * 12 + uploads * 18 + buttons * 22 - dist / 20;
        if (area > 0.10 && area < 1.20) score += 22;
        if (reason === 'elementsFromPoint') score += 18;
        var isDialog = (role === 'dialog' || tag === 'dialog' || ariaModal
            || cls.indexOf('artdeco-modal') !== -1
            || cls.indexOf('jobs-easy-apply') !== -1);
        return {
            el: el,
            score: score,
            tag: tag,
            id: id,
            cls: cls.substring(0, 60),
            reason: reason,
            markers: markers,
            fields: fields,
            uploads: uploads,
            buttons: buttons,
            area: area,
            isDialog: isDialog,
            box: [Math.round(r.width), Math.round(r.height)],
            text: text.substring(0, 120)
        };
    }
    function pushAncestors(list, el, reason) {
        var hops = 0;
        while (el && el !== document.body && el !== document.documentElement && hops < 14) {
            list.push({el: el, reason: reason});
            try {
                var rn = el.getRootNode ? el.getRootNode() : null;
                if (rn && rn instanceof ShadowRoot) el = rn.host;
                else el = el.parentElement;
            } catch(e) {
                el = el.parentElement;
            }
            hops++;
        }
    }
    var raw = [];
    var selectors = [
        'div.jobs-easy-apply-modal',
        'div.jobs-easy-apply-content',
        '[data-test-modal]',
        '[data-test-modal-id*="easy" i]',
        '[aria-label*="Easy Apply" i]',
        '[aria-label*="apply" i][role="dialog"]',
        'div.artdeco-modal[role="dialog"]',
        'artdeco-modal[role="dialog"]',
        '.artdeco-modal',
        '[aria-modal="true"]',
        '[role="dialog"]',
        'dialog[open]',
        'dialog',
        '[class*="easy-apply" i]',
        '[class*="modal" i]',
        '#root'
    ];
    for (var s = 0; s < selectors.length; s++) {
        try {
            var els = deepQueryAll(document, selectors[s]);
            for (var i = 0; i < els.length; i++) raw.push({el: els[i], reason: selectors[s]});
        } catch(e) {}
    }
    var pts = [
        [window.innerWidth / 2, window.innerHeight / 2],
        [window.innerWidth * 0.34, window.innerHeight / 2],
        [window.innerWidth * 0.66, window.innerHeight / 2],
        [window.innerWidth / 2, window.innerHeight * 0.35],
        [window.innerWidth / 2, window.innerHeight * 0.65],
        [window.innerWidth / 2, window.innerHeight * 0.78]
    ];
    for (var p = 0; p < pts.length; p++) {
        try {
            var stack = document.elementsFromPoint(pts[p][0], pts[p][1]) || [];
            for (var e = 0; e < Math.min(stack.length, 10); e++) {
                pushAncestors(raw, stack[e], 'elementsFromPoint');
            }
        } catch(e) {}
    }
    var seen = new Set(), best = null, bestDialog = null;
    for (var rI = 0; rI < raw.length; rI++) {
        var el = raw[rI].el;
        if (!el || seen.has(el)) continue;
        seen.add(el);
        var scored = scoreCandidate(el, raw[rI].reason);
        if (!scored) continue;
        if (!best || scored.score > best.score) best = scored;
        if (scored.isDialog && (!bestDialog || scored.score > bestDialog.score))
            bestDialog = scored;
    }
    // Prefer a true dialog over a page-sized container. #root always
    // outscores the inner modal (its field/button counts are a superset),
    // which pinned the scope to the WHOLE PAGE and poisoned every
    // scope-dependent check (modal text, picker scan, upload signals).
    // Only keep #root/main when no dialog-like candidate qualifies
    // (LinkedIn's full-page /apply/ variant has no dialog).
    if (best && bestDialog && bestDialog.el !== best.el
            && (best.id === 'root' || best.tag === 'main' || best.area > 0.92)
            && bestDialog.score >= 55) {
        best = bestDialog;
    }
    if (best && best.score >= 55) {
        window.__easy_apply_scope_el = best.el;
        try { best.el.scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}
        return {
            ok: true,
            tag: best.tag,
            id: best.id,
            cls: best.cls,
            reason: best.reason,
            score: Math.round(best.score),
            markers: best.markers,
            fields: best.fields,
            uploads: best.uploads,
            buttons: best.buttons,
            box: best.box,
            text: best.text
        };
    }
    return {ok:false};
"""


def _probe_easy_apply_surface_deep(driver, log=print) -> bool:
    """Hybrid-bot style surface probe: shadow/slot text + visual topmost stack."""
    try:
        info = driver.execute_script(_DEEP_EASY_APPLY_SURFACE_JS) or {}
        if info.get("ok"):
            log(f"[unified-easy-apply] Deep modal surface: {info}")
            return True
    except Exception as exc:
        try:
            log(f"[unified-easy-apply] deep surface probe skipped: {exc}")
        except Exception:
            pass
    return False


def _focus_easy_apply_surface_by_structure(driver, timeout: float = 8.0,
                                           log=print) -> str:
    """Find and focus the real LinkedIn Easy Apply surface.

    LinkedIn's stable structure is not the obfuscated class names; it is:
      - an Easy Apply dialog/shell (`jobs-easy-apply-*`, `artdeco-modal`,
        `[aria-modal=true]`, `[role=dialog]`, or native `dialog`), OR
      - a large iframe whose body contains Easy Apply form markers,
      - form fields/uploads for default applicant details (phone/resume/etc.),
      - a modal footer/actionbar CTA for Next/Review/Submit/Continue.

    Returns "iframe" when Selenium is switched into the form iframe, "modal"
    when the parent document owns the modal, or "" on timeout. It deliberately
    rejects page-sized `main` containers, which caused stale false positives.
    """
    deadline = time.time() + max(0.0, timeout)
    _DOC_JS = r"""
        function visible(el){
            if (!el) return false;
            try {
                var s = getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden') return false;
                if (parseFloat(s.opacity || '1') < 0.05) return false;
                var r = el.getBoundingClientRect();
                return r.width >= 180 && r.height >= 120;
            } catch(e) { return false; }
        }
        function buttonish(el){
            try {
                var text = ((el.innerText || el.textContent || '') + ' ' +
                            (el.getAttribute('aria-label') || '') + ' ' +
                            (el.value || '')).toLowerCase();
                return text.indexOf('next') !== -1 ||
                       text.indexOf('continue') !== -1 ||
                       text.indexOf('review') !== -1 ||
                       text.indexOf('submit') !== -1 ||
                       text.indexOf('send application') !== -1;
            } catch(e) { return false; }
        }
        function score(el){
            if (!visible(el)) return -999999;
            var tag = (el.tagName || '').toLowerCase();
            var cls = String(el.className || '').toLowerCase();
            var role = (el.getAttribute('role') || '').toLowerCase();
            var ariaModal = (el.getAttribute('aria-modal') || '').toLowerCase() === 'true';
            var testId = ((el.getAttribute('data-test-modal-id') || '') + ' ' +
                          (el.getAttribute('data-test-modal') || '')).toLowerCase();
            var r = el.getBoundingClientRect();
            var viewportArea = Math.max(1, window.innerWidth * window.innerHeight);
            var areaRatio = (r.width * r.height) / viewportArea;

            var shell = 0;
            if (cls.indexOf('jobs-easy-apply') !== -1) shell += 120;
            if (cls.indexOf('artdeco-modal') !== -1) shell += 110;
            if (testId.indexOf('easy-apply') !== -1 || testId.indexOf('modal') !== -1) shell += 100;
            if (ariaModal) shell += 95;
            if (role === 'dialog' || tag === 'dialog') shell += 90;
            if (cls.indexOf('modal') !== -1 || cls.indexOf('dialog') !== -1) shell += 45;

            var text = '';
            try { text = (el.innerText || '').toLowerCase(); } catch(e) {}
            var marker = 0;
            ['easy apply','apply to','contact info','mobile phone','phone number',
             'resume','cover letter','review your application','submit application']
                .forEach(function(w){ if (text.indexOf(w) !== -1) marker += 24; });

            var fields = 0, uploads = 0, buttons = 0, footer = 0;
            try {
                fields = el.querySelectorAll(
                    'input:not([type=hidden]), textarea, select, [role="combobox"], fieldset'
                ).length;
                uploads = el.querySelectorAll('input[type=file], [id*="upload-resume"], [id*="upload-cover"]').length;
                var bs = el.querySelectorAll(
                    'button, [role="button"], input[type=submit], input[type=button], .artdeco-button--primary'
                );
                for (var i = 0; i < bs.length; i++) {
                    if (buttonish(bs[i])) buttons++;
                }
                footer = el.querySelectorAll(
                    '.jobs-easy-apply-footer, footer, .artdeco-modal__actionbar, [class*="footer"], [class*="actionbar"]'
                ).length;
            } catch(e) {}

            var isPageRoot = (tag === 'main' || tag === 'body' || tag === 'html');
            var pageSized = areaRatio > 1.15 || r.height > window.innerHeight * 1.7;
            if (isPageRoot && shell < 80) return -999999;
            if (pageSized && shell < 80) return -999999;
            if (fields === 0 && uploads === 0 && buttons === 0 && marker < 24) return -999999;

            var cx = r.left + r.width / 2;
            var cy = r.top + r.height / 2;
            var dist = Math.abs(cx - window.innerWidth / 2) + Math.abs(cy - window.innerHeight / 2);
            var score = shell + marker + fields * 8 + uploads * 16 + buttons * 20 + footer * 12 - dist / 18;
            if (areaRatio > 0.12 && areaRatio < 1.05) score += 25;
            return score;
        }
        var selectors = [
            'div.jobs-easy-apply-modal',
            'div.jobs-easy-apply-modal__content',
            '[data-test-modal-id*="easy-apply" i]',
            '[data-test-modal*="easy" i]',
            '[aria-label*="Easy Apply" i]',
            '[aria-label*="apply" i][role="dialog"]',
            '.artdeco-modal[role="dialog"]',
            '.artdeco-modal',
            '[aria-modal="true"]',
            '[role="dialog"]',
            'dialog[open]',
            'dialog',
            '[class*="easy-apply" i]',
            '[class*="modal" i]'
        ];
        var seen = new Set(), candidates = [];
        selectors.forEach(function(sel){
            try {
                document.querySelectorAll(sel).forEach(function(el){
                    if (!seen.has(el)) { seen.add(el); candidates.push(el); }
                });
            } catch(e) {}
        });
        var best = null, bestScore = -999999;
        candidates.forEach(function(el){
            var s = score(el);
            if (s > bestScore) { bestScore = s; best = el; }
        });
        if (best && bestScore > 45) {
            window.__easy_apply_scope_el = best;
            try { best.scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}
            var br = best.getBoundingClientRect();
            return {
                ok: true,
                tag: (best.tagName || '').toLowerCase(),
                score: Math.round(bestScore),
                box: [Math.round(br.width), Math.round(br.height)],
                text: (best.innerText || '').substring(0, 120).replace(/\s+/g, ' ')
            };
        }
        return {ok:false};
    """
    while time.time() < deadline:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        if _probe_easy_apply_surface_deep(driver, log=log):
            return "modal"
        try:
            info = driver.execute_script(_DOC_JS) or {}
            if info.get("ok"):
                log(f"[unified-easy-apply] Structured modal: {info}")
                return "modal"
        except Exception:
            pass

        try:
            frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
        except Exception:
            frames = []
        for idx, frame in enumerate(frames):
            try:
                if not frame.is_displayed():
                    continue
                size = frame.size or {}
                if size.get("width", 0) < 250 or size.get("height", 0) < 150:
                    continue
                driver.switch_to.default_content()
                driver.switch_to.frame(frame)
                if not _current_context_has_easy_apply_form(driver):
                    continue
                state = _detect_state_fast_any_context(driver)
                try:
                    driver.execute_script(
                        "window.__easy_apply_scope_el = document.body; "
                        "window.__easy_apply_in_iframe = true;")
                except Exception:
                    pass
                log(f"[unified-easy-apply] Structured iframe modal: index={idx} "
                    f"state={(state.value if state else 'form')}")
                return "iframe"
            except Exception:
                continue
        time.sleep(0.15)
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    return ""


def _get_progress(driver) -> Optional[int]:
    """Read LinkedIn's Easy Apply progress meter (0-100). None if not present.

    2026-06-09 ROOT-CAUSE FIX (user live log): the old version used
    `driver.find_element(By.CSS_SELECTOR, ...)` for two selectors. Selenium's
    `find_element` blocks for the driver's implicit-wait timeout when the
    element is missing — this driver has implicit_wait ≈ 6s, so EVERY missing
    progress meter cost 6s. With two selectors, a fully-missing meter cost
    12s. Multiplied by every `_wait_for_progress_change` loop iteration, this
    explains the 7+ seconds in NEXT/REVIEW waits that should have capped at
    1.2s, AND the 6.1s "initial _get_progress done" gap at run start.

    Now: ONE JS execute_script that returns the value (or null) in <5 ms.
    No implicit wait. No find_element. Same lookup, 1000× faster.
    """
    try:
        v = driver.execute_script(r"""
            var ps = arguments[0], rs = arguments[1];
            var p = document.querySelector(ps);
            if (p) {
                var v = p.getAttribute('value');
                if (v != null && /^\d+$/.test(String(v).trim())) {
                    return parseInt(v, 10);
                }
            }
            var r = document.querySelector(rs);
            if (r) {
                var al = (r.getAttribute('aria-label') || '').toLowerCase();
                var m = al.match(/(\d+)\s*percent/);
                if (m) return parseInt(m[1], 10);
            }
            return null;
        """, _PROGRESS_SEL, _PROGRESS_REGION_SEL)
        if v is None:
            return None
        return int(v)
    except Exception:
        return None


def _is_confirmation(driver) -> bool:
    """Detect the "application submitted" confirmation. Reads the modal/body
    text rather than the full `page_source` (faster on big LinkedIn pages)."""
    try:
        modal = _find_modal(driver)
        text = ((modal.text if modal else None) or driver.find_element(By.TAG_NAME, "body").text or "").lower()
    except Exception:
        try:
            text = (driver.page_source or "").lower()
        except Exception:
            return False
    return any(m in text for m in _CONFIRMATION_MARKERS)


_STATE_DETECT_JS = r"""
    // User 2026-06-08: detector runs in WHATEVER context the caller left the
    // driver in — Easy Apply increasingly renders the form (and even the
    // footer CTA) inside an iframe, and the Python caller does the iframe
    // handoff via Selenium switch_to.frame. The previous JS started with
    // `switch_to.default_content()` and walked iframes via `contentDocument`;
    // cross-origin / sandboxed iframes return null there, so the buttons
    // were never seen and state stuck on MODAL_NO_CTA for 30s.
    //
    // Detection is now SELECTOR-AGNOSTIC because LinkedIn's new layout ships
    // obfuscated class names (e.g. `_9bc1bf02 _8207cfba`) — class-based
    // probes break weekly. We rely on:
    //   1. confirmation text in the body (DONE)
    //   2. visible primary buttons identified by SDUI / data-attributes,
    //      role=button, or footer position, classified by VISIBLE TEXT
    //   3. presence of form fields + apply-related body text as the
    //      modal_no_cta signal (form is up but no CTA yet)
    var nextTexts = arguments[0].map(function(t){ return t.toLowerCase(); });
    var reviewTexts = arguments[1].map(function(t){ return t.toLowerCase(); });
    var submitTexts = arguments[2].map(function(t){ return t.toLowerCase(); });
    var confirmation = arguments[3].map(function(t){ return t.toLowerCase(); });

    function visible(el){
        if (!el) return false;
        try {
            var s = getComputedStyle(el);
            if (s.display === 'none' || s.visibility === 'hidden') return false;
            if (parseFloat(s.opacity || '1') < 0.05) return false;
            var r = el.getBoundingClientRect();
            return r.width >= 4 && r.height >= 4;
        } catch(e) { return false; }
    }
    function textOf(el){
        return (((el.innerText || el.textContent || '') + ' ' +
                 (el.getAttribute('aria-label') || '')) || '')
            .toLowerCase().replace(/\s+/g, ' ').trim();
    }
    function matchesAny(text, words){
        if (!text) return false;
        for (var i = 0; i < words.length; i++) {
            var w = words[i];
            if (text === w || text.indexOf(w) === 0 ||
                    (' ' + text + ' ').indexOf(' ' + w + ' ') !== -1) {
                return true;
            }
        }
        return false;
    }
    var bodyText = '';
    try { bodyText = (document.body && document.body.innerText || '').toLowerCase(); }
    catch(e) {}
    for (var c = 0; c < confirmation.length; c++) {
        if (bodyText.indexOf(confirmation[c]) !== -1) return 'done';
    }
    // Apply-context check (markers OR form fields OR dialog/aria-modal).
    var hasMarker =
        bodyText.indexOf('apply to') !== -1 ||
        bodyText.indexOf('contact info') !== -1 ||
        bodyText.indexOf('mobile phone') !== -1 ||
        bodyText.indexOf('easy apply') !== -1 ||
        bodyText.indexOf('review your application') !== -1 ||
        bodyText.indexOf('submit application') !== -1 ||
        bodyText.indexOf('resume') !== -1;
    var hasFields = false;
    try {
        hasFields = !!document.querySelector(
            'input, textarea, select, [role="combobox"], fieldset'
        );
    } catch(e) {}
    var hasDialog = false;
    try {
        var dialogs = document.querySelectorAll(
            '[role="dialog"], [aria-modal="true"], [class*="easy-apply"], '
            + '[class*="modal"], artdeco-modal'
        );
        for (var i = 0; i < dialogs.length; i++) {
            if (visible(dialogs[i])) { hasDialog = true; break; }
        }
    } catch(e) {}
    var inEasyApply = hasDialog || (hasMarker && hasFields);
    if (!inEasyApply) return '';

    // Collect every plausible CTA: data-attributes first (most stable), then
    // semantic roles, then the entire button universe. The visible-text
    // matching is what classifies them.
    var hookSels = [
        'button[data-live-test-easy-apply-submit-button]',
        'button[data-live-test-easy-apply-review-button]',
        'button[data-live-test-easy-apply-next-button]',
        'button[data-easy-apply-next-button]',
        'button[aria-label*="Submit" i]',
        'button[aria-label*="Review" i]',
        'button[aria-label*="Continue to next" i]',
        'button[aria-label*="Continue" i]',
        'button[aria-label*="Next" i]',
        '.jobs-easy-apply-footer button.artdeco-button--primary',
        'footer button.artdeco-button--primary',
        'button.artdeco-button--primary',
        '[class*="footer"] button',
        'button, [role="button"], input[type="submit"], input[type="button"]'
    ];
    var seen = new Set();
    var candidates = [];
    for (var s = 0; s < hookSels.length; s++) {
        try {
            var hit = document.querySelectorAll(hookSels[s]);
            for (var h = 0; h < hit.length; h++) {
                var el = hit[h];
                if (seen.has(el)) continue;
                seen.add(el);
                candidates.push(el);
            }
        } catch(e) {}
    }
    var sawNext = false;
    for (var i = 0; i < candidates.length; i++) {
        var b = candidates[i];
        if (!visible(b)) continue;
        var t = textOf(b);
        if (matchesAny(t, submitTexts)) return 'submit';
        if (matchesAny(t, reviewTexts)) return 'review';
        if (matchesAny(t, nextTexts)) sawNext = true;
    }
    if (sawNext) return 'next';
    return 'modal';
"""


def _run_state_js(driver) -> Optional[str]:
    """Run `_STATE_DETECT_JS` in the CURRENT browsing context. Returns the
    state slug string (or '' / None). Does NOT switch contexts."""
    try:
        value = driver.execute_script(
            _STATE_DETECT_JS,
            list(_NEXT_TEXTS), list(_REVIEW_TEXTS), list(_SUBMIT_TEXTS),
            list(_CONFIRMATION_MARKERS))
        return str(value or "").strip().lower() or None
    except Exception:
        return None


_STATE_BY_SLUG = {
    "done": State.DONE,
    "submit": State.SUBMIT,
    "review": State.REVIEW,
    "next": State.NEXT,
    "modal": State.MODAL_NO_CTA,
}

_DECISIVE_SLUGS = ("done", "submit", "review", "next")


def _detect_state_fast_any_context(driver) -> Optional[State]:
    """Single-pass state scan that PRESERVES the current Selenium context
    (the iframe handoff in `run_easy_apply` is sticky — don't undo it).

    When `driver.__easy_apply_locked` is set (by run_unified_easy_apply),
    ONLY checks the current context — never switches to default_content.
    This prevents escaping the Easy Apply iframe into the main LinkedIn page.
    
    Normal path (no lock): walks current → parent → iframes.
    """
    # When locked in the Easy Apply iframe, only check current context.
    if getattr(driver, '__easy_apply_locked', False):
        slug = _run_state_js(driver)
        return _STATE_BY_SLUG.get(slug) if slug in _DECISIVE_SLUGS else None

    # 1. Current context first.
    slug = _run_state_js(driver)
    if slug in _DECISIVE_SLUGS:
        return _STATE_BY_SLUG.get(slug)
    best_modal_context = None
    if slug == "modal":
        best_modal_context = "current"

    # 2. Parent doc.
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    slug = _run_state_js(driver)
    if slug in _DECISIVE_SLUGS:
        return _STATE_BY_SLUG.get(slug)
    if slug == "modal" and best_modal_context is None:
        best_modal_context = "parent"

    # 3. Walk iframes via Selenium.
    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    except Exception:
        frames = []
    decisive_frame = None
    for idx, frame in enumerate(frames):
        try:
            if not frame.is_displayed():
                continue
            sz = frame.size or {}
            if sz.get("width", 0) < 250 or sz.get("height", 0) < 150:
                continue
            driver.switch_to.default_content()
            driver.switch_to.frame(frame)
        except Exception:
            try: driver.switch_to.default_content()
            except Exception: pass
            continue
        slug = _run_state_js(driver)
        if slug in _DECISIVE_SLUGS:
            decisive_frame = idx
            return _STATE_BY_SLUG.get(slug)
        if slug == "modal" and best_modal_context is None:
            best_modal_context = ("iframe", idx)
        try:
            driver.switch_to.default_content()
        except Exception:
            pass

    if best_modal_context == "current":
        return State.MODAL_NO_CTA
    if isinstance(best_modal_context, tuple) and best_modal_context[0] == "iframe":
        try:
            driver.switch_to.default_content()
            driver.switch_to.frame(frames[best_modal_context[1]])
        except Exception:
            pass
        return State.MODAL_NO_CTA
    if best_modal_context == "parent":
        return State.MODAL_NO_CTA
    return None


def _detect_state(driver) -> State:
    """State precedence (LukasBures): confirmation > submit > review > next.

    Each button-state uses `_find_action_button(..., include_disabled=True)` —
    so a DISABLED Next button (LinkedIn disables it until required fields are
    filled) still drives the state machine. The driver fills fields, the
    button un-disables next loop, and the click-path (which uses
    include_disabled=False) then clicks it. Without this, the 2026-05-29
    Exituity run bailed at outside_modal even though the Next button was
    sitting right there, disabled."""
    fast_state = _detect_state_fast_any_context(driver)
    if fast_state is not None:
        return fast_state
    if _is_confirmation(driver):
        return State.DONE
    if _find_action_button_any_context(driver, _SUBMIT_SELECTORS, _SUBMIT_TEXTS, include_disabled=True) is not None:
        return State.SUBMIT
    if _find_action_button_any_context(driver, _REVIEW_SELECTORS, _REVIEW_TEXTS, include_disabled=True) is not None:
        return State.REVIEW
    if _find_action_button_any_context(driver, _NEXT_SELECTORS, _NEXT_TEXTS, include_disabled=True) is not None:
        return State.NEXT
    if _find_modal(driver) is not None:
        return State.MODAL_NO_CTA
    return State.OUTSIDE_MODAL


def _wait_for_modal_settled(driver, *, idle_ms: int = 200,
                             max_ms: int = 2000, log=None) -> str:
    """Block until the Easy Apply modal DOM has been idle for `idle_ms`
    milliseconds (no childList / subtree / attribute / characterData
    mutations), or until `max_ms` elapses.

    User 2026-06-09: "add a mechanism to detect settlement of modal and
    then immediately proceed to next web action". Beats a fixed sleep —
    on a fast LinkedIn page the modal settles in ~50ms, on a slow one
    it can take 800-1500ms. Fixed `time.sleep(1.0)` was both too long
    (most pages) and too short (some).

    Uses `execute_async_script` so the JS runs an actual MutationObserver
    in the page and signals completion via the Selenium callback.

    Returns:
      "settled" — DOM was idle for `idle_ms` ms.
      "timeout" — `max_ms` elapsed before idle was observed.
    """
    prev_timeout = None
    try:
        try:
            prev_timeout = float(driver.timeouts.script)
        except Exception:
            prev_timeout = None
        driver.set_script_timeout(max(2.0, max_ms / 1000.0 + 1.0))
        result = driver.execute_async_script(r"""
            var idleMs = arguments[0];
            var maxMs = arguments[1];
            var done = arguments[arguments.length - 1];
            var scope = window.__easy_apply_scope_el || document.body || document.documentElement;
            if (!scope) { done('timeout'); return; }
            var start = Date.now();
            var last = start;
            var observer = new MutationObserver(function() {
                last = Date.now();
            });
            try {
                observer.observe(scope, {
                    childList: true,
                    subtree: true,
                    attributes: true,
                    characterData: true,
                });
            } catch(e) {
                done('timeout');
                return;
            }
            function tick(){
                var now = Date.now();
                if (now - last >= idleMs) {
                    try { observer.disconnect(); } catch(e){}
                    done('settled');
                    return;
                }
                if (now - start >= maxMs) {
                    try { observer.disconnect(); } catch(e){}
                    done('timeout');
                    return;
                }
                setTimeout(tick, Math.max(20, idleMs / 4));
            }
            setTimeout(tick, idleMs);
        """, idle_ms, max_ms)
        return str(result or "timeout")
    except Exception as _exc:
        if log:
            log(f"  [easy-apply] modal-settle wait raised: {_exc}")
        return "error"
    finally:
        if prev_timeout is not None:
            try:
                driver.set_script_timeout(prev_timeout)
            except Exception:
                pass


def _reset_easy_apply_scroll_to_top(driver, log=None) -> bool:
    """Start each Easy Apply loop from the top of the current modal step."""
    try:
        moved = bool(driver.execute_script(r"""
            var scope = window.__easy_apply_scope_el || document.body || document.documentElement;
            var moved = false;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 4 && r.height >= 4;
                } catch(e) { return false; }
            }
            function maybeTop(el){
                if (!el || !visible(el)) return;
                try {
                    if (el.scrollTop && el.scrollTop > 0) {
                        el.scrollTop = 0;
                        moved = true;
                    }
                } catch(e) {}
            }
            maybeTop(scope);
            var candidates = [];
            try {
                candidates = candidates.concat(Array.from(scope.querySelectorAll(
                    'form, main, section, dialog, [role="dialog"], [aria-modal="true"], ' +
                    '[class*="scroll" i], [class*="content" i], [class*="modal" i]'
                )).slice(0, 60));
            } catch(e) {}
            try {
                var anchors = Array.from(scope.querySelectorAll(
                    'input, textarea, select, fieldset, button, [role="button"]'
                )).slice(0, 12);
                anchors.forEach(function(a){
                    var p = a;
                    for (var hop = 0; hop < 8 && p; hop++, p = p.parentElement) {
                        candidates.push(p);
                    }
                });
            } catch(e) {}
            for (var i = 0; i < candidates.length; i++) {
                try {
                    var el = candidates[i];
                    var s = getComputedStyle(el);
                    var oy = (s.overflowY || '').toLowerCase();
                    if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay')
                            && el.scrollHeight > el.clientHeight + 4) {
                        maybeTop(el);
                    }
                } catch(e) {}
            }
            // Robustness pass (2026-06-10): LinkedIn's new dialog UI uses
            // obfuscated class names that don't match the heuristic selectors
            // above, so the modal stayed mid-scrolled ("scroll-up not
            // working"). First nudge the topmost control into view (helps find
            // the real container), THEN force every scrolled scrollable in the
            // scope subtree to absolute scrollTop=0 — done LAST so any offset
            // scrollIntoView leaves (heading margins) is zeroed out.
            try {
                var firstCtl = scope.querySelector(
                    'input:not([type=hidden]), textarea, select, fieldset, ' +
                    'legend, h1, h2, h3, [role="radio"], [role="checkbox"]');
                if (firstCtl && firstCtl.scrollIntoView) {
                    firstCtl.scrollIntoView({block:'start', behavior:'instant'});
                }
            } catch(e) {}
            try {
                if (window.scrollY > 0) {
                    window.scrollTo(0, 0);
                    moved = true;
                }
            } catch(e) {}
            try {
                var tw = document.createTreeWalker(
                    scope, NodeFilter.SHOW_ELEMENT, {
                        acceptNode: function(n) {
                            try {
                                if (n.scrollTop > 0
                                        && n.scrollHeight > n.clientHeight + 4) {
                                    return NodeFilter.FILTER_ACCEPT;
                                }
                            } catch(e) {}
                            return NodeFilter.FILTER_SKIP;
                        }
                    });
                var scanned = 0, n;
                while ((n = tw.nextNode()) && scanned++ < 450) {
                    try {
                        n.scrollTop = 0;
                        moved = true;
                    } catch(e) {}
                }
            } catch(e) {}
            return moved;
        """))
        if moved and log:
            log("  [easy-apply] reset modal/page scroll to top for new loop")
        return moved
    except Exception as exc:
        if log:
            log(f"  [easy-apply] scroll-top reset skipped: {exc}")
        return False


def _safe_click(driver, el: WebElement) -> bool:
    """Scroll + click. Tries Selenium native first, then JS-dispatch fallback."""
    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center', behavior:'instant'});", el)
    except Exception:
        pass
    time.sleep(0.06)
    try:
        el.click()
        return True
    except Exception:
        pass
    try:
        driver.execute_script("arguments[0].click();", el)
        return True
    except Exception:
        return False


def _easy_apply_step_signature(driver) -> str:
    """Compact visible modal signature used to detect step changes quickly.

    LinkedIn often keeps the same `Next` text and omits a progress value, so
    Contact info -> Resume looked like "no transition" even though the page
    advanced. This signature watches step markers, visible PDF names, fields,
    and upload/CTA text instead.
    """
    try:
        data = driver.execute_script(r"""
            var scope = window.__easy_apply_scope_el || document.body || document;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 4 && r.height >= 4;
                } catch(e) { return false; }
            }
            function deepText(root) {
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    if (root.shadowRoot) t += deepText(root.shadowRoot);
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++) t += deepText(assigned[a]);
                    }
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e) {}
                return t;
            }
            function deepQueryAll(root, sel) {
                var out = [];
                if (!root) return out;
                try { out = out.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                try {
                    if (root.shadowRoot) {
                        out = out.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                        for (var i = 0; i < root.shadowRoot.children.length; i++)
                            out = out.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                    }
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++)
                            out = out.concat(deepQueryAll(assigned[a], sel));
                    }
                    for (var j = 0; j < root.children.length; j++)
                        out = out.concat(deepQueryAll(root.children[j], sel));
                } catch(e) {}
                return out;
            }
            // FAST PATH (2026-06-10): this signature is computed on EVERY
            // 50ms poll inside _wait_for_progress_change — the recursive
            // deep walk made each poll cost 100-500ms. Native innerText +
            // plain querySelectorAll first; deep walk only when the cheap
            // pass sees nothing (shadow-DOM variants).
            var text = '';
            try { text = (scope.innerText || '').toLowerCase().replace(/\s+/g, ' ').trim(); } catch(e) {}
            var queryAll = function(root, sel) {
                try { return Array.from(root.querySelectorAll(sel)); }
                catch(e) { return []; }
            };
            if (!text || text.length < 20) {
                text = deepText(scope).toLowerCase().replace(/\s+/g, ' ').trim();
                queryAll = deepQueryAll;
            }
            var markers = [
                'contact info', 'resume', 'cover letter', 'additional information',
                'additional questions', 'work authorization', 'home address',
                'screening question', 'review your application',
                'submit application', 'application was sent'
            ].filter(function(m){ return text.indexOf(m) !== -1; });
            var pdfs = [];
            var m, re = /[a-z0-9_ .()\-]+\.pdf/ig;
            while ((m = re.exec(text)) && pdfs.length < 8) pdfs.push(m[0].slice(-90));
            var fields = queryAll(
                scope,
                'input:not([type=hidden]), textarea, select, [role="combobox"], [role="textbox"], fieldset'
            ).filter(visible).length;
            var files = queryAll(scope, 'input[type=file]').length;
            var buttons = queryAll(
                scope, 'button, [role="button"], input[type=submit], input[type=button]'
            ).filter(visible).map(function(b){
                return ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || ''))
                    .toLowerCase().replace(/\s+/g, ' ').trim().slice(0, 60);
            }).filter(function(t){
                return t.indexOf('next') !== -1 || t.indexOf('continue') !== -1 ||
                       t.indexOf('review') !== -1 || t.indexOf('submit') !== -1 ||
                       t.indexOf('upload') !== -1 || t.indexOf('show') !== -1;
            }).slice(0, 10);
            var progress = '';
            try {
                var p = document.querySelector('progress');
                if (p) progress = String(p.value || '') + '/' + String(p.max || '');
            } catch(e) {}
            return JSON.stringify({
                markers: markers,
                pdfs: pdfs,
                fields: fields,
                files: files,
                buttons: buttons,
                progress: progress
            });
        """)
        return str(data or "")
    except Exception:
        return ""


def _wait_for_progress_change(driver, previous: Optional[int],
                              timeout_s: float = 8.0,
                              previous_state: Optional[State] = None,
                              previous_signature: str = "") -> Optional[int]:
    """Block until `_get_progress` differs from `previous`, OR confirmation text
    appears. Returns the new progress (which may still equal `previous` if the
    form has no progress meter — many short Easy Apply flows skip it)."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        cur = _get_progress(driver)
        if previous is None and cur is not None:
            return cur
        if cur is not None and cur != previous:
            return cur
        if _is_confirmation(driver):
            return cur
        if previous_signature:
            try:
                sig = _easy_apply_step_signature(driver)
                if sig and sig != previous_signature:
                    return cur
            except Exception:
                pass
        try:
            cur_state = _detect_state_fast_any_context(driver)
            if previous_state is not None and cur_state is not None and cur_state != previous_state:
                return cur
        except Exception:
            pass
        try:
            if _has_validation_errors(driver):
                return cur
        except Exception:
            pass
        # Tighter poll — 80ms → 50ms. The next action fires within one tick
        # of the page settling. (User 2026-06-09: "as soon as web action is
        # completed immediately start next one".)
        time.sleep(0.05)
    return _get_progress(driver)


# ──────────────────────────────────────────────────────────────────────────
# Answer resolution from applicant.json
# ──────────────────────────────────────────────────────────────────────────

# Maps form-label keywords → applicant.json answer slugs.
_QUESTION_TO_ANSWER_KEY = {
    # ── Work authorization (always YES — user IS authorized to work) ──
    # User 2026-06-09: "for authorization I am allowed to work and I require
    # visa sponsorship". Live-log TikTok run showed 2 missed required
    # CHECKs that SOM had to rescue — likely "legally eligible to work" and
    # "will require sponsorship" — wording variants below now catch both.
    "authorized to work in": "authorized_to_work_in_us",
    "legally authorized": "authorized_to_work_in_us",
    "legally eligible": "authorized_to_work_in_us",
    "right to work": "authorized_to_work_in_us",
    "legal right to work": "authorized_to_work_in_us",
    "eligible to work": "authorized_to_work_in_us",
    "permitted to work": "authorized_to_work_in_us",
    "allowed to work": "authorized_to_work_in_us",
    "work permit": "authorized_to_work_in_us",
    "lawfully": "authorized_to_work_in_us",
    # ── Visa sponsorship (always YES — user requires sponsorship) ──
    "sponsorship": "will_now_or_future_require_visa_sponsorship",
    "require sponsor": "will_now_or_future_require_visa_sponsorship",
    "need sponsorship": "will_now_or_future_require_visa_sponsorship",
    "visa sponsorship": "will_now_or_future_require_visa_sponsorship",
    "visa support": "will_now_or_future_require_visa_sponsorship",
    "support a visa": "will_now_or_future_require_visa_sponsorship",
    "now or in the future": "will_now_or_future_require_visa_sponsorship",
    "future require": "will_now_or_future_require_visa_sponsorship",
    "h1b": "will_now_or_future_require_visa_sponsorship",
    "h-1b": "will_now_or_future_require_visa_sponsorship",
    "visa status": "current_visa_status",
    "visa": "current_visa_status",
    "cpt": "need_cpt_for_internship",
    "off-campus": "eligible_for_off_campus_internship",
    "off campus": "eligible_for_off_campus_internship",
    "available immediately": "available_for_full_time_immediately",
    "full-time immediately": "available_for_full_time_immediately",
    "full time immediately": "available_for_full_time_immediately",
    "start date": "earliest_full_time_start",
    "when can you start": "earliest_full_time_start",
    "degree level": "degree_level",
    "graduation": "graduation_date",
    "security clearance": "security_clearance",
    "clearance": "security_clearance",
    "us person": "us_person",
    "u.s. person": "us_person",
    "citizenship": "citizenship_country",
    "country of citizenship": "citizenship_country",
}

# Maps form-label keywords → applicant.profile keys (for text inputs).
_PROFILE_FIELD_KEYWORDS = {
    "first name": "first_name", "first": "first_name",
    "last name": "last_name", "last": "last_name",
    "full name": "name", "name": "name",
    "email": "email", "e-mail": "email",
    "phone": "phone", "telephone": "phone", "mobile": "phone", "cell": "phone",
    "city": "city", "town": "city",
    "state": "state", "province": "state", "region": "state",
    "zip": "zip_code", "postal": "zip_code",
    "country": "country",
    "linkedin": "linkedin_url",
    "github": "github_url",
    "portfolio": "portfolio_url", "website": "portfolio_url",
    "university": "current_university", "college": "current_university", "school": "current_university",
    "degree": "current_degree", "major": "current_degree",
    "gpa": "gpa", "grade point": "gpa",
    "address": "address_line_1", "street": "address_line_1",
    "location": "current_location",
    # Date of birth — sites ask in several phrasings (TELUS Digital: "Please
    # provide your Date of birth. Use the format: MM/DD/YYYY"). Without these
    # keywords the per-field path can't resolve the DOB label and Gemini said
    # STUCK because PROFILE_FACTS didn't surface DOB either (user 2026-06-01).
    "date of birth": "date_of_birth", "dob": "date_of_birth",
    "birth date": "date_of_birth", "birthdate": "date_of_birth",
    "date of bir": "date_of_birth",  # tolerate truncated labels
}


def _resolve_section(applicant, name: str) -> dict:
    """Resolve a section ('profile' or 'answers') from any of:
       • ApplicantStore (method: `applicant.profile()` returns a dict)
       • dict-with-attribute (`applicant.profile` is a dict)
       • plain dict (`applicant['profile']`)
    Returns {} on any failure so callers can `.get(...)` safely."""
    if applicant is None:
        return {}
    attr = getattr(applicant, name, None)
    if callable(attr):
        try:
            v = attr()
            if isinstance(v, dict):
                return v
        except Exception:
            pass
    elif isinstance(attr, dict):
        return attr
    if isinstance(applicant, dict):
        v = applicant.get(name, {})
        if isinstance(v, dict):
            return v
    return {}


def _profile_lookup(applicant, key: str) -> str:
    """Read a value from applicant.json:profile."""
    profile = _resolve_section(applicant, "profile")
    if not profile:
        return ""
    v = profile.get(key, "")
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x) for x in v if str(x).strip())
    return str(v).strip() if v else ""


def _answer_lookup(applicant, slug: str) -> str:
    """Read a pre-canned answer from applicant.json:answers."""
    answers = _resolve_section(applicant, "answers")
    if not answers:
        return ""
    v = answers.get(slug, "")
    return str(v).strip() if v else ""


def _profile_answer_lookup(applicant, key: str) -> str:
    """Read a deterministic answer from applicant.json:profile."""
    profile = _resolve_section(applicant, "profile")
    if not profile:
        return ""
    v = profile.get(key, "")
    return str(v).strip() if v else ""


def _norm_option_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _option_matches_answer(option_text: str, answer: str) -> bool:
    """Return True when a radio/select option matches an intended answer.

    Avoid substring traps such as answer='male' matching option='Female'.
    Allows word-boundary matches for longer profile values like 'Asian'
    matching 'Asian (Not Hispanic or Latino)'.
    """
    opt = _norm_option_text(option_text)
    ans = _norm_option_text(answer)
    if not opt or not ans:
        return False
    if opt == ans:
        return True
    if ans in {"yes", "no", "male", "female", "m", "f"}:
        return False
    if ans.startswith("prefer not"):
        return opt.startswith("prefer not") or "prefer not" in opt
    words = re.findall(r"[a-z0-9]+", ans)
    if not words:
        return False
    phrase = r"\b" + r"\s+".join(re.escape(w) for w in words) + r"\b"
    return bool(re.search(phrase, opt))


def _infer_demographic_key(question: str,
                           options: list[str] | None = None) -> str:
    """Infer the applicant.json demographic key from label text or options."""
    q = _norm_option_text(question)
    opts = [_norm_option_text(o) for o in (options or []) if str(o).strip()]
    opt_blob = " ".join(opts)
    hay = f"{q} {opt_blob}".strip()
    if not hay:
        return ""
    if (
        "disability" in hay or "disabled" in hay
        or "reasonable accommodation" in hay
    ):
        return "disability_status"
    if (
        "veteran" in hay or "military" in hay or "armed forces" in hay
        or "protected status" in hay
    ):
        return "veteran_status"
    race_terms = (
        "race", "ethnic", "hispanic", "latino", "latina", "latinx",
        "asian", "black", "african american", "white", "american indian",
        "alaska native", "native hawaiian", "pacific islander",
        "two or more races",
    )
    if any(t in hay for t in race_terms):
        return "race_ethnicity"
    has_male = any(re.search(r"\bmale\b", o) for o in opts)
    has_female = any(re.search(r"\bfemale\b", o) for o in opts)
    if "gender" in hay or re.search(r"\bsex\b", hay) or (has_male and has_female):
        return "gender"
    return ""


def _canonical_demographic_label(question: str,
                                 options: list[str] | None = None) -> str:
    """Return a usable EEO label when LinkedIn exposes only option text."""
    raw = (question or "").replace("*", "").strip()
    key = _infer_demographic_key(raw, options)
    if not key:
        return raw
    q = _norm_option_text(raw)
    opt_blob = _norm_option_text(" ".join(options or []))
    option_only = bool(opt_blob and (q == opt_blob or (
        len(q) <= len(opt_blob) + 10 and all(
            _norm_option_text(o) in q for o in (options or []) if o))))
    if not raw or option_only:
        return {
            "gender": "Gender",
            "race_ethnicity": "Race/Ethnicity",
            "veteran_status": "Veteran Status",
            "disability_status": "Disability Status",
        }.get(key, raw)
    return raw


def _yes_no_option(options: list[str], yes: bool) -> str:
    wanted = _YES_TOKENS if yes else _NO_TOKENS
    for opt in options:
        n = _norm_option_text(opt)
        if n in wanted or (yes and n.startswith("yes")) or (
                not yes and n.startswith("no")):
            return opt
    return "Yes" if yes else "No"


def _prefer_option(options: list[str], predicates: list[Callable[[str], bool]],
                   avoid: list[Callable[[str], bool]] | None = None) -> str:
    avoid = avoid or []
    for pred in predicates:
        for opt in options:
            n = _norm_option_text(opt)
            if any(a(n) for a in avoid):
                continue
            if pred(n):
                return opt
    return ""


def _demographic_option_for_answer(key: str, answer: str, question: str,
                                   options: list[str]) -> str:
    ans = _norm_option_text(answer)
    q = _norm_option_text(question)
    if not key or not ans:
        return ""
    if not options:
        return answer
    yes_no = all(_norm_option_text(o) in (_YES_TOKENS | _NO_TOKENS)
                 or _norm_option_text(o).startswith(("yes", "no"))
                 for o in options if _norm_option_text(o))
    if key == "gender":
        if re.search(r"\bmale\b", ans) and "female" not in ans:
            return _prefer_option(options, [
                lambda n: n == "male" or n.startswith("male "),
                lambda n: re.search(r"\bmale\b", n) is not None
                and "female" not in n,
            ])
        if re.search(r"\bfemale\b", ans):
            return _prefer_option(options, [
                lambda n: n == "female" or n.startswith("female "),
                lambda n: re.search(r"\bfemale\b", n) is not None,
            ])
    if key == "race_ethnicity":
        is_hispanic = bool(re.search(r"\b(hispanic|latino|latina|latinx)\b", ans))
        if yes_no and ("hispanic" in q or "latino" in q):
            return _yes_no_option(options, is_hispanic)
        race_map = [
            ("asian", [lambda n: re.search(r"\basian\b", n) is not None]),
            ("white", [lambda n: re.search(r"\bwhite\b", n) is not None]),
            ("black", [lambda n: "black" in n or "african american" in n]),
            ("american indian", [lambda n: "american indian" in n or "alaska native" in n]),
            ("native hawaiian", [lambda n: "native hawaiian" in n or "pacific islander" in n]),
            ("two or more", [lambda n: "two or more" in n or "multiracial" in n]),
        ]
        for token, preds in race_map:
            if token in ans:
                picked = _prefer_option(options, preds)
                if picked:
                    return picked
        if is_hispanic:
            picked = _prefer_option(options, [
                lambda n: "hispanic" in n or "latino" in n,
            ])
            if picked:
                return picked
    if key == "veteran_status":
        negative = ans in _NO_TOKENS or ans.startswith("no")
        avoid = [lambda n: "wish" in n or "prefer not" in n or "decline" in n]
        if negative:
            picked = _prefer_option(options, [
                lambda n: "not a protected veteran" in n,
                lambda n: "not a veteran" in n,
                lambda n: "i am not" in n and "veteran" in n,
                lambda n: n == "no" or n.startswith("no "),
            ], avoid=avoid)
            if picked:
                return picked
            return _yes_no_option(options, False) if yes_no else ""
        picked = _prefer_option(options, [
            lambda n: "protected veteran" in n and "not" not in n,
            lambda n: "veteran" in n and "not" not in n,
            lambda n: n == "yes" or n.startswith("yes "),
        ], avoid=avoid)
        if picked:
            return picked
    if key == "disability_status":
        negative = ans in _NO_TOKENS or ans.startswith("no")
        avoid = [lambda n: "wish" in n or "prefer not" in n or "decline" in n]
        if negative:
            picked = _prefer_option(options, [
                lambda n: "do not have" in n and "disability" in n,
                lambda n: "don't have" in n and "disability" in n,
                lambda n: "do not have a disability" in n,
                lambda n: n == "no" or n.startswith("no "),
            ], avoid=avoid)
            if picked:
                return picked
            return _yes_no_option(options, False) if yes_no else ""
        picked = _prefer_option(options, [
            lambda n: "have a disability" in n and "do not" not in n,
            lambda n: n == "yes" or n.startswith("yes "),
        ], avoid=avoid)
        if picked:
            return picked
    for opt in options:
        if _option_matches_answer(opt, answer):
            return opt
    return ""


def _radio_label_for(group: WebElement, radio: WebElement) -> str:
    rid = (radio.get_attribute("id") or "").strip()
    if rid:
        try:
            lab = group.find_element(By.CSS_SELECTOR, f"label[for='{rid}']")
            label_text = (lab.text or "").strip()
            if label_text:
                return label_text
        except Exception:
            pass
    try:
        wrap = radio.find_element(By.XPATH, "ancestor::label[1]")
        label_text = (wrap.text or "").strip()
        if label_text:
            return label_text
    except Exception:
        pass
    return (radio.get_attribute("value") or "").strip()


def _profile_demographic_answer(question: str, applicant,
                                options: list[str] | None = None) -> str:
    """Resolve EEO/demographic questions from applicant.json, not Gemini."""
    q = _norm_option_text(question)
    options = options or []
    if not q and not options:
        return ""
    key = _infer_demographic_key(question, options)
    if not key:
        return ""
    ans = _profile_answer_lookup(applicant, key)
    # If the page asks a yes/no ethnicity sub-question, answer from the
    # applicant's race/ethnicity value instead of guessing from the option list.
    yes_no_options = bool(options) and all(
        _norm_option_text(o) in (_YES_TOKENS | _NO_TOKENS)
        or _norm_option_text(o).startswith(("yes", "no"))
        for o in options if _norm_option_text(o))
    if key == "race_ethnicity" and yes_no_options and (
            "hispanic" in q or "latino" in q) and ans:
        yes = bool(re.search(r"\b(hispanic|latino|latina|latinx)\b",
                             ans.lower()))
        return _yes_no_option(options, yes) if options else ("Yes" if yes else "No")
    # DECLINE-FIRST (user policy 2026-06-12: "choose 'better not to say'; if
    # not available then choose the correct/truthful one"). For the voluntary
    # self-id section, when the option list offers a decline choice, pick it —
    # but NEVER for a plain Yes/No question (e.g. "are you Hispanic? Yes/No"
    # has no decline option, so this won't fire there). Truthful answer is the
    # fallback below when no decline option exists.
    if options and not yes_no_options:
        for opt in options:
            n = _norm_option_text(opt)
            if ("prefer not" in n or "decline" in n or "wish not" in n
                    or "dont wish" in n or "do not wish" in n
                    or "not to answer" in n or "not to say" in n
                    or "not to disclose" in n or "rather not" in n
                    or "dont want to" in n or "do not want to" in n):
                return opt
    if ans:
        picked = _demographic_option_for_answer(key, ans, question, options)
        if picked:
            return picked
        if not options:
            return ans
    for opt in options:
        if "prefer not" in _norm_option_text(opt):
            return opt
    return ""


def _education_completion_answer(question: str, applicant) -> str:
    """Answer 'have you completed/hold X degree?' questions deterministically."""
    q = (question or "").lower()
    if not any(w in q for w in (
            "completed", "complete", "hold", "have", "obtained", "earned",
            "degree", "diploma", "education")):
        return ""
    levels = [
        ("high_school", ("high school", "highschool", "secondary",
                         "ged", "diploma")),
        ("associate", ("associate", "associates", "associate's")),
        ("bachelor", ("bachelor", "bachelors", "bachelor's", "b.s.", "b.a.",
                      "b.e.", "b.tech", "btech", "undergraduate",
                      "bachelor of", "baccalaureate")),
        ("master", ("master", "masters", "master's", "m.s.", "m.a.",
                    "m.tech", "mtech", "mba", "master of", "graduate degree",
                    "postgraduate", "post graduate", "post-graduate")),
        # PhD: include the FULL degree names LinkedIn uses verbatim — the
        # live "Have you completed: Doctor of Philosophy?" screen matched
        # NONE of phd/ph.d/doctorate/doctoral, so the deterministic answer
        # was empty and SOM's wrong "Yes" stood (user 2026-06-10).
        ("phd", ("phd", "ph.d", "ph d", "doctorate", "doctoral",
                 "doctor of philosophy", "doctor of", "d.phil", "dphil",
                 "post doctoral", "postdoctoral")),
    ]
    # Break on the FIRST (shallowest) matching level. Levels are ordered
    # high_school→phd; only the relevant aliases match a given phrasing, and
    # break-on-first avoids substring collisions (e.g. "undergraduate degree"
    # contains "graduate degree" which is a master alias — bachelor must win).
    asked_idx = -1
    for idx, (_canon, aliases) in enumerate(levels):
        if any(a in q for a in aliases):
            asked_idx = idx
            break
    if asked_idx < 0:
        return ""

    profile = _resolve_section(applicant, "profile")
    resume_summary = _resolve_section(applicant, "resume_summary")
    completed = {
        str(x).strip().lower()
        for x in (resume_summary.get("education_levels") or [])
        if str(x).strip()
    }
    cur_level = str(
        profile.get("degree_level")
        or resume_summary.get("current_degree_level")
        or resume_summary.get("degree_level")
        or ""
    ).strip().lower()
    cur_degree = str(
        profile.get("current_degree")
        or resume_summary.get("current_degree")
        or resume_summary.get("degree")
        or ""
    ).strip().lower()
    cur_idx = -1
    for idx, (canon, aliases) in enumerate(levels):
        if cur_level == canon or cur_level in aliases:
            cur_idx = idx
            break
    if cur_idx < 0:
        for idx, (canon, aliases) in enumerate(levels):
            if canon in cur_degree or any(a in cur_degree for a in aliases):
                cur_idx = idx
                break

    canon, aliases = levels[asked_idx]
    if asked_idx == cur_idx:
        return "No"
    if canon == "high_school" and cur_idx >= 1:
        return "Yes"
    # Current in-progress degree is not completed, but lower prerequisite
    # degrees are completed for this profile path (Master's => Bachelor's).
    if cur_idx >= 0 and asked_idx < cur_idx:
        return "Yes"
    if canon in completed or any(a in completed for a in aliases):
        return "Yes"
    return "No"


def _student_status_answer(question: str, applicant) -> str:
    """Answer current-student / recent-grad eligibility questions.

    These are profile facts, not Gemini judgment calls. The user's profile is
    a current Master's path, so questions such as "Are you currently a
    Master's student..." must resolve to Yes and should never be overwritten by
    SOM/Gemini.
    """
    q = (question or "").lower()
    if not q:
        return ""
    studentish = any(k in q for k in (
        "student", "recent graduate", "recent grad", "graduating",
        "final year", "last year", "senior year", "graduating year",
        "graduation year", "currently in your final", "in your last year",
        "within the next 12 months", "within 12 months", "currently enrolled",
        "currently pursuing", "expected to graduate", "anticipated graduation",
        "about to graduate", "soon to graduate",
    ))
    if not studentish:
        return ""

    profile = _resolve_section(applicant, "profile")
    resume_summary = _resolve_section(applicant, "resume_summary")
    cur_level = str(
        profile.get("degree_level")
        or resume_summary.get("current_degree_level")
        or resume_summary.get("degree_level")
        or ""
    ).strip().lower()
    cur_degree = str(
        profile.get("current_degree")
        or resume_summary.get("current_degree")
        or resume_summary.get("degree")
        or ""
    ).strip().lower()
    cur_school = str(
        profile.get("current_university")
        or profile.get("university")
        or resume_summary.get("current_university")
        or ""
    ).strip().lower()
    grad_year = str(
        profile.get("graduation_year")
        or resume_summary.get("graduation_year")
        or ""
    ).strip()

    is_current_master = (
        "master" in cur_level or "master" in cur_degree
        or re.search(r"\bm\.?\s*s\.?\b", cur_degree) is not None
        or re.search(r"\bms\b", cur_degree) is not None
    )
    is_current_student = bool(cur_school) and (
        is_current_master
        or "student" in str(profile.get("status", "")).lower()
        or "pursu" in cur_degree
    )

    if "master" in q or "graduate" in q:
        if is_current_master or is_current_student:
            return "Yes"
    if "undergraduate" in q or "final year" in q or "graduating" in q:
        if is_current_student:
            return "Yes"
    if "within the next 12 months" in q and is_current_student:
        return "Yes"
    # "Are you in your last/final/senior year?" — a current enrolled student
    # on a degree path is in their final year of THAT degree. Not gated on
    # the words "graduat"/"student" (the question above asks neither). User
    # 2026-06-11: "if asked are you in your last year say yes".
    _last_year_phrasings = (
        "last year", "final year", "senior year", "in your last",
        "in your final", "currently in your final",
    )
    if any(p in q for p in _last_year_phrasings) and is_current_student:
        return "Yes"
    # Graduation-year fallback: any near-future grad year + a student/grad/
    # last-year question resolves Yes even when current_university is sparse.
    if grad_year and re.search(r"\b20(2[5-9]|3[0-9])\b", grad_year):
        if any(k in q for k in (
                "graduat", "student", "last year", "final year",
                "senior year", "enrolled", "pursuing")):
            return "Yes"
    return ""


def _answer_for_question(question: str, applicant) -> str:
    """Look up the best answer for a free-text/radio question against
    applicant.json. Falls back to empty string when no rule matches —
    the caller can then ask Gemini via `_ask_gemini_for_answer`.

    Resolution order (highest to lowest priority):
      1. _QUESTION_TO_ANSWER_KEY map → applicant.json:answers
      2. easy_apply_qa_bank (persistent fuzzy-match Q&A store, seeded
         from applicant.json + auto-extends every triage / Gemini answer)
      3. years_of_experience deriver ("How many years of X?" → computed
         from resume_summary.total_experience_years + skills)
      Returns "" if all 3 layers miss; caller then asks Gemini.
    """
    if not question:
        return ""
    q = question.lower()
    _wa_kw = ("authorized to work", "legally authorized", "right to work",
              "eligible to work", "work authorization", "permitted to work",
              "allowed to work", "lawfully")
    if any(k in q for k in _wa_kw):
        return "Yes"
    _sponsor_kw = ("require sponsorship", "need sponsorship",
                   "require visa", "visa sponsorship", "visa support",
                   "now or in the future", "future require",
                   "h-1b", "h1b", "sponsorship for employment")
    if any(k in q for k in _sponsor_kw):
        return "Yes"
    if any(k in q for k in (
            "onsite", "on-site", "on site", "in-person", "in person",
            "work on site", "office setting", "office environment")):
        if any(k in q for k in (
                "comfortable", "willing", "able", "open to", "available",
                "work", "setting")):
            return "Yes"
    if any(k in q for k in ("relocat", "commut")):
        if any(k in q for k in (
                "comfortable", "willing", "able", "open to", "available")):
            return "Yes"
    student_answer = _student_status_answer(question, applicant)
    if student_answer:
        return student_answer
    edu_answer = _education_completion_answer(question, applicant)
    if edu_answer:
        return edu_answer
    for kw, slug in _QUESTION_TO_ANSWER_KEY.items():
        if kw in q:
            ans = _answer_lookup(applicant, slug)
            if ans:
                return ans
    # Layer 2: persistent Q&A bank (fuzzy lookup with anchor keywords).
    # The bank is seeded once per session by run_easy_apply via
    # bootstrap_from_applicant(); subsequent hits return cached answers
    # without any Gemini round-trip — the single biggest reliability lift
    # for Easy Apply.
    try:
        import easy_apply_qa_bank as _qab
        ans = _qab.lookup(question)
        if ans:
            return ans
    except Exception:
        pass
    # Layer 3: YoE deriver ("How many years of X?" → integer string).
    try:
        import years_of_experience as _yoe
        # Resolve applicant down to a plain dict the YoE module expects.
        _ap = applicant
        if hasattr(applicant, "data"):
            _ap = getattr(applicant, "data") or {}
        elif hasattr(applicant, "as_dict"):
            try:
                _ap = applicant.as_dict()
            except Exception:
                _ap = {}
        ans = _yoe.maybe_answer(question, _ap)
        if ans is not None and ans != "":
            return ans
    except Exception:
        pass
    return ""


# ── Gemini fallback for questions applicant.json doesn't answer ──────────
# User 2026-05-29: "for answer whose answer isn't in applicant.json, you need
# to ask Gemini and write." Each unknown question is asked ONCE per session
# (cached) so we don't pay the latency twice for the same field on revisits.
_GEMINI_ANSWER_CACHE: dict[str, str] = {}


# ── Manus-style agent context (user 2026-06-10) ──────────────────────────
# Techniques adopted from the Manus agent (Butterfly Effect → Meta) per its
# published context-engineering lessons and architecture writeups:
#   1. APPEND-ONLY EVENT STREAM — every action + observation for THIS job,
#      successes AND failures ("keep the wrong stuff in"): seeing a failed
#      action and its error makes the model stop repeating it. The stream
#      survives the deterministic ↔ SOM ping-pong, screenshot-QA passes,
#      and Gemini tab reloads (it lives here, not in the chat).
#   2. RECITATION — a todo.md-style PLAN STATE block is rebuilt every call
#      and appended near the END of each Gemini prompt, pushing the global
#      goal into the model's recent-attention window so long multi-step
#      applications don't drift ("lost in the middle").
#   3. REPEATED-FAILURE BREAKER — an action that failed 3+ times is called
#      out with an explicit do-not-retry instruction (Manus: diagnose →
#      retry alternative → escalate, never loop the same move).
_EA_EVENT_LOG: list[dict] = []
_EA_EVENT_CAP = 120
_EA_EVENT_JOB: str = ""


def _ea_reset_events() -> None:
    _EA_EVENT_LOG.clear()


def ea_begin_job(jid) -> None:
    """Reset the event stream when a NEW job starts. run_easy_apply re-enters
    several times per job (deterministic ↔ SOM ping-pong), and the whole point
    of the stream is surviving those re-entries — so reset is keyed by jid."""
    global _EA_EVENT_JOB
    if str(jid) != _EA_EVENT_JOB:
        _ea_reset_events()
        _EA_EVENT_JOB = str(jid)
        ea_event("job", f"Easy Apply started jid={jid}")
    else:
        ea_event("job", "deterministic driver re-entered (ping-pong)")


def ea_event(kind: str, detail: str, ok: bool = True) -> None:
    """Append one action/observation to the per-job event stream."""
    try:
        _EA_EVENT_LOG.append({
            "t": time.time(),
            "kind": str(kind)[:32],
            "detail": str(detail)[:200],
            "ok": bool(ok),
        })
        if len(_EA_EVENT_LOG) > _EA_EVENT_CAP:
            del _EA_EVENT_LOG[:len(_EA_EVENT_LOG) - _EA_EVENT_CAP]
    except Exception:
        pass


def _ea_repeated_failures(min_fails: int = 3) -> list[str]:
    """Signatures of actions that failed `min_fails`+ times this job."""
    counts: dict[str, int] = {}
    for ev in _EA_EVENT_LOG:
        if ev.get("ok"):
            continue
        sig = f"{ev.get('kind')}: {ev.get('detail')}"[:120]
        counts[sig] = counts.get(sig, 0) + 1
    return [s for s, c in counts.items() if c >= min_fails]


def ea_recitation_block(driver=None, max_events: int = 12) -> str:
    """Manus-style recitation: live plan state + recent event stream.

    Appended near the END of every Gemini prompt for this job (screenshot-QA,
    batched warm, SOM). `driver` is optional — when given, the current page /
    step is derived from the live modal text; without it the event stream
    alone is recited (the SOM prompt builder has no driver handle)."""
    lines = [
        "=== APPLICATION PLAN STATE (recitation — re-read before answering) ===",
        "GOAL: complete and SUBMIT this LinkedIn Easy Apply application.",
    ]
    where = ""
    if driver is not None:
        try:
            txt = _visible_modal_text(driver) or ""
            m_pages = re.search(r"(\d+)\s*/\s*(\d+)\s*pages?", txt)
            m_pct = re.search(r"(\d+)\s*percent complete", txt)
            cur = ""
            for marker, name in (
                    ("contact info", "Contact info"),
                    ("home address", "Home address"),
                    ("resume", "Resume / documents"),
                    ("work authorization", "Work authorization"),
                    ("additional questions", "Screening questions"),
                    ("voluntary self", "Voluntary self-identification"),
                    ("review your application", "Review"),
            ):
                if marker in txt:
                    cur = name  # keep the LAST hit — Review outranks earlier markers
            if m_pages:
                where = f"page {m_pages.group(1)} of {m_pages.group(2)}"
            if m_pct:
                where += f" ({m_pct.group(1)}% complete)" if where else \
                    f"{m_pct.group(1)}% complete"
            if cur:
                where += f" — current step: {cur}" if where else \
                    f"current step: {cur}"
        except Exception:
            pass
    lines.append(f"WHERE WE ARE: {where or 'step unknown'}")
    lines.append(
        "PLAN: answer every required field on THIS page from the sources "
        "above -> local code clicks Next -> repeat until Review -> Submit.")
    evs = _EA_EVENT_LOG[-max_events:]
    if evs:
        lines.append(
            "RECENT ACTIONS this application (oldest first; FAILED entries "
            "are real outcomes — do not repeat them verbatim):")
        for ev in evs:
            mark = "ok" if ev.get("ok") else "FAILED"
            lines.append(f"  [{mark}] {ev.get('kind')}: {ev.get('detail')}")
    repeats = _ea_repeated_failures()
    if repeats:
        lines.append(
            "DO NOT RETRY (failed 3+ times — choose a DIFFERENT approach, "
            "a different field, or SKIP):")
        for s in repeats:
            lines.append(f"  - {s}")
    return "\n".join(lines)


def _gemini_prompt_for_question(question: str, kind: str,
                                applicant, options: list[str] | None = None) -> str:
    """Build the Gemini prompt for an unknown form question. Includes a short
    profile context so Gemini's answer is consistent with applicant.json.

    2026-06-07 update: now uses question_shape.py to classify the answer
    shape (yesno / numeric / date / text_short / text_long / choice) and
    requests a JSON-structured reply with an explicit constraint clause.
    Structured outputs materially reduce LLM hallucination — single biggest
    accuracy win for the answer pipeline."""
    facts: list[str] = []
    for key in ("name", "first_name", "last_name", "email", "phone",
                "current_university", "current_degree", "degree_level",
                "graduation_month", "graduation_year", "gpa",
                "visa_status", "citizenship"):
        v = _profile_lookup(applicant, key)
        if v:
            facts.append(f"  - {key}: {v}")
    fact_block = "\n".join(facts) if facts else "  (no profile facts available)"
    # Classify question shape and build the constraint clause.
    shape = ""
    constraint = ""
    try:
        import question_shape as _qs
        shape = _qs.classify(label=question, kind=kind, options=options)
        constraint = _qs.constraint_clause(shape, options)
    except Exception:
        pass
    lines = [
        "You are answering ONE LinkedIn Easy Apply form question for me.",
        f"Question: {question.strip()}",
        f"Field kind: {kind}",
    ]
    if shape:
        lines.append(f"Answer shape: {shape}")
    if options:
        lines.append("Allowed options (pick ONE, return its exact text):")
        for opt in options[:30]:
            lines.append(f"  - {opt}")
    lines += [
        "",
        "Applicant facts (use only these, don't invent):",
        fact_block,
        "",
        "SELECTION-OPTIMIZING RULE:",
        "  - Answer truthfully from applicant facts, but when the applicant is flexible, choose the answer that maximizes selection chances.",
        "  - For onsite / on-site / in-person / office-setting work comfort or availability, answer Yes.",
        "",
        "EDUCATION COMPLETION HARD RULE:",
        "  - Applicant HAS completed Bachelor's Degree / B.Tech: answer Yes.",
        "  - Applicant is currently pursuing Master's: answer No to completed Master's.",
        "  - Applicant has NOT completed PhD: answer No.",
        "  - A current Master's student HAS completed Bachelor's; never answer No for Bachelor's completion.",
        "",
        "CURRENT STUDENT STATUS HARD RULE:",
        "  - Applicant is currently a Master's student; answer Yes to questions asking whether they are a current Master's student, recent graduate, final-year undergraduate, or graduating soon.",
        "  - Never answer No to current-student eligibility questions when applicant facts show current Master's enrollment.",
        "",
    ]
    if constraint:
        lines.append(f"CONSTRAINT: {constraint}")
        lines.append("")
    # Structured JSON output — reduces hallucination + makes the response
    # machine-checkable. Schema:
    #   { "answer": str, "confidence": "high"|"medium"|"low" }
    lines += [
        "Reply with VALID JSON matching this schema EXACTLY:",
        '  {"answer": "<the answer value>", "confidence": "high|medium|low"}',
        "",
        "No preamble, no markdown, no backticks. JUST the JSON object on a single line.",
        "If the applicant facts genuinely don't support an answer, reply:",
        '  {"answer": "SKIP", "confidence": "low"}',
    ]
    return "\n".join(lines)


def _parse_gemini_json(reply: str) -> tuple[str, str, str]:
    """Parse a Gemini JSON reply. Returns (answer, confidence, error_reason)
    where error_reason is non-empty only when parsing failed.

    Handles common LLM-output deviations from strict JSON:
      - ```json / ``` markdown fences
      - Leading prose before the object
      - Unescaped newlines in the answer string (Gemini sometimes returns
        multi-line text answers without \\n escapes; strict JSON rejects
        them but the user-facing answer is salvageable)
      - null / non-string answer values (rejected; not stringified)
    """
    if not reply:
        return ("", "", "empty reply")
    s = str(reply).strip()
    # Strip ```json fences / ``` fences.
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```\s*$", "", s).strip()
    # If Gemini added preamble before the JSON, extract the first { ... }.
    if not s.startswith("{"):
        m = re.search(r"\{[^{}]*\}", s, re.DOTALL)
        if m:
            s = m.group(0)
    parsed_ok = False
    data: dict = {}
    try:
        import json as _json
        data = _json.loads(s)
        parsed_ok = True
    except Exception as exc:
        # Fallback 1: unescaped newlines in the answer field. Gemini
        # sometimes returns {"answer": "line1\nline2", ...} with raw
        # newlines, which strict JSON rejects. Try regex-extracting the
        # answer + confidence directly.
        m_ans = re.search(
            r'"answer"\s*:\s*"((?:[^"\\]|\\.)*)"',
            s, re.DOTALL)
        m_conf = re.search(
            r'"confidence"\s*:\s*"([a-zA-Z]+)"', s)
        if m_ans:
            raw_ans = m_ans.group(1)
            # Re-interpret common JSON escapes.
            raw_ans = (raw_ans.replace("\\n", "\n").replace("\\t", "\t")
                        .replace('\\"', '"').replace("\\\\", "\\"))
            data = {"answer": raw_ans}
            if m_conf:
                data["confidence"] = m_conf.group(1)
            parsed_ok = True
        else:
            return ("", "", f"JSON parse failed: {exc}")
    if not parsed_ok or not isinstance(data, dict):
        return ("", "", "reply not a JSON object")
    # Strict typing on answer — reject null, arrays, objects.
    raw_ans = data.get("answer")
    if raw_ans is None:
        return ("", "", "answer is null")
    if not isinstance(raw_ans, str):
        return ("", "", f"answer not a string (got {type(raw_ans).__name__})")
    ans = raw_ans.strip()
    # Empty / whitespace-only answer MUST be flagged so the caller's
    # retry-with-feedback path engages instead of silently treating it
    # as a SKIP. Bug found in audit round 3 (2026-06-07): the previous
    # code returned (ans='', conf='high', err='') here, which the
    # caller can't distinguish from a parse failure.
    if not ans:
        return ("", "", "answer is empty / whitespace-only")
    conf = str(data.get("confidence", "")).strip().lower() or "medium"
    if conf not in ("high", "medium", "low"):
        conf = "medium"
    return (ans, conf, "")


def _ask_gemini_for_answer(gemini_ask: Optional[Callable], question: str, kind: str,
                           applicant, options: list[str] | None = None,
                           log=print) -> str:
    """Ask Gemini for an answer to an unknown question with a JSON-structured
    output prompt + one parse-fail retry + shape validation. Returns "" on
    any failure / skip / missing gemini_ask. Caches per `(kind, question)` so
    we don't pay the latency for the same field twice in a session.

    2026-06-07: now does structured-output prompting (single biggest LLM
    accuracy lever per the research), with shape-constrained validation
    against question_shape, and one retry with the validation error fed
    back. Only answers that PASS validation are cached + saved to the bank."""
    if not gemini_ask or not question:
        return ""
    cache_key = f"{kind}::{question.strip().lower()}"
    if cache_key in _GEMINI_ANSWER_CACHE:
        return _GEMINI_ANSWER_CACHE[cache_key]
    # Pre-classify the answer shape so we can validate Gemini's reply.
    try:
        import question_shape as _qs
        shape = _qs.classify(label=question, kind=kind, options=options)
    except Exception:
        shape = ""
    prompt = _gemini_prompt_for_question(question, kind, applicant, options)
    attempt = 0
    answer = ""
    confidence = "medium"
    while attempt < 2:
        attempt += 1
        try:
            reply = gemini_ask(prompt) or ""
        except Exception as exc:
            log(f"  [easy-apply] gemini ask failed (attempt {attempt}): {exc}")
            break
        ans, conf, perr = _parse_gemini_json(reply)
        if perr:
            log(f"  [easy-apply] gemini reply parse failed: {perr}; "
                f"raw={reply[:80]!r}")
            # Retry once with the parse error in the prompt.
            if attempt < 2:
                prompt = (prompt
                           + f"\n\nNOTE: your previous reply could not be "
                           f"parsed as JSON ({perr}). Output ONLY the JSON "
                           f"object on a single line, no markdown.")
                continue
            break
        if ans.upper() == "SKIP" or not ans:
            break
        # Shape validation.
        if shape:
            try:
                ok, reason = _qs.validate(ans, shape, options)
            except Exception:
                ok, reason = True, ""
            if not ok and attempt < 2:
                log(f"  [easy-apply] gemini answer failed {shape} validation: {reason}")
                prompt = (prompt
                           + f"\n\nNOTE: your previous answer {ans!r} was "
                           f"rejected: {reason}. Reply again with a "
                           f"correctly-shaped answer.")
                continue
            # Normalize (Y/n → Yes, YYYY-MM-DD → MM/DD/YYYY, etc.).
            try:
                ans = _qs.normalize(ans, shape)
            except Exception:
                pass
        answer = ans
        confidence = conf
        break
    if not answer:
        _GEMINI_ANSWER_CACHE[cache_key] = ""
        return ""
    # One-line cap.
    answer = answer.split("\n")[0][:200].strip()
    # ── Low-confidence Telegram bridge ────────────────────────────────
    # When Gemini admits its confidence is "low" AND the question looks
    # sensitive (visa, salary, custom essay), ping Telegram for a 30s
    # round-trip. The user either confirms ("ok") or overrides; on
    # timeout / disabled / no reply, we proceed with Gemini's guess
    # (low confidence is still better than blocking the apply).
    if confidence == "low":
        try:
            import telegram_hitl as _tg
            # Only bridge sensitive topics — don't spam phone for every
            # field. Keywords are deliberately broad: visa/sponsor/salary
            # /relocation/citizenship/custom-essay.
            _sensitive_keywords = (
                "sponsor", "visa", "citizen", "authoriz",
                "salary", "compensation", "rate", "wage", "expectation",
                "relocat", "describe", "tell us", "why",
                "cover letter", "personal statement", "explain", "share",
            )
            qlow = (question or "").lower()
            if (_tg._enabled() and any(k in qlow for k in _sensitive_keywords)):
                log(f"  [telegram] low-confidence Gemini answer on sensitive "
                    f"field {question[:60]!r}; bridging to phone...")
                _reply = _tg.request_confidence_check(
                    question=question, guess=answer)
                if _reply == "":
                    # User confirmed Gemini's guess.
                    log(f"  [telegram] user confirmed guess {answer[:40]!r}")
                    confidence = "medium"  # promote so we cache to bank
                elif _reply:
                    # User overrode with a corrected value.
                    log(f"  [telegram] user override: {_reply[:60]!r}")
                    answer = _reply.split("\n")[0][:200].strip()
                    confidence = "high"  # human-verified, definitely cache
        except Exception as _texc:
            log(f"  [telegram] confidence bridge error (proceeding): {_texc}")
    _GEMINI_ANSWER_CACHE[cache_key] = answer
    log(f"  [easy-apply] gemini answered [{question[:50]!r}] <- "
        f"{answer[:50]!r} (confidence={confidence})")
    # Persist to the QA bank — only HIGH/MEDIUM confidence is cached
    # across runs. Low-confidence answers stay in the per-session cache
    # only, so a guess on one job doesn't pollute future jobs.
    if confidence in ("high", "medium"):
        try:
            import easy_apply_qa_bank as _qab
            _qab.record(question, answer, source=f"gemini-{confidence}")
        except Exception:
            pass
    return answer


def _ask_gemini_via_som(driver, gemini_ask_with_ss: Optional[Callable],
                         question: str, kind: str, applicant,
                         options: list[str] | None = None,
                         log=print) -> str:
    """SOM-via-Gemini per-field answer path.

    User 2026-06-09: when a field's answer isn't in applicant.json / QA bank,
    skip the text-only Gemini-with-SKIP-confidence path and instead annotate
    the Easy Apply modal with SOM numbered boxes, screenshot it, and ask
    Gemini-with-image. The SKIP escape hatch is removed from the prompt —
    Gemini sees the actual question + options visually and must return a
    real answer.

    Falls back through to "" only when SOM annotation / screenshot / Gemini
    call hard-fails. Caches in `_GEMINI_ANSWER_CACHE` so the same field
    doesn't pay the screenshot cost twice in one session.
    """
    if not gemini_ask_with_ss or not question or driver is None:
        return ""
    cache_key = f"{kind}::{question.strip().lower()}"
    if cache_key in _GEMINI_ANSWER_CACHE:
        return _GEMINI_ANSWER_CACHE[cache_key]
    try:
        png_b64_direct = _modal_screenshot_b64(driver)
    except Exception as exc:
        log(f"  [easy-apply] modal screenshot failed for Gemini answer: {exc}")
        png_b64_direct = ""
    if png_b64_direct:
        try:
            modal_text_direct = _visible_modal_text(driver) or ""
        except Exception:
            modal_text_direct = ""
        facts: list[str] = []
        for key in ("name", "first_name", "last_name", "email", "phone",
                    "current_university", "current_degree", "degree_level",
                    "graduation_month", "graduation_year", "gpa",
                    "visa_status", "citizenship", "languages"):
            v = _profile_lookup(applicant, key)
            if v:
                facts.append(f"  - {key}: {v}")
        fact_block = "\n".join(facts) if facts else "  (no profile facts)"
        lines = [
            "You are answering ONE LinkedIn Easy Apply field from the scoped modal screenshot.",
            "There are NO visible SOM ids or numbered boxes. Do not refer to ids.",
            "Use the field label, allowed options, modal visible text, applicant facts, and tailored context.",
            "",
            f"Field kind: {kind}",
            f"Field label: {question}",
        ]
        if options:
            lines.append("Allowed options (pick ONE, return exact option text):")
            for opt in options[:30]:
                lines.append(f"  - {opt}")
        lines += [
            "",
            "Modal visible text:",
            modal_text_direct[:3000],
            "",
            "Applicant facts:",
            fact_block,
            "",
            "Hard rules:",
            "  - Bachelor/B.Tech completed = Yes.",
            "  - Master's completed = No because Master's is currently in progress.",
            "  - PhD completed = No.",
            "  - Current Master's student / recent graduate / final-year or graduating-soon eligibility = Yes.",
            "  - Onsite / on-site / in-person / office-setting comfort = Yes.",
            "",
            "Reply with VALID JSON on one line exactly:",
            '  {"answer": "<answer>"}',
        ]
        try:
            reply = gemini_ask_with_ss("\n".join(lines), png_b64_direct) or ""
            ans, _conf, perr = _parse_gemini_json(reply)
            if perr:
                raw = (reply or "").strip().strip('"').strip("'").strip()
                raw = raw.split("\n")[0]
                ans = raw if raw and len(raw) <= 200 else ""
            if ans and ans.upper() != "SKIP":
                ans = ans.split("\n")[0][:200].strip()
                _GEMINI_ANSWER_CACHE[cache_key] = ans
                log(f"  [easy-apply] modal-screenshot Gemini answered "
                    f"[{question[:50]!r}] <- {ans[:50]!r}")
                try:
                    import easy_apply_qa_bank as _qab
                    _qab.record(question, ans, source="gemini-modal-screenshot")
                except Exception:
                    pass
                return ans
        except Exception as exc:
            log(f"  [easy-apply] modal-screenshot Gemini ask failed: {exc}")
    # PLAIN modal screenshot — NO SOM annotation (user 2026-06-12: "SOM
    # doesn't work on the Easy Apply modal labeling; coordinates are more
    # reliable, SOM misses fields/buttons"). Gemini reads the question and
    # option labels straight off the pixels; the answer comes back as text
    # and the deterministic code applies it to the field itself.
    png_b64 = ""
    try:
        png_b64 = _modal_screenshot_b64(driver)
    except Exception as exc:
        log(f"  [easy-apply] modal screenshot failed ({exc})")
        png_b64 = ""
    if not png_b64:
        log(f"  [easy-apply] no screenshot available for screenshot-Gemini "
            f"ask on {question[:50]!r}; skipping")
        return ""
    # Build applicant facts for the prompt (same fact set the text-only
    # path used — keeps Gemini grounded in profile data, not visual cues).
    facts: list[str] = []
    for key in ("name", "first_name", "last_name", "email", "phone",
                "current_university", "current_degree", "degree_level",
                "graduation_month", "graduation_year", "gpa",
                "visa_status", "citizenship", "languages"):
        v = _profile_lookup(applicant, key)
        if v:
            facts.append(f"  - {key}: {v}")
    fact_block = "\n".join(facts) if facts else "  (no profile facts)"
    lines = [
        "You are answering ONE unanswered REQUIRED field on a LinkedIn Easy "
        "Apply modal. The attached screenshot shows the modal — use it to "
        "read the exact question wording and option labels.",
        "",
        f"Field kind: {kind}",
        f"Field label: {question}",
    ]
    if options:
        lines.append("Allowed options (pick ONE, return its exact text):")
        for opt in options[:30]:
            lines.append(f"  - {opt}")
    lines += [
        "",
        "Applicant facts (use only these, never invent):",
        fact_block,
        "",
        "SELECTION-OPTIMIZING RULE:",
        "  - Answer truthfully from applicant facts, but when the applicant is flexible, choose the answer that maximizes selection chances.",
        "  - For onsite / on-site / in-person / office-setting work comfort or availability, answer Yes.",
        "",
        "EDUCATION COMPLETION HARD RULE:",
        "  - Applicant HAS completed Bachelor's Degree / B.Tech: answer Yes.",
        "  - Applicant is currently pursuing Master's: answer No to completed Master's.",
        "  - Applicant has NOT completed PhD: answer No.",
        "  - A current Master's student HAS completed Bachelor's; never answer No for Bachelor's completion.",
        "",
        "CURRENT STUDENT STATUS HARD RULE:",
        "  - Applicant is currently a Master's student; answer Yes to questions asking whether they are a current Master's student, recent graduate, final-year undergraduate, or graduating soon.",
        "  - Never answer No to current-student eligibility questions when applicant facts show current Master's enrollment.",
        "",
        "Reply with VALID JSON on a SINGLE LINE matching this schema EXACTLY:",
        '  {"answer": "<the answer value>"}',
        "",
        "Rules:",
        "  - For Yes/No fields reply 'Yes' or 'No'.",
        "  - For numeric fields reply a digit string.",
        "  - For select / radio fields the answer MUST match one of the "
        "listed options (case-insensitive).",
        "  - For text fields keep it <= 200 chars.",
        "  - You MUST return a real answer — do NOT return SKIP, 'unknown', "
        "empty strings, or refusals. Use the screenshot + applicant facts to "
        "infer the best available answer.",
        "  - No preamble, no markdown, no backticks — just the JSON object.",
    ]
    prompt = "\n".join(lines)
    try:
        reply = gemini_ask_with_ss(prompt, png_b64) or ""
    except Exception as exc:
        log(f"  [easy-apply] SOM-Gemini ask failed: {exc}")
        return ""
    ans, _conf, perr = _parse_gemini_json(reply)
    if perr:
        # Loose-parse fallback: treat the raw reply as the answer if it's
        # short enough. Cheaper than another round-trip.
        raw = (reply or "").strip().strip('"').strip("'").strip()
        raw = raw.split("\n")[0]
        if raw and len(raw) <= 200:
            ans = raw
        else:
            log(f"  [easy-apply] SOM-Gemini reply parse failed: {perr}; "
                f"raw={reply[:80]!r}")
            return ""
    if not ans or ans.upper() == "SKIP":
        log(f"  [easy-apply] SOM-Gemini still returned no answer for "
            f"{question[:50]!r}")
        return ""
    # One-line cap.
    ans = ans.split("\n")[0][:200].strip()
    _GEMINI_ANSWER_CACHE[cache_key] = ans
    log(f"  [easy-apply] SOM-Gemini answered [{question[:50]!r}] <- "
        f"{ans[:50]!r}")
    # Persist to the QA bank so the next run hits the bank, not Gemini.
    try:
        import easy_apply_qa_bank as _qab
        _qab.record(question, ans, source="gemini-som")
    except Exception:
        pass
    return ans


# ──────────────────────────────────────────────────────────────────────────
# Batched Gemini cache-warming (user 2026-05-29: "first try to fill using
# applicant.json and then make som take ss and send to gemini with field
# info ... that will reduce gemini calls"). One ask per modal step instead
# of N per-field text-only asks.
# ──────────────────────────────────────────────────────────────────────────
def _scan_unknown_required_fields(driver, applicant) -> list[dict]:
    """Find every REQUIRED, currently-EMPTY field in the modal that
    applicant.json + the answer bank cannot satisfy. Returns one dict per
    field with {kind, label, options, cache_key}. The cache_key matches
    `_ask_gemini_for_answer`'s scheme so warming this cache makes the
    per-field path a hit (zero extra Gemini calls)."""
    unknown: list[dict] = []
    _seen_keys: set[str] = set()

    def _add(kind: str, label: str, options: list[str] | None):
        label = (label or "").strip()
        if not label:
            return
        cache_key = f"{kind}::{label.lower()}"
        if cache_key in _GEMINI_ANSWER_CACHE or cache_key in _seen_keys:
            return
        # Skip if applicant/answer-bank already knows the answer.
        if kind == "text":
            if _text_for_label(label, applicant):
                return
        if _profile_demographic_answer(label, applicant, options=options or []):
            return
        if _answer_for_question(label, applicant):
            return
        _seen_keys.add(cache_key)
        unknown.append({"kind": kind, "label": label,
                        "options": options or [], "cache_key": cache_key})

    # 2026-06-10 speed rewrite: ONE inventory call (JS-first, single round
    # trip) replaces the previous four separate Selenium walks — the old
    # text/select/radio scanners each did per-element round-trips and this
    # function runs at least twice per loop (pre-fill scan + presubmit).
    try:
        fields = _inventory_modal_required_fields(driver)
    except Exception:
        fields = []
    for f in fields:
        try:
            kind = f.get("kind")
            cur = (f.get("current_value") or "").strip()
            if kind in ("text", "textarea"):
                if cur:
                    continue
                _add("text", f.get("label", ""), None)
            elif kind == "select":
                if cur and cur.lower() not in (
                        "select an option", "please select"):
                    continue
                _add("select", f.get("label", ""),
                     (f.get("options") or [])[:30])
            elif kind == "radio":
                if cur:
                    continue
                _add("radio", f.get("label", ""),
                     (f.get("options") or [])[:10])
        except Exception:
            continue
    return unknown


def _batched_warm_gemini_cache(driver, applicant,
                                gemini_ask_with_ss: Optional[Callable],
                                log=print,
                                unknown: Optional[list[dict]] = None) -> int:
    """Pre-pass: snapshot the modal + ask Gemini ONCE for ALL required-empty
    fields applicant.json can't fill. Populates `_GEMINI_ANSWER_CACHE` so the
    per-field `_ask_gemini_for_answer` calls inside the deterministic fillers
    become cache hits — net effect is ONE Gemini call per modal step instead
    of N per-field calls (user 2026-05-29: "reduce gemini calls").

    `gemini_ask_with_ss(prompt: str, screenshot_b64: str) -> str` is the
    2-arg adapter. If `None`, this is a no-op. Returns the number of cache
    entries written.
    """
    if not gemini_ask_with_ss:
        return 0
    if unknown is None:
        unknown = _scan_unknown_required_fields(driver, applicant)
    if not unknown:
        return 0
    # Capture modal screenshot for context.
    screenshot_b64 = ""
    try:
        import base64 as _b64
        screenshot_b64 = _b64.b64encode(driver.get_screenshot_as_png()).decode("ascii")
    except Exception:
        pass

    # Build a single FIELD SUMMARY prompt covering all unknowns.
    facts: list[str] = []
    for key in ("name", "first_name", "last_name", "email", "phone",
                "current_university", "current_degree", "degree_level",
                "graduation_month", "graduation_year", "gpa",
                "visa_status", "citizenship", "languages"):
        v = _profile_lookup(applicant, key)
        if v:
            facts.append(f"  • {key}: {v}")
    fact_block = "\n".join(facts) if facts else "  (no profile facts available)"
    lines = [
        "You are answering MULTIPLE LinkedIn Easy Apply questions for me in ONE go.",
        "Below is a FIELD SUMMARY of every REQUIRED EMPTY field in the open modal.",
        "I have ALREADY filled the fields applicant.json knows about — only "
        "the unanswered ones are listed here, so this is the minimal set.",
        "",
        f"=== FIELD SUMMARY: {len(unknown)} unanswered required field(s) ===",
    ]
    for i, u in enumerate(unknown, 1):
        if u["kind"] == "radio":
            line = f'  [{i}] {u["kind"]} "{u["label"]}"  options: {", ".join(u["options"]) or "(none)"}'
        elif u["kind"] == "select":
            line = f'  [{i}] {u["kind"]} "{u["label"]}"  options: {", ".join(u["options"]) or "(any non-default)"}'
        else:
            line = f'  [{i}] {u["kind"]} "{u["label"]}"'
        lines.append(line)
    lines += [
        "",
        "Applicant facts (use only these, never invent):",
        fact_block,
        "",
        "SELECTION-OPTIMIZING RULE:",
        "  - Answer ALL listed fields in this single response; do not answer only one question.",
        "  - Answer truthfully from applicant facts, but when the applicant is flexible, choose the answer that maximizes selection chances.",
        "  - For onsite / on-site / in-person / office-setting work comfort or availability, answer Yes.",
        "",
        # Manus-style recitation: plan state + per-job event stream, placed
        # late in the prompt (recency) but before the output contract.
        ea_recitation_block(driver),
        "",
        "Reply with ONE LINE per field, using EXACTLY this format:",
        "  [N]: <answer>",
        "where <answer> is the bare value (no quotes, no labels, no explanation).",
        "For Yes/No reply 'Yes' or 'No'. For numbers reply a digit string.",
        "For select / radio fields the answer MUST be one of the listed options "
        "(case-insensitive match accepted). For text fields keep it ≤ 200 chars.",
        "If you cannot answer a field reply '[N]: SKIP'.",
        "Do NOT include any other text — only the [N]: answer lines.",
    ]
    prompt = "\n".join(lines)
    try:
        reply = gemini_ask_with_ss(prompt, screenshot_b64) or ""
    except Exception as exc:
        log(f"  [easy-apply] batched gemini ask failed: {exc}")
        return 0
    # Parse [N]: <value> lines and write into the cache so the per-field path
    # hits it later this loop iteration. If Gemini's ordered-list rendering
    # stripped the leading numbers, fall back to positional assignment.
    cnt = 0
    matched_idxs: set[int] = set()
    unmatched_lines: list[str] = []
    _preamble_tokens = (
        "here are", "answers:", "based on", "note:", "i'll",
        "following are", "the answers", "given the",
    )
    for raw in (reply or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"\s*\|?\s*\[?(\d+)\]?\s*(?:[\)\.:\-\|]|\s+)\s*(.+?)\s*\|?\s*$", line)
        if m:
            idx = int(m.group(1)) - 1
            ans = m.group(2).strip().strip("|").strip().strip('"').strip("'").strip()
            if not ans or ans.upper() == "SKIP":
                matched_idxs.add(idx)
                continue
            if not (0 <= idx < len(unknown)):
                continue
            _GEMINI_ANSWER_CACHE[unknown[idx]["cache_key"]] = ans
            matched_idxs.add(idx)
            cnt += 1
            continue
        low = line.lower()
        if low.endswith(":") or any(tok in low for tok in _preamble_tokens):
            continue
        unmatched_lines.append(line)
    if unmatched_lines:
        unmatched_idxs = [i for i in range(len(unknown))
                          if i not in matched_idxs]
        if len(unmatched_lines) == len(unmatched_idxs) and unmatched_idxs:
            log(f"  [easy-apply] batched gemini: positional fallback — "
                f"{len(unmatched_lines)} unnumbered line(s) match "
                f"{len(unmatched_idxs)} unanswered field(s).")
            for idx, raw_ans in zip(unmatched_idxs, unmatched_lines):
                ans = raw_ans.strip().strip("|").strip().strip('"').strip("'").strip()
                if not ans or ans.upper() == "SKIP":
                    continue
                _GEMINI_ANSWER_CACHE[unknown[idx]["cache_key"]] = ans
                cnt += 1
    if cnt:
        log(f"  [easy-apply] batched gemini answered {cnt}/{len(unknown)} "
            f"field(s) in 1 call (saved {cnt - 1} call(s))")
    return cnt


def _screenshot_modal_gemini_qa(driver, applicant,
                                gemini_ask_with_ss: Optional[Callable],
                                log=print,
                                include_optional: bool = False,
                                prefer_gemini: bool = False) -> int:
    """First fallback after deterministic Easy Apply stalls.

    Sends the scoped Easy Apply modal screenshot plus deterministic field
    inventory to Gemini and asks for all visible unresolved answers in one
    numbered response:

      1) answer
      2) answer

    No SOM ids are used. Local code applies answers by field index through the
    deterministic modal/CDP executor, so Gemini never chooses click targets.
    """
    if not gemini_ask_with_ss:
        log("[easy-apply] screenshot-QA skipped - no gemini_ask_with_ss")
        return 0
    try:
        _switch_to_easy_apply_form_context(driver)
    except Exception as exc:
        log(f"[easy-apply] screenshot-QA context recovery skipped: {exc}")
    try:
        fields = _inventory_modal_required_fields(
            driver, include_optional=include_optional)
    except Exception as exc:
        log(f"[easy-apply] screenshot-QA inventory failed: {exc}")
        return 0
    if not fields:
        if include_optional:
            log("[easy-apply] screenshot-QA skipped - no visible modal fields")
        else:
            log("[easy-apply] screenshot-QA skipped - no required fields visible")
        return 0

    deterministic_applied = 0
    gemini_fields: list[dict] = []
    for f in fields:
        label = f.get("label", "")
        opts = f.get("options") or []
        local_answer = ""
        if not prefer_gemini:
            local_answer = (
                _profile_demographic_answer(label, applicant, options=opts)
                or _student_status_answer(label, applicant)
                or _education_completion_answer(label, applicant)
                or _answer_for_question(label, applicant)
                or (_text_for_label(label, applicant)
                    if f.get("kind") in ("text", "textarea") else "")
            )
        if local_answer:
            cur = (f.get("current_value") or "").strip()
            if cur and (cur.lower() == local_answer.lower()
                        or _option_matches_answer(cur, local_answer)):
                deterministic_applied += 1  # already holds the right answer
                continue
            if _apply_gemini_answer_to_field(
                    driver, f, local_answer, log, applicant=applicant):
                deterministic_applied += 1
                continue
            # Local answer exists but FAILED to apply (markup variant the
            # CDP applier couldn't drive). Fall through to Gemini instead
            # of silently dropping the field — this was returning 0 and
            # escalating to SOM without ever consulting Gemini
            # (user 2026-06-10: "q/a before SOM not working").
        gemini_fields.append(f)

    if deterministic_applied:
        log(f"[easy-apply] screenshot-QA pre-applied "
            f"{deterministic_applied} applicant.json-owned field(s)")
    if not gemini_fields:
        log("[easy-apply] screenshot-QA: no Gemini-needed visible fields remain")
        return deterministic_applied

    # User 2026-06-10: ALWAYS screenshot from the TOP of the modal. The
    # deterministic prefill above (and any prior scroll-to-field) leaves the
    # modal mid-scrolled, so Gemini was getting a partial mid-page view that
    # didn't line up with the numbered field list. Gemini answers by field
    # NUMBER from the text list — not from what's visible — so the top view is
    # always the right one to send, and the user explicitly does not want a
    # scroll-down before the handoff.
    try:
        _reset_easy_apply_scroll_to_top(driver, log=log)
    except Exception:
        pass
    try:
        screenshot_b64 = _modal_screenshot_b64(driver)
    except Exception as exc:
        log(f"[easy-apply] screenshot-QA capture failed: {exc}")
        screenshot_b64 = ""
    if not screenshot_b64:
        return deterministic_applied
    try:
        modal_text = _visible_modal_text(driver) or ""
    except Exception:
        modal_text = ""

    facts: list[str] = []
    for key in ("name", "first_name", "last_name", "email", "phone",
                "current_university", "current_degree", "degree_level",
                "graduation_month", "graduation_year", "gpa",
                "visa_status", "citizenship", "languages",
                "location", "city", "state", "country", "address",
                "willing_to_relocate", "willing_to_travel",
                "remote_preference", "onsite_preference",
                "years_experience", "yoe", "skills", "linkedin", "github",
                "portfolio", "salary_expectation", "available_start_date"):
        v = _profile_lookup(applicant, key)
        if v:
            facts.append(f"  - {key}: {v}")
    facts_block = "\n".join(facts) if facts else "  (no profile facts found)"

    lines = [
        "You are filling a LinkedIn Easy Apply modal from the screenshot.",
        "Answer ONLY the fields visible in the screenshot and listed below.",
        "There are NO SOM ids and no numbered colored boxes. Do not output clicks.",
        "Local code will apply your answers by field number using scoped modal CDP.",
        "",
        "ANSWER SOURCES (already provided above this prompt): applicant.json "
        "profile facts, the job description, and the rcm-tailored resume + "
        "cover letter for THIS exact job. Use the tailored resume for "
        "experience / skills / years-of-experience questions and "
        "applicant.json for fixed personal facts.",
        "",
        "Capabilities local code has after your answers:",
        "  - It can apply text/number, radio, checkbox/MCQ, dropdown/select, and textarea answers.",
        "  - It can scroll the modal up/down and the page up/down after this Q/A pass to find more fields.",
        "  - It can upload the tailored resume, tailored cover letter, combined tailored PDF, and SSTTR transcript automatically when upload fields are visible.",
        "  - It will click Next/Review/Submit only after required fields are complete.",
        "Do NOT output click/upload/scroll commands here; output only field answers.",
        "",
        # 2026-06-10 hang fix: 4000 → 1500 chars. The VISIBLE UNRESOLVED
        # FIELDS list below already carries every question + its options
        # verbatim; the raw modal text is supporting context only, and this
        # prompt (context prefix + modal text + field list + screenshot) was
        # the heaviest Gemini call in the pipeline — the one that stalled.
        "=== MODAL VISIBLE TEXT (truncated) ===",
        modal_text[:1500],
        "",
        f"=== VISIBLE UNRESOLVED FIELDS ({len(gemini_fields)}) ===",
    ]
    for i, f in enumerate(gemini_fields, 1):
        cur = (f.get("current_value") or "").strip() or "(empty)"
        opts = ", ".join(f.get("options") or []) or "(free text)"
        lines.append(
            f"[{i}] kind={f.get('kind')} label={f.get('label')!r} "
            f"current={cur!r} options=[{opts}]")
    lines += [
        "",
        "=== APPLICANT FACTS ===",
        facts_block,
        "",
        "Hard rules:",
        "  - Answer truthfully from applicant facts and tailored resume/cover context.",
        "  - If applicant is flexible, choose the truthful answer that maximizes selection chances.",
        "  - Bachelor/B.Tech completed = Yes.",
        "  - Master's completed = No because Master's is currently in progress.",
        "  - PhD completed = No.",
        "  - Current Master's student / recent graduate / final-year or graduating-soon eligibility = Yes.",
        "  - Onsite / on-site / in-person / office-setting comfort = Yes.",
        "  - For Yes/No fields answer exactly Yes or No.",
        "  - For radio/select fields answer exactly one of the listed options.",
        "  - For checkbox/MCQ fields answer with one or more listed options separated by commas.",
        "  - For numeric fields answer digits only.",
        "  - If you cannot answer a field, use SKIP as its answer.",
        "",
        # Manus-style recitation: plan state + per-job event stream, placed
        # late in the prompt (recency window) but BEFORE the output contract
        # so the strict format stays last.
        ea_recitation_block(driver),
        "",
        "OUTPUT FORMAT (STRICT — your ENTIRE reply):",
        f"  Exactly {len(gemini_fields)} line(s), one per field, NOTHING else.",
        "  Each line: [N]: <answer>   (square brackets + colon, plain text).",
        "  Do NOT use a markdown numbered list (no '1.' / '1)' lines — the",
        "  renderer strips those numbers). Do NOT restate questions, do NOT",
        "  add intro/closing text, explanations, or blank commentary lines.",
        "Example reply for 3 fields:",
        "  [1]: 2",
        "  [2]: Yes",
        "  [3]: SKIP",
    ]
    try:
        reply = gemini_ask_with_ss("\n".join(lines), screenshot_b64) or ""
    except Exception as exc:
        log(f"[easy-apply] screenshot-QA Gemini call failed: {exc}")
        return deterministic_applied

    applied = deterministic_applied
    parsed = 0
    matched_idxs: set[int] = set()
    unmatched_lines: list[str] = []
    _preamble_tokens = (
        "here are", "answers:", "based on", "note:", "i'll",
        "following are", "the answers", "given the",
    )
    for raw in reply.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"\s*\|?\s*\[?(\d+)\]?\s*(?:[\)\.:\-\|]|\s+)\s*(.+?)\s*\|?\s*$", line)
        if m:
            idx = int(m.group(1)) - 1
            ans = m.group(2).strip().strip("|").strip().strip('"').strip("'").strip()
            if not ans or ans.upper() == "SKIP":
                matched_idxs.add(idx)
                continue
            if not (0 <= idx < len(gemini_fields)):
                continue
            parsed += 1
            matched_idxs.add(idx)
            _flabel = (gemini_fields[idx].get("label") or "")[:60]
            if _apply_gemini_answer_to_field(
                    driver, gemini_fields[idx], ans, log, applicant=applicant):
                applied += 1
                ea_event("qa", f"answered {_flabel!r} <- {ans[:40]!r}")
            else:
                ea_event("qa", f"could NOT apply {ans[:40]!r} to "
                               f"{_flabel!r}", ok=False)
            continue
        low = line.lower()
        if low.endswith(":") or any(tok in low for tok in _preamble_tokens):
            continue
        unmatched_lines.append(line)

    # Positional fallback: Gemini's web UI renders numbered markdown lists as
    # <ol><li>...</li></ol>, and Chrome's innerText strips CSS list markers
    # when the list has list-style:none (Gemini's case). The reply then arrives
    # as bare answers ("2", "2", "English (English)", "SKIP") with no numbers,
    # so the regex above matches zero lines. If the unmatched line count lines
    # up with the unmatched field count (after skipping preamble), assign each
    # remaining line to the next field positionally.
    if unmatched_lines:
        unmatched_idxs = [i for i in range(len(gemini_fields))
                          if i not in matched_idxs]
        if len(unmatched_lines) == len(unmatched_idxs) and unmatched_idxs:
            log(f"[easy-apply] screenshot-QA: positional fallback — "
                f"{len(unmatched_lines)} unnumbered line(s) match "
                f"{len(unmatched_idxs)} unanswered field(s).")
            for idx, raw_ans in zip(unmatched_idxs, unmatched_lines):
                ans = raw_ans.strip().strip("|").strip().strip('"').strip("'").strip()
                if not ans or ans.upper() == "SKIP":
                    continue
                parsed += 1
                _flabel = (gemini_fields[idx].get("label") or "")[:60]
                if _apply_gemini_answer_to_field(
                        driver, gemini_fields[idx], ans, log,
                        applicant=applicant):
                    applied += 1
                    ea_event("qa", f"answered (positional) {_flabel!r} <- "
                                   f"{ans[:40]!r}")
                else:
                    ea_event("qa", f"could NOT apply (positional) "
                                   f"{ans[:40]!r} to {_flabel!r}", ok=False)
    log(f"[easy-apply] screenshot-QA applied "
        f"{applied - deterministic_applied}/{len(gemini_fields)} "
        f"Gemini field(s) from {parsed} numbered answer(s)")
    return applied


def _inventory_modal_required_fields(driver,
                                     include_optional: bool = False) -> list[dict]:
    """Return every visible REQUIRED field in the modal — text inputs, selects,
    and radio groups — INCLUDING fields that are already filled. Used by the
    text-only Gemini Q&A pass so Gemini can re-decide pre-filled wrong values
    (the AMETEK 'AI Automation Intern' screen pre-set commute=No and Copilot
    YoE=6, both wrong; the existing _scan_unknown_required_fields skips filled
    fields and missed them).

    2026-06-10 speed rewrite: the ONE-round-trip JS scan (previously the
    fallback at the end of this function) is now the PRIMARY path — the
    Selenium per-element walk below cost ~5 WebDriver round-trips per field
    (64 fields on the full-page /apply/ variant = 15-30s per call in live
    runs, and the radio filler called this twice per loop). The Selenium
    walk only runs when the JS scan errors or finds nothing."""
    try:
        js_out = _inventory_fields_via_js(driver, include_optional)
    except Exception:
        js_out = None
    # None = the JS scan itself FAILED → fall back to the Selenium walk.
    # [] = the scan ran fine and the step genuinely has no matching fields
    # (e.g. the resume-upload step with include_optional=False) → return it;
    # treating empty as failure was re-running the slow Selenium walk on
    # every field-less step (live log 2026-06-10: 8.5s scan, 0 fields).
    if js_out is not None:
        return js_out
    out: list[dict] = []
    _seen_groups: set[str] = set()
    # Text / number / tel / email / url / textarea — anything that takes a value.
    try:
        text_selector = (
            "input:not([type='hidden']):not([type='file']):not([type='submit'])"
            ":not([type='button']):not([type='radio']):not([type='checkbox']), "
            "textarea"
            if include_optional else
            "input[required][type='text'], input[required][type='number'], "
            "input[required][type='tel'], input[required][type='email'], "
            "input[required][type='url'], input[required]:not([type]), "
            "input[aria-required='true'][type='text'], "
            "input[aria-required='true'][type='number'], "
            "input[aria-required='true'][type='tel'], "
            "input[aria-required='true'][type='email'], "
            "input[aria-required='true'][type='url'], "
            "textarea[required], textarea[aria-required='true']"
        )
        text_els = driver.find_elements(By.CSS_SELECTOR, text_selector)
    except Exception:
        text_els = []
    for el in text_els:
        try:
            if not el.is_displayed():
                continue
            label = _label_for_input(driver, el) or ""
            if not label:
                continue
            kind = "textarea" if (el.tag_name or "").lower() == "textarea" else "text"
            out.append({
                "kind": kind,
                "label": label.strip(),
                "options": [],
                "current_value": (el.get_attribute("value") or "").strip(),
                "_el": el,
            })
        except Exception:
            continue
    # Required selects.
    try:
        select_selector = "select" if include_optional else (
            "select[required], select[aria-required='true']")
        select_els = driver.find_elements(By.CSS_SELECTOR, select_selector)
    except Exception:
        select_els = []
    for el in select_els:
        try:
            if not el.is_displayed():
                continue
            label = _label_for_input(driver, el) or ""
            if not label:
                continue
            opts: list[str] = []
            for o in el.find_elements(By.TAG_NAME, "option"):
                t = (o.text or "").strip()
                v = (o.get_attribute("value") or "").strip()
                disp = t or v
                if disp and disp.lower() not in ("select an option", "please select"):
                    opts.append(disp)
            out.append({
                "kind": "select",
                "label": label.strip(),
                "options": opts,
                "current_value": (el.get_attribute("value") or "").strip(),
                "_el": el,
            })
        except Exception:
            continue
    # Required radio groups (any group containing at least one input[type=radio]).
    try:
        groups = driver.find_elements(By.CSS_SELECTOR, _FORM_GROUP_SEL)
    except Exception:
        groups = []
    for group in groups:
        try:
            radios = group.find_elements(By.CSS_SELECTOR, "input[type='radio']")
            if not radios:
                continue
            question = (group.text or "").strip()
            if not question:
                continue
            opts: list[str] = []
            current = ""
            for r in radios:
                label_text = _radio_label_for(group, r)
                if not label_text:
                    label_text = (r.get_attribute("value") or "").strip()
                if label_text:
                    opts.append(label_text)
                try:
                    if r.is_selected() and label_text:
                        current = label_text
                except Exception:
                    pass
            # Treat as required if any radio carries required / aria-required,
            # if the question contains an asterisk, OR if it is an EEO group.
            # LinkedIn voluntary-self-identification pages often omit required
            # attributes even though Next is blocked until these are answered.
            req = any(
                (r.get_attribute("required") is not None
                 or (r.get_attribute("aria-required") or "").lower() == "true")
                for r in radios) or "*" in question
            is_eeo = bool(_infer_demographic_key(question, opts))
            if not req and not include_optional:
                if not is_eeo:
                    continue
            sig = question[:200]
            if sig in _seen_groups:
                continue
            _seen_groups.add(sig)
            clean_question = _canonical_demographic_label(question, opts)
            out.append({
                "kind": "radio",
                "label": clean_question[:300],
                "options": opts,
                "current_value": current,
                "_group": group,
                "_radios": radios,
            })
        except Exception:
            continue
    # Checkbox / MCQ groups.
    try:
        groups = driver.find_elements(By.CSS_SELECTOR, _FORM_GROUP_SEL)
    except Exception:
        groups = []
    for group in groups:
        try:
            boxes = group.find_elements(By.CSS_SELECTOR, "input[type='checkbox']")
            if not boxes:
                continue
            question = (group.text or "").strip()
            if not question:
                continue
            opts: list[str] = []
            selected: list[str] = []
            for cb in boxes:
                label_text = _radio_label_for(group, cb)
                if not label_text:
                    label_text = (cb.get_attribute("value") or "").strip()
                if label_text:
                    opts.append(label_text)
                try:
                    if cb.is_selected() and label_text:
                        selected.append(label_text)
                except Exception:
                    pass
            req = any(
                (cb.get_attribute("required") is not None
                 or (cb.get_attribute("aria-required") or "").lower() == "true")
                for cb in boxes) or "*" in question
            if not req and not include_optional:
                continue
            sig = ("checkbox", question[:200])
            if str(sig) in _seen_groups:
                continue
            _seen_groups.add(str(sig))
            out.append({
                "kind": "checkbox",
                "label": question.replace("*", "").strip()[:300],
                "options": opts,
                "current_value": ", ".join(selected),
                "_group": group,
                "_checkboxes": boxes,
            })
        except Exception:
            continue
    return out


def _inventory_fields_via_js(driver,
                             include_optional: bool = False
                             ) -> Optional[list[dict]]:
    """ONE-round-trip JS scan over the deterministic Easy Apply scope —
    text/select/radio/checkbox fields with labels, options, current values
    and live element handles. Primary path for
    `_inventory_modal_required_fields`; handles LinkedIn's SDUI/form-builder
    variants that plain Selenium selectors miss.

    Returns None when the JS scan itself failed (caller falls back to the
    Selenium walk); returns [] when the scan ran and the step genuinely has
    no matching fields."""
    out: list[dict] = []
    try:
        js_fields = driver.execute_script(r"""
            var includeOptional = !!arguments[0];
            var scope = window.__easy_apply_scope_el || document.body || document;
            // Shadow-DOM piercing (2026-06-10): LinkedIn's new <dialog> UI
            // (SDUI, obfuscated classes) mounts the form fields inside shadow
            // roots. The deep-surface probe (which walks shadow roots) counted
            // 56 fields on a live dialog while this scan's plain
            // querySelectorAll found 0 — every screening page then fell to
            // SOM, where Gemini answered work-auth/sponsorship/PhD wrong.
            // qsa(): plain query first; when the scope subtree contains any
            // shadow root, also walk shadow roots once (memoized) and match.
            var __deepNodes = null;
            function __collectDeep(){
                if (__deepNodes !== null) return __deepNodes;
                __deepNodes = [];
                function walk(n){
                    if (!n || n.nodeType !== 1) return;
                    __deepNodes.push(n);
                    if (n.shadowRoot) {
                        var sk = n.shadowRoot.children || [];
                        for (var i = 0; i < sk.length; i++) walk(sk[i]);
                    }
                    var ks = n.children || [];
                    for (var j = 0; j < ks.length; j++) walk(ks[j]);
                }
                walk(scope === document ? document.documentElement : scope);
                return __deepNodes;
            }
            var __hasShadow = null;
            function qsa(sel){
                var plain;
                try { plain = Array.from(scope.querySelectorAll(sel)); }
                catch(e) { plain = []; }
                if (__hasShadow === null) {
                    __hasShadow = false;
                    try {
                        var probe = scope.querySelectorAll('*');
                        for (var i = 0; i < probe.length; i++) {
                            if (probe[i].shadowRoot) { __hasShadow = true; break; }
                        }
                    } catch(e) {}
                }
                if (!__hasShadow) return plain;
                var deep = __collectDeep().filter(function(n){
                    try { return n.matches && n.matches(sel); }
                    catch(e) { return false; }
                });
                return deep.length > plain.length ? deep : plain;
            }
            function visible(el){
                if (!el || el.nodeType !== 1) return false;
                var s; try { s = getComputedStyle(el); } catch(e) { return false; }
                if (s.display === 'none' || s.visibility === 'hidden') return false;
                if (parseFloat(s.opacity || '1') < 0.05) return false;
                var r = el.getBoundingClientRect();
                return r.width >= 3 && r.height >= 3;
            }
            function clean(s){ return String(s || '').replace(/\s+/g, ' ').trim(); }
            function txt(el){ return clean((el && (el.innerText || el.textContent)) || ''); }
            function labelFor(el){
                if (!el) return '';
                var bits = [];
                var al = el.getAttribute && el.getAttribute('aria-label');
                if (al) bits.push(al);
                var lb = el.getAttribute && el.getAttribute('aria-labelledby');
                if (lb) {
                    lb.split(/\s+/).forEach(function(id){
                        var ref = document.getElementById(id);
                        if (ref) bits.push(txt(ref));
                    });
                }
                var id = el.id || '';
                if (id) {
                    try {
                        var lab = document.querySelector('label[for="' + CSS.escape(id) + '"]');
                        if (lab) bits.push(txt(lab));
                    } catch(e) {}
                }
                var wrap = el.closest && el.closest('label');
                if (wrap) bits.push(txt(wrap));
                var fs = el.closest && el.closest('fieldset');
                if (fs) {
                    var lg = fs.querySelector('legend');
                    if (lg) bits.push(txt(lg));
                }
                var group = el.closest && el.closest(
                    '[data-test-form-builder-radio-button-form-component], .fb-form-element, ' +
                    '.jobs-easy-apply-form-section__grouping, fieldset, section, div');
                if (group) {
                    var q = group.querySelector('legend,label,h1,h2,h3,h4,p,span');
                    if (q) bits.push(txt(q));
                }
                for (var i = 0; i < bits.length; i++) {
                    var b = clean(bits[i]);
                    if (b && b.length > 1) return b;
                }
                return '';
            }
            function groupQuestion(group){
                var lg = group.querySelector && group.querySelector('legend');
                if (lg && txt(lg)) return txt(lg);
                var labels = [];
                group.querySelectorAll('label').forEach(function(l){ labels.push(txt(l)); });
                var raw = txt(group);
                labels.forEach(function(l){
                    if (l) raw = raw.replace(l, ' ');
                });
                raw = clean(raw).replace(/\b(yes|no)\b/ig, ' ').replace(/\s+/g, ' ').trim();
                if (raw) return raw;
                return labelFor(group);
            }
            function isRequired(el, label){
                if (!el) return false;
                if (el.required || el.getAttribute('required') !== null) return true;
                if ((el.getAttribute('aria-required') || '').toLowerCase() === 'true') return true;
                var near = '';
                var g = el.closest && el.closest('fieldset,.fb-form-element,.jobs-easy-apply-form-section__grouping,section,div');
                if (g) near = txt(g);
                return /[*]\s*$|[*]/.test(label || '') || /[*]/.test(near);
            }
            function inferDemoKey(q, opts, group){
                var hay = clean([q || '', (opts || []).join(' '), txt(group || '')].join(' ')).toLowerCase();
                if (!hay) return '';
                if (/disabil|disabled|reasonable accommodation/.test(hay)) return 'Disability Status';
                if (/veteran|military|armed forces|protected status/.test(hay)) return 'Veteran Status';
                if (/race|ethnic|hispanic|latino|latina|latinx|asian|black|african american|white|american indian|alaska native|native hawaiian|pacific islander|two or more races/.test(hay)) return 'Race/Ethnicity';
                var opt = clean((opts || []).join(' ')).toLowerCase();
                if (/gender|\bsex\b/.test(hay) || (/\bmale\b/.test(opt) && /\bfemale\b/.test(opt))) return 'Gender';
                return '';
            }
            function canonicalQuestion(q, opts, group){
                q = clean(String(q || '').replace(/[*]+/g, ''));
                var key = inferDemoKey(q, opts, group);
                if (!key) return q;
                var optBlob = clean((opts || []).join(' '));
                var qn = q.toLowerCase(), on = optBlob.toLowerCase();
                if (!q || (on && qn === on)) return key;
                if ((key === 'Gender') && !/gender|\bsex\b/i.test(q)) return key;
                if ((key === 'Race/Ethnicity') && !/race|ethnic|hispanic|latino/i.test(q)) return key;
                if ((key === 'Veteran Status') && !/veteran|military/i.test(q)) return key;
                if ((key === 'Disability Status') && !/disabil|disabled/i.test(q)) return key;
                return q;
            }
            var out = [];
            function pushField(f){
                if (!f.label) return;
                out.push(f);
            }
            qsa('input, textarea').forEach(function(el){
                if (!visible(el)) return;
                var type = (el.type || '').toLowerCase();
                if (['hidden','file','submit','button','radio','checkbox'].indexOf(type) !== -1) return;
                var label = labelFor(el);
                if (!includeOptional && !isRequired(el, label)) return;
                pushField({
                    kind: ((el.tagName || '').toLowerCase() === 'textarea') ? 'textarea' : 'text',
                    label: clean(label).replace(/[*]+/g, '').trim(),
                    options: [],
                    current_value: clean(el.value || ''),
                    el: el
                });
            });
            qsa('select').forEach(function(el){
                if (!visible(el)) return;
                var label = labelFor(el);
                if (!includeOptional && !isRequired(el, label)) return;
                var opts = [];
                Array.from(el.options || []).forEach(function(o){
                    var t = clean(o.textContent || o.value || '');
                    if (t && !/^(select an option|please select)$/i.test(t)) opts.push(t);
                });
                pushField({
                    kind: 'select',
                    label: clean(label).replace(/[*]+/g, '').trim(),
                    options: opts,
                    current_value: clean(el.value || ''),
                    el: el
                });
            });
            // Robust per-option label resolver. LinkedIn's new voluntary
            // self-id dialog uses hidden <input type=radio value="on"> with
            // the visible text in a SIBLING element — so label[for]/wrapping
            // <label>/value all miss and every option collapsed to "on"
            // (live log 2026-06-10: options=[on, on, on] → 0 matched →
            // applied 0/4). Tries aria-label, aria-labelledby, label[for],
            // wrapping label, sibling text, single-control container text,
            // then value (rejecting the "on"/"off" HTML defaults).
            function optLabel(rr, grp){
                var al = (rr.getAttribute('aria-label') || '').trim();
                if (al) return clean(al);
                var lb = rr.getAttribute('aria-labelledby');
                if (lb) {
                    var parts = [];
                    lb.split(/\s+/).forEach(function(id){
                        var ref = document.getElementById(id);
                        if (ref) parts.push(txt(ref));
                    });
                    var s = clean(parts.join(' '));
                    if (s) return s;
                }
                var id2 = rr.id || '';
                if (id2) {
                    try {
                        var le = (grp && grp.querySelector('label[for="'+CSS.escape(id2)+'"]'))
                              || document.querySelector('label[for="'+CSS.escape(id2)+'"]');
                        if (le && txt(le)) return clean(txt(le));
                    } catch(e) {}
                }
                var wl = rr.closest('label');
                if (wl && txt(wl)) return clean(txt(wl));
                // Sibling text — the visible label usually follows the input.
                var sib = rr.nextElementSibling;
                for (var h = 0; h < 3 && sib; h++, sib = sib.nextElementSibling) {
                    if (sib.querySelector && sib.querySelector('input,select,textarea,button')) continue;
                    var st = txt(sib);
                    if (st && st.length <= 120) return clean(st);
                }
                var pv = rr.previousElementSibling;
                if (pv && !(pv.querySelector && pv.querySelector('input,select,textarea,button'))) {
                    var pt = txt(pv);
                    if (pt && pt.length <= 120) return clean(pt);
                }
                // Walk up to a small container holding exactly THIS one control
                // (radio OR checkbox — used by both inventory branches).
                var p = rr.parentElement;
                for (var ph = 0; ph < 3 && p && p !== grp; ph++, p = p.parentElement) {
                    var ctrls = p.querySelectorAll(
                        'input[type="radio"],input[type="checkbox"],[role="radio"],[role="checkbox"]');
                    if (ctrls.length === 1) {
                        var ct = txt(p);
                        if (ct && ct.length <= 120) return clean(ct);
                    }
                }
                var v = (rr.value || '').trim();
                if (v && v.toLowerCase() !== 'on' && v.toLowerCase() !== 'off') return clean(v);
                return '';
            }
            var seenGroups = [];
            qsa('input[type="radio"]').forEach(function(r){
                var group = r.closest('fieldset,[role="radiogroup"],[data-test-form-builder-radio-button-form-component],.fb-form-element,.jobs-easy-apply-form-section__grouping') || r.parentElement;
                if (!group || seenGroups.indexOf(group) !== -1) return;
                if (!visible(group)) return;
                seenGroups.push(group);
                var radios = Array.from(group.querySelectorAll('input[type="radio"]'));
                if (!radios.length) return;
                // Keep index alignment with `radios` (no filter) — the applier
                // matches answer → option index → radios[index].
                var opts = radios.map(function(rr){
                    return optLabel(rr, group);
                });
                var q = canonicalQuestion(groupQuestion(group), opts.filter(Boolean), group);
                var isEeo = !!inferDemoKey(q, opts, group);
                if (!includeOptional && !isRequired(radios[0], q) && txt(group).indexOf('*') === -1 && !isEeo) return;
                var cur = '';
                radios.forEach(function(rr, idx){ if (rr.checked && opts[idx]) cur = opts[idx]; });
                pushField({
                    kind: 'radio',
                    label: clean(q).replace(/[*]+/g, '').trim(),
                    options: opts,
                    current_value: cur,
                    group: group,
                    radios: radios
                });
            });
            var seenCheckboxGroups = [];
            qsa('input[type="checkbox"]').forEach(function(cb){
                var group = cb.closest('fieldset,[role="group"],[data-test-form-builder-checkbox-form-component],.fb-form-element,.jobs-easy-apply-form-section__grouping') || cb.parentElement;
                if (!group || seenCheckboxGroups.indexOf(group) !== -1) return;
                if (!visible(group)) return;
                seenCheckboxGroups.push(group);
                var boxes = Array.from(group.querySelectorAll('input[type="checkbox"]'));
                if (!boxes.length) return;
                // Same robust resolver as radios (2026-06-10): hidden
                // <input type=checkbox value="on"> + sibling-text labels gave
                // options=[on, on, ...] → 0 matched. Keep index-aligned to
                // `boxes` (no filter) so the applier matches by index.
                var opts = boxes.map(function(cc){
                    return optLabel(cc, group);
                });
                var q = clean(groupQuestion(group)).replace(/[*]+/g, '').trim();
                if (!includeOptional && !isRequired(boxes[0], q) && txt(group).indexOf('*') === -1) return;
                var cur = [];
                boxes.forEach(function(cc, idx){ if (cc.checked && opts[idx]) cur.push(opts[idx]); });
                pushField({
                    kind: 'checkbox',
                    label: q || opts.join(', '),
                    options: opts,
                    current_value: cur.join(', '),
                    group: group,
                    checkboxes: boxes
                });
            });
            // ── Custom ARIA radios/checkboxes (2026-06-10) ─────────────
            // LinkedIn's new <dialog> UI (obfuscated class names) renders
            // screening options as role="radio"/role="checkbox" elements
            // with NO underlying <input>. The input-only passes above saw
            // nothing on those pages ("screenshot-QA skipped - no visible
            // modal fields" while radios were clearly on screen), so the
            // answers fell through to SOM. Collect them here; the applier
            // clicks the elements directly.
            qsa('[role="radio"]').forEach(function(r){
                if ((r.tagName || '').toLowerCase() === 'input') return;
                var group = r.closest('[role="radiogroup"],fieldset,'
                        + '[data-test-form-builder-radio-button-form-component],'
                        + '.fb-form-element,.jobs-easy-apply-form-section__grouping')
                    || r.parentElement;
                if (!group || seenGroups.indexOf(group) !== -1) return;
                if (!visible(group) && !visible(r)) return;
                seenGroups.push(group);
                var radios = Array.from(group.querySelectorAll('[role="radio"]'));
                if (!radios.length) return;
                var opts = radios.map(function(rr){
                    return clean(txt(rr) || rr.getAttribute('aria-label') || '');
                }).filter(Boolean);
                var q = canonicalQuestion(groupQuestion(group), opts, group);
                var isEeo = !!inferDemoKey(q, opts, group);
                var req = radios.some(function(rr){
                    return (rr.getAttribute('aria-required') || '') === 'true';
                }) || txt(group).indexOf('*') !== -1;
                if (!includeOptional && !req && !isEeo) return;
                var cur = '';
                radios.forEach(function(rr, idx){
                    if ((rr.getAttribute('aria-checked') || '') === 'true'
                            && opts[idx]) cur = opts[idx];
                });
                pushField({
                    kind: 'radio',
                    label: clean(q).replace(/[*]+/g, '').trim(),
                    options: opts,
                    current_value: cur,
                    group: group,
                    radios: radios
                });
            });
            qsa('[role="checkbox"]').forEach(function(cb){
                if ((cb.tagName || '').toLowerCase() === 'input') return;
                var group = cb.closest('[role="group"],fieldset,'
                        + '[data-test-form-builder-checkbox-form-component],'
                        + '.fb-form-element,.jobs-easy-apply-form-section__grouping')
                    || cb.parentElement;
                if (!group || seenCheckboxGroups.indexOf(group) !== -1) return;
                if (!visible(group) && !visible(cb)) return;
                seenCheckboxGroups.push(group);
                var boxes = Array.from(group.querySelectorAll('[role="checkbox"]'));
                if (!boxes.length) return;
                var opts = boxes.map(function(cc){
                    return clean(txt(cc) || cc.getAttribute('aria-label') || '');
                }).filter(Boolean);
                var q = clean(groupQuestion(group)).replace(/[*]+/g, '').trim();
                var req = boxes.some(function(cc){
                    return (cc.getAttribute('aria-required') || '') === 'true';
                }) || txt(group).indexOf('*') !== -1;
                if (!includeOptional && !req) return;
                var cur = [];
                boxes.forEach(function(cc, idx){
                    if ((cc.getAttribute('aria-checked') || '') === 'true'
                            && opts[idx]) cur.push(opts[idx]);
                });
                pushField({
                    kind: 'checkbox',
                    label: q || opts.join(', '),
                    options: opts,
                    current_value: cur.join(', '),
                    group: group,
                    checkboxes: boxes
                });
            });
            return out;
        """, bool(include_optional)) or []
        seen = {
            (str(f.get("kind", "")), str(f.get("label", "")).strip().lower())
            for f in out
        }
        for f in js_fields:
            try:
                kind = str(f.get("kind") or "")
                label = str(f.get("label") or "").strip()
                if not kind or not label:
                    continue
                sig = (kind, label.lower())
                if sig in seen:
                    continue
                seen.add(sig)
                item = {
                    "kind": kind,
                    "label": label,
                    "options": list(f.get("options") or []),
                    "current_value": str(f.get("current_value") or "").strip(),
                }
                if kind in ("text", "textarea", "select"):
                    item["_el"] = f.get("el")
                elif kind == "radio":
                    item["_group"] = f.get("group")
                    item["_radios"] = list(f.get("radios") or [])
                elif kind == "checkbox":
                    item["_group"] = f.get("group")
                    item["_checkboxes"] = list(f.get("checkboxes") or [])
                out.append(item)
            except Exception:
                continue
    except Exception:
        # JS scan failed — tell the caller to use the Selenium fallback.
        # (Empty list means "scan ran fine, step has no matching fields".)
        return None
    return out


def _field_needs_visible_answer(field: dict) -> bool:
    """True when a visible modal field appears unanswered/default."""
    kind = str(field.get("kind") or "").lower()
    cur = _norm_option_text(field.get("current_value") or "")
    if kind in ("text", "textarea", "radio", "checkbox"):
        return not cur
    if kind == "select":
        return (not cur or cur in {
            "select an option", "please select", "choose", "month", "year"
        })
    return False


def _visible_unanswered_modal_fields(driver,
                                     include_optional: bool = False) -> list[dict]:
    try:
        fields = _inventory_modal_required_fields(
            driver, include_optional=include_optional)
    except Exception:
        return []
    return [f for f in fields if _field_needs_visible_answer(f)]


def _modal_upload_signal_visible(driver) -> bool:
    try:
        return bool(driver.execute_script(r"""
            var scope = window.__easy_apply_scope_el || document.body || document;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 3 && r.height >= 3;
                } catch(e) { return false; }
            }
            var fileInputs = [];
            try { fileInputs = Array.from(scope.querySelectorAll('input[type="file"]')); } catch(e) {}
            if (fileInputs.length) return true;
            var nodes = [];
            try { nodes = Array.from(scope.querySelectorAll('button,[role="button"],label,a,div,span')); } catch(e) {}
            for (var i = 0; i < nodes.length; i++) {
                var n = nodes[i];
                if (!visible(n)) continue;
                var txt = ((n.innerText || n.textContent || '') + ' ' +
                           (n.getAttribute('aria-label') || '') + ' ' +
                           (n.id || '') + ' ' + (n.className || '')).toLowerCase();
                if (/(upload|attach|browse|choose file|resume|cover letter|transcript)/.test(txt)) {
                    return true;
                }
            }
            return false;
        """))
    except Exception:
        return False


def _scroll_field_into_view(driver, field: dict) -> bool:
    target = (
        field.get("_el")
        or field.get("_group")
        or (field.get("_radios") or [None])[0]
        or (field.get("_checkboxes") or [None])[0]
    )
    if target is None:
        return False
    try:
        driver.execute_script(
            "try { arguments[0].scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}",
            target)
        return True
    except Exception:
        return False


def _apply_gemini_answer_to_field(driver, field: dict, answer: str, log,
                                  applicant=None) -> bool:
    """Apply a Gemini-supplied answer to a field collected by
    `_inventory_modal_required_fields`. Overwrites the current value when
    the new answer differs. Returns True if applied successfully."""
    if not answer:
        return False
    kind = field.get("kind", "")
    current = (field.get("current_value") or "").strip()
    answer = answer.strip()
    student_answer = _student_status_answer(field.get("label", ""), applicant)
    if student_answer:
        if answer.lower() != student_answer.lower():
            log(f"  [easy-apply] overriding Gemini student-status answer "
                f"{answer!r} -> {student_answer!r} for "
                f"{(field.get('label') or '')[:60]!r}")
        answer = student_answer
    edu_answer = _education_completion_answer(field.get("label", ""), applicant)
    if edu_answer:
        if answer.lower() != edu_answer.lower():
            log(f"  [easy-apply] overriding Gemini education answer "
                f"{answer!r} -> {edu_answer!r} for "
                f"{(field.get('label') or '')[:60]!r}")
        answer = edu_answer
    demo_answer = _profile_demographic_answer(
        field.get("label", ""), applicant, options=field.get("options") or [])
    if demo_answer:
        if answer.lower() != demo_answer.lower():
            log(f"  [easy-apply] overriding Gemini demographic answer "
                f"{answer!r} -> {demo_answer!r} for "
                f"{(field.get('label') or '')[:60]!r}")
        answer = demo_answer
    # Skip no-op application when current matches the answer (case-insensitive).
    if current and current.lower() == answer.lower():
        return False
    label_short = (field.get("label") or "")[:50]
    try:
        if kind == "radio":
            group = field.get("_group")
            radios = field.get("_radios") or []
            if group is None or not radios:
                log(f"  [easy-apply] apply FAIL [{label_short!r}] kind=radio "
                    f"— no group/radio handles "
                    f"(group={group is not None}, radios={len(radios)})")
                return False
            picked = bool(driver.execute_script(r"""
                const group = arguments[0];
                const radios = arguments[1] || [];
                const answer = String(arguments[2] || '').trim().toLowerCase();
                // Inventory-resolved option labels, index-aligned to `radios`
                // (the inventory's robust resolver handles the hidden-input +
                // sibling-text dialog UI where the DOM gives value="on"). Used
                // in preference to the in-JS labelFor below.
                const optLabels = arguments[3] || [];
                const yes = new Set(['yes', 'true', '1', 'y']);
                const no = new Set(['no', 'false', '0', 'n']);
                const wantsYes = yes.has(answer) || answer.startsWith('yes');
                const wantsNo = no.has(answer) || answer.startsWith('no');
                function norm(s) {
                    return String(s || '').trim().toLowerCase().replace(/\s+/g, ' ');
                }
                function words(s) {
                    return norm(s).match(/[a-z0-9]+/g) || [];
                }
                function hasAllWords(hay, needle) {
                    const hw = words(hay);
                    const nw = words(needle);
                    if (!hw.length || !nw.length) return false;
                    return nw.every(w => hw.includes(w));
                }
                function optionMatches(candidate, ans) {
                    const c = norm(candidate);
                    const a = norm(ans);
                    if (!c || !a) return false;
                    if (c === a) return true;
                    if (['yes','no','male','female','m','f','on','off'].includes(a)) return false;
                    if (a.startsWith('prefer not')) return c.startsWith('prefer not') || c.includes('prefer not');
                    return hasAllWords(c, a);
                }
                function labelFor(r) {
                    // Custom (non-<input>) role=radio elements carry their
                    // label as their own text / aria-label (new dialog UI).
                    const tag = (r.tagName || '').toLowerCase();
                    if (tag !== 'input') {
                        const own = ((r.innerText || '') ||
                                     (r.getAttribute('aria-label') || '')).trim();
                        if (own) return own;
                    }
                    const id = (r.getAttribute('id') || '').trim();
                    if (id) {
                        try {
                            const lab = group.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lab && lab.innerText) return lab.innerText.trim();
                        } catch(e) {}
                    }
                    try {
                        const wrap = r.closest('label');
                        if (wrap && wrap.innerText) return wrap.innerText.trim();
                    } catch(e) {}
                    return (r.getAttribute('value') || '').trim();
                }
                function fire(el, type) {
                    try { el.dispatchEvent(new Event(type, {bubbles:true})); } catch(e) {}
                }
                for (let ri = 0; ri < radios.length; ri++) {
                    const r = radios[ri];
                    const v = norm(r.getAttribute('value') || '');
                    // Prefer the inventory label; fall back to live-DOM labelFor.
                    let lab = norm(optLabels[ri] || '');
                    if (!lab || lab === 'on' || lab === 'off') lab = norm(labelFor(r));
                    let hit = optionMatches(v, answer) || optionMatches(lab, answer);
                    if (!hit && wantsYes) hit = yes.has(v) || yes.has(lab) || lab.startsWith('yes');
                    if (!hit && wantsNo) hit = no.has(v) || no.has(lab) || lab.startsWith('no');
                    if (!hit) continue;
                    const tag = (r.tagName || '').toLowerCase();
                    if (tag !== 'input') {
                        // Custom ARIA radio — drive via real click + aria state.
                        try { r.scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}
                        try { r.click(); } catch(e) {
                            try {
                                r.dispatchEvent(new MouseEvent('click', {
                                    bubbles:true, cancelable:true, view:window
                                }));
                            } catch(e2) {}
                        }
                        try {
                            if ((r.getAttribute('aria-checked') || '') !== 'true')
                                r.setAttribute('aria-checked', 'true');
                        } catch(e) {}
                        return true;
                    }
                    r.checked = true;
                    r.setAttribute('checked', 'checked');
                    fire(r, 'input');
                    fire(r, 'change');
                    try {
                        const id = (r.getAttribute('id') || '').trim();
                        const labEl = id ? group.querySelector(`label[for="${CSS.escape(id)}"]`) : r.closest('label');
                        (labEl || r).dispatchEvent(new MouseEvent('click', {
                            bubbles:true, cancelable:true, view:window
                        }));
                    } catch(e) {}
                    return true;
                }
                return false;
            """, group, radios, answer, field.get("options") or []))
            if picked:
                log(f"  [easy-apply] text-Gemini CDP-radio "
                    f"[{label_short!r}] <- {answer!r}")
            else:
                _opts = ", ".join((field.get("options") or [])[:8])
                log(f"  [easy-apply] apply FAIL [{label_short!r}] kind=radio "
                    f"answer={answer!r} — no radio option matched "
                    f"(options=[{_opts}])")
            return picked
        if kind == "checkbox":
            group = field.get("_group")
            boxes = field.get("_checkboxes") or []
            if group is None or not boxes:
                log(f"  [easy-apply] apply FAIL [{label_short!r}] "
                    f"kind=checkbox — no group/box handles "
                    f"(group={group is not None}, boxes={len(boxes)})")
                return False
            picked = bool(driver.execute_script(r"""
                const group = arguments[0];
                const boxes = arguments[1] || [];
                const answerRaw = String(arguments[2] || '').trim();
                const answer = answerRaw.toLowerCase();
                const optLabels = arguments[3] || [];
                const yes = new Set(['yes', 'true', '1', 'y']);
                const no = new Set(['no', 'false', '0', 'n', 'none']);
                function norm(s) {
                    return String(s || '').trim().toLowerCase().replace(/\s+/g, ' ');
                }
                function words(s) {
                    return norm(s).match(/[a-z0-9]+/g) || [];
                }
                function hasAllWords(hay, needle) {
                    const hw = words(hay);
                    const nw = words(needle);
                    if (!hw.length || !nw.length) return false;
                    return nw.every(w => hw.includes(w));
                }
                function optionMatches(candidate, ans) {
                    const c = norm(candidate);
                    const a = norm(ans);
                    if (!c || !a) return false;
                    if (c === a) return true;
                    if (['yes','no','on','off'].includes(a)) return false;
                    if (a.startsWith('prefer not')) {
                        return c.startsWith('prefer not') || c.includes('prefer not');
                    }
                    return hasAllWords(c, a) || hasAllWords(a, c);
                }
                function labelFor(cb) {
                    // Custom (non-<input>) role=checkbox carries its label as
                    // its own text / aria-label (new dialog UI).
                    const tag = (cb.tagName || '').toLowerCase();
                    if (tag !== 'input') {
                        const own = ((cb.innerText || '') ||
                                     (cb.getAttribute('aria-label') || '')).trim();
                        if (own) return own;
                    }
                    const id = (cb.getAttribute('id') || '').trim();
                    if (id) {
                        try {
                            const lab = group.querySelector(`label[for="${CSS.escape(id)}"]`);
                            if (lab && lab.innerText) return lab.innerText.trim();
                        } catch(e) {}
                    }
                    try {
                        const wrap = cb.closest('label');
                        if (wrap && wrap.innerText) return wrap.innerText.trim();
                    } catch(e) {}
                    try {
                        let sib = cb.nextElementSibling;
                        for (let i = 0; i < 3 && sib; i++, sib = sib.nextElementSibling) {
                            if (sib.querySelector && sib.querySelector('input,select,textarea,button')) continue;
                            const txt = (sib.innerText || sib.textContent || '').trim();
                            if (txt && txt.length <= 160) return txt;
                        }
                    } catch(e) {}
                    return (cb.getAttribute('value') || '').trim();
                }
                function isChecked(cb) {
                    const tag = (cb.tagName || '').toLowerCase();
                    if (tag !== 'input')
                        return (cb.getAttribute('aria-checked') || '') === 'true';
                    return !!cb.checked;
                }
                function setChecked(cb, want) {
                    const tag = (cb.tagName || '').toLowerCase();
                    if (tag !== 'input') {
                        if (isChecked(cb) !== want) {
                            try { cb.scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}
                            try { cb.click(); } catch(e) {
                                try {
                                    cb.dispatchEvent(new MouseEvent('click', {
                                        bubbles:true, cancelable:true, view:window
                                    }));
                                } catch(e2) {}
                            }
                            try {
                                cb.setAttribute('aria-checked', want ? 'true' : 'false');
                            } catch(e) {}
                        }
                        return;
                    }
                    if (!!cb.checked !== want) {
                        try {
                            const desc = Object.getOwnPropertyDescriptor(
                                HTMLInputElement.prototype, 'checked');
                            if (desc && desc.set) desc.set.call(cb, want);
                            else cb.checked = want;
                        } catch(e) {
                            cb.checked = want;
                        }
                        if (want) cb.setAttribute('checked', 'checked');
                        else cb.removeAttribute('checked');
                        fire(cb, 'input'); fire(cb, 'change');
                    }
                }
                function fire(el, type) {
                    try { el.dispatchEvent(new Event(type, {bubbles:true})); } catch(e) {}
                }
                const wholeAnswer = norm(answerRaw);
                const parts = [wholeAnswer].concat(answerRaw
                    // Do not split numeric commas in values like "$30,000".
                    // Comma+letter still covers Gemini's "A, B, C" MCQ style.
                    .split(/\n|;|\||\band\b|,\s+(?=[A-Za-z])/ig)
                    .map(s => norm(s))
                    .filter(Boolean)
                    .filter(s => s !== wholeAnswer));
                let matched = false;
                if (boxes.length === 1 && (yes.has(answer) || answer.startsWith('yes'))) {
                    setChecked(boxes[0], true);
                    return true;
                }
                if (boxes.length === 1 && (no.has(answer) || answer.startsWith('no'))) {
                    setChecked(boxes[0], false);
                    return true;
                }
                for (let bi = 0; bi < boxes.length; bi++) {
                    const cb = boxes[bi];
                    let lab = norm(optLabels[bi] || '');
                    if (!lab || lab === 'on' || lab === 'off') lab = norm(labelFor(cb));
                    const val = norm(cb.getAttribute('value') || '');
                    let hit = false;
                    for (const p of parts.length ? parts : [answer]) {
                        if (!p || no.has(p)) continue;
                        if (optionMatches(lab, p) || optionMatches(val, p)) {
                            hit = true; break;
                        }
                    }
                    if (!hit) continue;
                    matched = true;
                    if (!isChecked(cb)) {
                        setChecked(cb, true);
                    }
                }
                return matched;
            """, group, boxes, answer, field.get("options") or []))
            if picked:
                log(f"  [easy-apply] text-Gemini CDP-checkbox "
                    f"[{label_short!r}] <- {answer!r}")
            else:
                _opts = ", ".join((field.get("options") or [])[:8])
                log(f"  [easy-apply] apply FAIL [{label_short!r}] "
                    f"kind=checkbox answer={answer!r} — no box matched "
                    f"(options=[{_opts}])")
            return picked
        if kind == "select":
            el = field.get("_el")
            if el is None:
                log(f"  [easy-apply] apply FAIL [{label_short!r}] kind=select "
                    f"— no element handle (_el is None)")
                return False
            # Returns {ok, reason, chosen, available[]} so a failure logs the
            # actual option list vs the attempted answer (voluntary self-id
            # EEO dropdowns: 'Prefer not to say' never matches LinkedIn's
            # 'I don't wish to answer' under plain substring matching, so the
            # whole page silently applied 0/N — user 2026-06-10).
            res = driver.execute_script(r"""
                const el = arguments[0];
                const answerRaw = String(arguments[1] || '').trim();
                const answer = answerRaw.toLowerCase().replace(/\s+/g, ' ');
                if (!el) return {ok:false, reason:'no element', available:[]};
                const opts = Array.from(el.options || []);
                if (!opts.length)
                    return {ok:false, reason:'not a native <select> (0 options)',
                            available:[]};
                const norm = s => String(s||'').trim().toLowerCase().replace(/\s+/g,' ');
                const words = s => (norm(s).match(/[a-z0-9]+/g) || []);
                const avail = opts.map(o => (o.textContent||'').trim()).filter(Boolean);
                // EEO "decline to answer" equivalence — all the common wordings.
                const declineRe = /(prefer not|decline|do(?:n'?| no)t wish|wish not|not to disclose|not to answer|not to say|rather not|do(?:n'?| no)t want to)/;
                const wantsDecline = declineRe.test(answer);
                let chosen = null;
                // Pass 1: exact text/value.
                for (const o of opts) {
                    if (norm(o.textContent) === answer || norm(o.value) === answer) {
                        chosen = o; break;
                    }
                }
                // Pass 2: substring either direction (the old behaviour).
                if (!chosen) for (const o of opts) {
                    const t = norm(o.textContent);
                    if (t && answer && (t.includes(answer) || answer.includes(t))) {
                        chosen = o; break;
                    }
                }
                // Pass 3: EEO decline equivalence.
                if (!chosen && wantsDecline) for (const o of opts) {
                    if (declineRe.test(norm(o.textContent))) { chosen = o; break; }
                }
                // Pass 4: word-overlap — every word of the SHORTER side present
                // in the other (handles 'Asian' vs 'Asian (not Hispanic...)').
                if (!chosen) {
                    const aw = words(answer);
                    if (aw.length) for (const o of opts) {
                        const ow = words(o.textContent);
                        if (!ow.length) continue;
                        const short = aw.length <= ow.length ? aw : ow;
                        const longSet = new Set(aw.length <= ow.length ? ow : aw);
                        if (short.length && short.every(w => longSet.has(w))) {
                            chosen = o; break;
                        }
                    }
                }
                if (!chosen)
                    return {ok:false, reason:'no option matched', available:avail};
                el.value = chosen.value;
                chosen.selected = true;
                el.dispatchEvent(new Event('input', {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                return {ok:true, chosen:(chosen.textContent||'').trim(),
                        available:avail};
            """, el, answer)
            res = res or {}
            if res.get("ok"):
                log(f"  [easy-apply] text-Gemini CDP-select "
                    f"[{label_short!r}] <- {res.get('chosen') or answer!r}")
                return True
            _avail = ", ".join((res.get("available") or [])[:8])
            log(f"  [easy-apply] apply FAIL [{label_short!r}] kind=select "
                f"answer={answer!r} reason={res.get('reason')!r} "
                f"options=[{_avail}]")
            return False
        if kind in ("text", "textarea"):
            el = field.get("_el")
            if el is None:
                log(f"  [easy-apply] apply FAIL [{label_short!r}] kind={kind} "
                    f"— no element handle (_el is None)")
                return False
            applied = bool(driver.execute_script(r"""
                const el = arguments[0];
                const value = String(arguments[1] || '');
                if (!el) return false;
                try { el.focus({preventScroll:true}); } catch(e) {}
                const proto = el.tagName && el.tagName.toLowerCase() === 'textarea'
                    ? HTMLTextAreaElement.prototype
                    : HTMLInputElement.prototype;
                const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                if (desc && desc.set) desc.set.call(el, value);
                else el.value = value;
                el.dispatchEvent(new Event('input', {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                try { el.blur(); } catch(e) {}
                return (el.value || '') === value;
            """, el, answer))
            if not applied:
                log(f"  [easy-apply] apply FAIL [{label_short!r}] kind={kind} "
                    f"answer={answer[:40]!r} — value did not register after "
                    f"native setter (custom input / readonly?)")
                return False
            log(f"  [easy-apply] text-Gemini CDP-{kind} "
                f"[{label_short!r}] <- {answer!r} "
                f"(was {current!r})")
            return True
        # Reached only for an unhandled kind (e.g. a custom combobox the
        # inventory tagged with a kind the applier has no branch for).
        log(f"  [easy-apply] apply FAIL [{label_short!r}] — applier has no "
            f"branch for kind={kind!r}")
    except Exception as exc:
        log(f"  [easy-apply] text-Gemini apply error on "
            f"[{label_short!r}]: {exc}")
    return False


def _text_only_modal_gemini_qa(driver, applicant,
                                gemini_ask: Optional[Callable],
                                log) -> int:
    """Send the open Easy Apply modal's FULL VISIBLE TEXT plus every required
    field's metadata to Gemini in ONE text-only call (no screenshot, no SOM
    annotation), then apply Gemini's structured answers to the fields —
    overwriting any pre-filled wrong values. Returns the count of fields
    successfully applied.

    Replaces the SOM Tier 2 ping-pong path. User 2026-06-09 PM: "leave SOM
    u r not intelligent to solve that problem instead send the text of easy
    apply modal whole text to gemini" + "in the header it is written
    Additional questions and that section has unfilled fields to trigger
    text-only Gemini" + "send the whole visible text of Easy Apply modal to
    Gemini — the text in viewport".
    """
    if not gemini_ask:
        log("[easy-apply] text-only Gemini QA skipped — no gemini_ask")
        return 0
    try:
        _switch_to_easy_apply_form_context(driver)
    except Exception as _ctx_exc:
        log(f"[easy-apply] text-only Gemini QA context recovery skipped: {_ctx_exc}")
    modal_text = ""
    try:
        modal_text = _visible_modal_text(driver) or ""
    except Exception:
        modal_text = ""
    if not modal_text:
        log("[easy-apply] text-only Gemini QA skipped — modal text empty")
        return 0
    fields = _inventory_modal_required_fields(driver)
    deterministic_applied = 0
    gemini_fields: list[dict] = []
    for f in fields:
        label = f.get("label", "")
        opts = f.get("options") or []
        local_answer = (
            _profile_demographic_answer(label, applicant, options=opts)
            or _education_completion_answer(label, applicant)
            or _answer_for_question(label, applicant)
            or (_text_for_label(label, applicant)
                if f.get("kind") in ("text", "textarea") else "")
        )
        if local_answer:
            cur = (f.get("current_value") or "").strip()
            if cur and (cur.lower() == local_answer.lower()
                        or _option_matches_answer(cur, local_answer)):
                deterministic_applied += 1  # already holds the right answer
                continue
            if _apply_gemini_answer_to_field(
                    driver, f, local_answer, log, applicant=applicant):
                deterministic_applied += 1
                continue
            # Local answer exists but FAILED to apply (markup variant the
            # CDP applier couldn't drive). Fall through to Gemini instead
            # of silently dropping the field — this was returning 0 and
            # escalating to SOM without ever consulting Gemini
            # (user 2026-06-10: "q/a before SOM not working").
        gemini_fields.append(f)
    if deterministic_applied:
        log(f"[easy-apply] text-QA prefilled "
            f"{deterministic_applied} applicant.json-owned field(s) "
            f"before Gemini")
    fields = gemini_fields
    if not fields and deterministic_applied:
        log("[easy-apply] text-only Gemini QA skipped: no "
            "Gemini-needed fields remain")
        return deterministic_applied
    if not fields:
        log("[easy-apply] text-only Gemini QA skipped — no required fields")
        return 0
    # Applicant facts block — broad enough to cover the screening questions
    # the user has seen so far (commute, onsite, YoE, visa/sponsor, etc.).
    facts: list[str] = []
    for key in ("name", "first_name", "last_name", "email", "phone",
                "current_university", "current_degree", "degree_level",
                "graduation_month", "graduation_year", "gpa",
                "visa_status", "citizenship", "languages",
                "location", "city", "state", "country", "address",
                "willing_to_relocate", "willing_to_travel",
                "remote_preference", "onsite_preference",
                "years_experience", "yoe", "skills", "linkedin", "github",
                "portfolio", "salary_expectation", "available_start_date"):
        v = _profile_lookup(applicant, key)
        if v:
            facts.append(f"  • {key}: {v}")
    facts_block = "\n".join(facts) if facts else "  (no profile facts found)"
    lines = [
        "You are answering ALL required questions in an OPEN LinkedIn Easy",
        "Apply modal. Below is the modal's full visible text and every",
        "REQUIRED field. Decide the CORRECT answer for EVERY field based on",
        "the applicant facts. If a field is PRE-FILLED with a wrong value,",
        "supply the correct value — your answer OVERWRITES the current one.",
        "",
        # 2026-06-10 hang fix: 4000 → 1500 (same reasoning as the
        # screenshot-QA prompt — the field list below is authoritative).
        "=== MODAL VISIBLE TEXT (truncated) ===",
        modal_text[:1500],
        "",
        f"=== REQUIRED FIELDS ({len(fields)}) ===",
    ]
    for i, f in enumerate(fields, 1):
        cur = (f.get("current_value") or "").strip() or "(empty)"
        opts_list = f.get("options") or []
        opts = ", ".join(opts_list) if opts_list else "(free text)"
        lines.append(
            f"  [{i}] kind={f['kind']} label={f['label']!r} "
            f"current={cur!r} options=[{opts}]")
    lines += [
        "",
        "=== APPLICANT FACTS ===",
        facts_block,
        "",
        "SELECTION-OPTIMIZING RULE:",
        "  - Answer ALL listed fields in this single response; do not answer only one question.",
        "  - Answer truthfully from applicant facts, but when the applicant is flexible, choose the answer that maximizes selection chances.",
        "  - For onsite / on-site / in-person / office-setting work comfort or availability, answer Yes.",
        "",
        "EDUCATION COMPLETION HARD RULE:",
        "  - Applicant HAS completed Bachelor's Degree / B.Tech: answer Yes.",
        "  - Applicant is currently pursuing Master's: answer No to completed Master's.",
        "  - Applicant has NOT completed PhD: answer No.",
        "  - A current Master's student HAS completed Bachelor's; never answer No for Bachelor's completion.",
        "",
        "CURRENT STUDENT STATUS HARD RULE:",
        "  - Applicant is currently a Master's student; answer Yes to questions asking whether they are a current Master's student, recent graduate, final-year undergraduate, or graduating soon.",
        "  - Never answer No to current-student eligibility questions when applicant facts show current Master's enrollment.",
        "",
        "Reply with ONE LINE per field, EXACTLY this format:",
        "  [N]: <answer>",
        "Rules:",
        "  - For Yes/No questions reply 'Yes' or 'No'.",
        "  - For years-of-experience reply a digit string only.",
        "  - For select / radio with options, your answer MUST be one of the listed options.",
        "  - For text fields keep the answer ≤ 200 characters.",
        "  - If the current value is already correct, REPEAT it verbatim.",
        "  - If you genuinely cannot answer, reply '[N]: SKIP'.",
        "  - Output ONLY the [N]: lines — no preamble, no explanation, no markdown.",
    ]
    prompt = "\n".join(lines)
    try:
        reply = gemini_ask(prompt) or ""
    except Exception as exc:
        log(f"[easy-apply] text-only Gemini call raised: {exc}")
        return 0
    if not reply:
        log("[easy-apply] text-only Gemini returned empty reply")
        return 0
    applied = 0
    for raw in reply.splitlines():
        m = re.match(r"\s*\|?\s*\[?(\d+)\]?\s*(?:[\)\.:\-\|]|\s+)\s*(.+?)\s*\|?\s*$", raw)
        if not m:
            continue
        idx = int(m.group(1)) - 1
        ans = m.group(2).strip().strip("|").strip().strip('"').strip("'").strip()
        if not ans or ans.upper() == "SKIP":
            continue
        if not (0 <= idx < len(fields)):
            continue
        if _apply_gemini_answer_to_field(driver, fields[idx], ans, log,
                                         applicant=applicant):
            applied += 1
    log(f"[easy-apply] text-only Gemini applied {applied}/{len(fields)} "
        f"field(s) from 1 Gemini call")
    return applied


def _text_for_label(label: str, applicant) -> str:
    """Resolve a profile value for a text input by matching label keywords.
    Returns "" if no profile key matches — caller can then try the answer
    bank or Gemini. NO generic heuristics here (e.g. years-of-experience):
    those are job/technology-specific and belong in the Gemini-fallback
    branch where the question is asked accurately."""
    if not label:
        return ""
    ll = label.lower()
    for kw, pkey in _PROFILE_FIELD_KEYWORDS.items():
        if kw in ll:
            v = _profile_lookup(applicant, pkey)
            if v:
                return v
    return ""


# ──────────────────────────────────────────────────────────────────────────
# Field fillers
# ──────────────────────────────────────────────────────────────────────────

_YES_TOKENS = {"yes", "true", "1", "y"}
_NO_TOKENS = {"no", "false", "0", "n"}


def _label_for_input(driver, el: WebElement) -> str:
    """Best-effort label resolution: <label for=id> → wrapping <label> →
    aria-label → id. Never raises."""
    try:
        eid = (el.get_attribute("id") or "").strip()
        if eid:
            try:
                lbl = driver.find_element(By.CSS_SELECTOR, f"label[for='{eid}']")
                t = (lbl.text or "").strip()
                if t:
                    return t
            except Exception:
                pass
        aria = (el.get_attribute("aria-label") or "").strip()
        if aria:
            return aria
        return eid
    except Exception:
        return ""


def _fill_required_text_inputs(driver, applicant, log,
                               gemini_ask_with_ss: Optional[Callable] = None) -> int:
    """Fill every empty required text/number/tel input we can derive from
    applicant.json. Falls back to SOM-via-Gemini (modal screenshot +
    annotated boxes) for unknown questions — the older text-only
    confidence/SKIP path is no longer used here (user 2026-06-09).
    Returns the number of fields filled."""
    filled = 0
    # Text-only adapter for the inline-error retry below. (Bug fix
    # 2026-06-10: this previously referenced an undefined `gemini_ask`
    # name — the NameError was swallowed by the bare except, so the
    # error-correction retry NEVER ran.)
    gemini_text_ask = (
        (lambda p: gemini_ask_with_ss(p, ""))
        if gemini_ask_with_ss else None)
    try:
        inputs = driver.find_elements(
            By.CSS_SELECTOR,
            "input[required][type='text'], input[required][type='number'], "
            "input[required][type='tel'], "
            "input[aria-required='true'][type='text'], "
            "input[aria-required='true'][type='number'], "
            "input[aria-required='true'][type='tel']")
    except Exception:
        return 0
    for el in inputs:
        try:
            if not el.is_displayed():
                continue
            if (el.get_attribute("value") or "").strip():
                continue
            label = _label_for_input(driver, el)
            value = _text_for_label(label, applicant)
            value_from_gemini = False
            if not value:
                # Try answer-bank lookup for things like "years of experience".
                value = _answer_for_question(label, applicant)
            if not value:
                # SOM-via-Gemini fallback for genuinely unknown questions
                # (user 2026-06-09: screenshot + annotated boxes; no SKIP).
                value = _ask_gemini_via_som(
                    driver, gemini_ask_with_ss, label, "text", applicant,
                    log=log)
                value_from_gemini = bool(value)
            if not value:
                continue
            # Phone fields: digits only when the input id hints at a national
            # number, otherwise keep formatting.
            eid = (el.get_attribute("id") or "").lower()
            if "phonenumber-nationalnumber" in eid or "national-number" in eid:
                value = re.sub(r"[^\d]", "", value)
            if value_from_gemini:
                if _apply_gemini_answer_to_field(
                        driver,
                        {"kind": "text", "label": label,
                         "current_value": "", "_el": el},
                        value, log, applicant=applicant):
                    filled += 1
                continue
            try:
                el.clear()
            except Exception:
                pass
            el.send_keys(value)
            filled += 1
            log(f"  [easy-apply] filled text [{label[:40]!r}] <- {value[:30]!r}")
            # Inline-error retry: give LinkedIn a moment to validate, then
            # check for an error message right next to this field. If one
            # is there, ask Gemini for a corrected answer with the error
            # text as context. Single retry per field.
            try:
                time.sleep(0.1)
                _err = _collect_inline_errors_for_field(driver, el)
                if _err and gemini_text_ask:
                    _retry_typed_field_on_error(
                        driver, el, question=label, original_answer=value,
                        inline_error=_err, applicant=applicant,
                        gemini_ask=gemini_text_ask, kind="text", log=log)
            except Exception:
                pass
        except Exception:
            continue
    return filled


def _select_non_default_option(el: WebElement) -> bool:
    """Pick the first non-empty option in a <select>. Returns True on change."""
    try:
        from selenium.webdriver.support.ui import Select
        s = Select(el)
        for opt in s.options:
            v = (opt.get_attribute("value") or "").strip()
            t = (opt.text or "").strip().lower()
            if not v:
                continue
            if t in ("", "select an option", "please select", "choose"):
                continue
            s.select_by_value(v)
            return True
    except Exception:
        return False
    return False


def _select_option_texts(el) -> list[str]:
    """Visible option texts of a <select>, minus the placeholder row — fed to
    the demographic resolver so it can pick the matching/decline option."""
    out: list[str] = []
    try:
        from selenium.webdriver.support.ui import Select
        for opt in Select(el).options:
            t = (opt.text or "").strip()
            if t and t.lower() not in (
                    "select an option", "please select", "choose", "select"):
                out.append(t)
    except Exception:
        pass
    return out


def _fill_required_selects(driver, applicant, log,
                           gemini_ask_with_ss: Optional[Callable] = None) -> int:
    """Fill required <select> dropdowns. Tries profile/answer lookup first,
    SOM-via-Gemini (modal screenshot + annotated boxes; user 2026-06-09
    replaced the text-only SKIP path with this) next, non-default option as
    last resort. Per user: ask Gemini for fields not answered by
    applicant.json BEFORE picking a random non-default option."""
    filled = 0
    try:
        # User 2026-06-12: scan ALL visible empty selects, not just
        # required ones — visa-status / sponsorship / country / EEO
        # dropdowns are frequently NOT marked required but ARE answerable
        # from applicant.json. We only ACT when an answer deterministically
        # resolves (or Gemini supplies one for a required field), so
        # non-required selects without a known answer are left untouched.
        selects = driver.find_elements(By.CSS_SELECTOR, "select")
    except Exception:
        return 0
    for el in selects:
        try:
            if not el.is_displayed():
                continue
            cur = (el.get_attribute("value") or "").strip().lower()
            if cur and cur not in ("", "select an option"):
                continue
            _is_required = bool(
                el.get_attribute("required")
                or (el.get_attribute("aria-required") or "").lower() == "true")
            label = _label_for_input(driver, el)
            # 1. Direct profile/answer lookup — demographic decline-first,
            #    then the full work-auth / sponsorship / answers-bank cascade.
            want = (_profile_demographic_answer(
                        label, applicant,
                        options=_select_option_texts(el))
                    or _answer_for_question(label, applicant)
                    or _text_for_label(label, applicant))
            # Non-required select with no deterministic answer: only let
            # Gemini decide it (no random non-default pick below).
            if not want and not _is_required:
                continue
            want_from_gemini = False
            # 2. SOM-via-Gemini fallback — pass the option list so Gemini's
            #    reply is constrained to a valid choice (user 2026-06-09:
            #    no more SKIP/low-confidence text path).
            if not want and gemini_ask_with_ss:
                try:
                    from selenium.webdriver.support.ui import Select
                    opts_text = []
                    for opt in Select(el).options:
                        t = (opt.text or "").strip()
                        if t and t.lower() not in ("select an option", "please select", "choose"):
                            opts_text.append(t)
                    if opts_text:
                        want = _ask_gemini_via_som(
                            driver, gemini_ask_with_ss, label, "select",
                            applicant, options=opts_text, log=log)
                        want_from_gemini = bool(want)
                except Exception:
                    pass
            picked = False
            if want_from_gemini and want:
                picked = _apply_gemini_answer_to_field(
                    driver,
                    {"kind": "select", "label": label,
                     "current_value": cur, "_el": el},
                    want, log, applicant=applicant)
            elif want:
                try:
                    from selenium.webdriver.support.ui import Select
                    s = Select(el)
                    wl = want.lower()
                    for opt in s.options:
                        ot = (opt.text or "").strip().lower()
                        ov = (opt.get_attribute("value") or "").strip().lower()
                        if ot == wl or ov == wl or wl in ot:
                            s.select_by_value(opt.get_attribute("value") or "")
                            picked = True
                            break
                except Exception:
                    pass
            # 3. Last-resort: pick a non-default option so the form doesn't
            #    block on a required dropdown we genuinely have no signal
            #    for. Mirrors LukasBures' final fallback. 2026-06-10: only
            #    when NO Gemini adapter exists — a blind pick on e.g. a
            #    sponsorship dropdown is a wrong-answer generator, and with
            #    Gemini wired in the screening-QA / SOM tiers will answer it
            #    properly on a later pass instead.
            if (not picked and not want and gemini_ask_with_ss is None
                    and _is_required):
                picked = _select_non_default_option(el)
            if picked:
                filled += 1
                log(f"  [easy-apply] filled select [{label[:40]!r}]")
        except Exception:
            continue
    return filled


def _fill_required_radios(driver, applicant, log,
                          gemini_ask_with_ss: Optional[Callable] = None) -> int:
    """Fill every radio group we can answer. 2026-06-10 speed rewrite:
    inventory-driven — ONE JS scan returns every group with its question,
    option labels, live handles and current selection; answers resolve
    applicant.json-first and apply via the scoped JS clicker in
    `_apply_gemini_answer_to_field` (which handles value/label match and
    the Yes/No fallback). Replaces the old triple walk (inventory + Selenium
    groups loop with per-radio label round-trips + duplicate inventory) that
    cost 15-30s per loop in live runs. SOM-via-Gemini still answers groups
    applicant.json doesn't cover; deterministic answers still overwrite
    wrong pre-filled selections."""
    filled = 0
    try:
        fields = [f for f in _inventory_modal_required_fields(
                      driver, include_optional=True)
                  if f.get("kind") == "radio"]
    except Exception as _inv_exc:
        log(f"  [easy-apply] radio inventory failed: {_inv_exc}")
        return 0
    for f in fields:
        try:
            opts = f.get("options") or []
            label = _canonical_demographic_label(f.get("label", ""), opts)
            current = (f.get("current_value") or "").strip()
            answer = (
                _profile_demographic_answer(label, applicant, options=opts)
                or _student_status_answer(label, applicant)
                or _education_completion_answer(label, applicant)
                or _answer_for_question(label, applicant)
            )
            if _norm_option_text(answer) in {"on", "off"}:
                answer = ""
            answer_from_gemini = False
            if not answer:
                if current:
                    continue  # already answered; nothing local to overwrite with
                if gemini_ask_with_ss and opts:
                    answer = _ask_gemini_via_som(
                        driver, gemini_ask_with_ss, label, "radio",
                        applicant, options=opts, log=log)
                    answer_from_gemini = bool(answer)
            if not answer:
                continue
            if current and (
                    _norm_option_text(current) == _norm_option_text(answer)
                    or _option_matches_answer(current, answer)):
                continue
            ff = dict(f)
            ff["label"] = label
            if _apply_gemini_answer_to_field(
                    driver, ff, answer, log, applicant=applicant):
                filled += 1
                src = " (gemini)" if answer_from_gemini else ""
                log(f"  [easy-apply] filled radio [{label[:50]!r}] "
                    f"<- {answer!r}{src}")
        except Exception:
            continue
    return filled


def _click_radio_via_label(group: WebElement, radio: WebElement, rid: str) -> None:
    """LinkedIn's radios are usually visually hidden — the clickable target is
    the wrapping <label>. Try that first, fall back to JS-clicking the radio."""
    if rid:
        try:
            lab = group.find_element(By.CSS_SELECTOR, f"label[for='{rid}']")
            lab.click()
            return
        except Exception:
            pass
    try:
        radio.click()
    except Exception:
        try:
            radio.parent.execute_script("arguments[0].click();", radio)
        except Exception:
            pass


def _cdp_describe_attrs(driver, node_id: int) -> dict:
    """Return attribute dict for a CDP nodeId (id/name/aria-label/accept etc)."""
    try:
        d = driver.execute_cdp_cmd("DOM.describeNode", {"nodeId": node_id}) or {}
        attrs_list = (d.get("node") or {}).get("attributes") or []
        # attributes is a flat list: [name, value, name, value, ...]
        out = {}
        for i in range(0, len(attrs_list) - 1, 2):
            out[attrs_list[i].lower()] = attrs_list[i + 1]
        return out
    except Exception:
        return {}


def _classify_file_input_kind(attrs: dict) -> Optional[str]:
    """Inspect a file input's attributes (id / name / aria-label / accept /
    aria-labelledby / class / data-*) and return 'resume' / 'cover letter' /
    'transcript' / None. User 2026-06-09: "find input file and see whether
    it is for resume, cover letter or transcript and then accordingly upload
    that" — no button clicks needed."""
    haystack = " ".join([
        attrs.get("id", ""),
        attrs.get("name", ""),
        attrs.get("aria-label", ""),
        attrs.get("aria-labelledby", ""),
        attrs.get("placeholder", ""),
        attrs.get("accept", ""),
        attrs.get("class", ""),
        attrs.get("data-test-text-selectable-option__label", ""),
        attrs.get("data-test-file-upload-input", ""),
        attrs.get("title", ""),
    ]).lower()
    if not haystack.strip():
        return None
    # Transcript first (more specific) so "transcript" never gets caught by
    # the generic resume/cv branch.
    if "transcript" in haystack:
        return "transcript"
    if "cover" in haystack:
        return "cover letter"
    if any(k in haystack for k in (
            "resume", "cv", "curriculum", "upload-resume", "resume-upload")):
        return "resume"
    return None


def _cdp_get_modal_scope_node_id(driver) -> Optional[int]:
    """Resolve `window.__easy_apply_scope_el` (the Easy Apply modal root set
    earlier in the apply flow) to a CDP nodeId so we can scope subsequent
    `DOM.querySelectorAll` calls to inside the modal only.

    User 2026-06-09: "the upload logic is not working — showing every past
    uploaded resume etc on LinkedIn. Earlier it only showed 2-3 recently
    uploaded resumes and an upload button on the Easy Apply modal." Cause:
    `DOM.querySelectorAll` from document root was matching file inputs in
    LinkedIn's account-level resume manager (which lists every past upload),
    not just the modal's slot. Scoping to the modal node fixes it.

    Returns the nodeId of the modal, or None if the pin isn't set.
    """
    try:
        rt = driver.execute_cdp_cmd("Runtime.evaluate", {
            "expression": "window.__easy_apply_scope_el || null",
            "returnByValue": False,
        }) or {}
        result = rt.get("result") or {}
        obj_id = result.get("objectId")
        if not obj_id:
            return None
        rn = driver.execute_cdp_cmd("DOM.requestNode", {"objectId": obj_id}) or {}
        nid = rn.get("nodeId")
        # Release the JS handle so it doesn't leak.
        try:
            driver.execute_cdp_cmd("Runtime.releaseObject", {"objectId": obj_id})
        except Exception:
            pass
        return nid if isinstance(nid, int) and nid > 0 else None
    except Exception:
        return None


def _cdp_find_all_file_inputs(driver) -> list[int]:
    """Return CDP nodeIds of every input[type=file] INSIDE the Easy Apply
    modal scope (pierces shadow DOM + iframes). Falls back to the document
    root only when no modal scope is pinned.

    Scoping the query is what stopped the bot from uploading to LinkedIn's
    account-level resume manager (which exposes every past upload).
    """
    try:
        # Prefer the modal-scoped query (single CDP round-trip).
        modal_nid = _cdp_get_modal_scope_node_id(driver)
        if modal_nid:
            result = driver.execute_cdp_cmd("DOM.querySelectorAll", {
                "nodeId": modal_nid,
                "selector": "input[type='file']",
            }) or {}
            ids = list(result.get("nodeIds") or [])
            if ids:
                return ids
            # Empty inside the pinned scope — fall through to document-wide
            # search only if the modal genuinely has no inputs yet (caller
            # then click-materializes via _upload_document_from_widget).
            return []
        # Last resort: document root (only used when the pin isn't set yet).
        doc = driver.execute_cdp_cmd(
            "DOM.getDocument", {"depth": -1, "pierce": True})
        root_id = (doc.get("root") or {}).get("nodeId")
        if not root_id:
            return []
        result = driver.execute_cdp_cmd("DOM.querySelectorAll", {
            "nodeId": root_id,
            "selector": "input[type='file']",
        }) or {}
        return list(result.get("nodeIds") or [])
    except Exception:
        return []


def _select_uploaded_doc_in_picker(driver, path: str, kind: str, log,
                                    max_scroll_passes: int = 6) -> bool:
    """After a successful CDP upload, click the radio/card for the file we
    just uploaded in LinkedIn's resume/cover-letter picker.

    User 2026-06-09 (evening): "when deterministic approach upload then
    scroll down until all past resumes if upload was for resume / cover /
    transcript is finished — till then scroll". Strategy is now LINEAR scan
    of the entire picker:
      1. Scroll picker to TOP.
      2. Search for the just-uploaded filename in the current viewport.
      3. If found → click the radio / card → done.
      4. If not found → scroll DOWN by ~80% of the picker's clientHeight.
      5. Repeat until either a hit OR the picker can't scroll further
         (we've reached the bottom).
    2026-06-10: cap dropped 30 → 6 passes and ONLY picker-sized containers
    (clientHeight ≤ 85% of viewport) are scrolled. The visibility check in
    the scan is display/size-based, not viewport-based, so scrolling never
    reveals new DOM matches unless the list is lazily rendered — the old
    30-pass loop was walking the entire page scroll (live log: "scanned 18
    viewports", ~6s wasted) whenever the Easy Apply scope was page-sized.

    Two-pass filename match: full filename first (so cover-letter doesn't
    pick the resume card with the same prefix), then 24-char truncated
    prefix (LinkedIn's UI truncates long filenames).
    """
    if not path or not os.path.exists(path):
        return False
    filename = os.path.basename(path)
    stem = os.path.splitext(filename)[0].lower()
    needle = stem[:24]  # LinkedIn truncates long filenames in the UI
    # ── Reset picker scroll to TOP before linear scan ────────────────────
    try:
        driver.execute_script(r"""
            var scope = window.__easy_apply_scope_el || document.body;
            var cands = scope.querySelectorAll('*');
            var maxH = window.innerHeight * 0.85;
            for (var i = 0; i < cands.length; i++) {
                try {
                    var n = cands[i];
                    if (n.clientHeight > maxH) continue;
                    var s = getComputedStyle(n);
                    var oy = s.overflowY || s.overflow || '';
                    if ((oy === 'auto' || oy === 'scroll')
                            && n.scrollHeight > n.clientHeight + 4) {
                        n.scrollTop = 0;
                    }
                } catch(e){}
            }
        """)
        time.sleep(0.1)
    except Exception:
        pass
    _last_scroll_tops: list = []
    for attempt in range(max_scroll_passes):
        try:
            picked = driver.execute_script(r"""
                var needle = arguments[0];
                var fullName = arguments[1];
                var scope = window.__easy_apply_scope_el || document.body;
                function txt(el) {
                    return ((el && (el.innerText || el.textContent)) || '')
                        .toLowerCase().replace(/\s+/g, ' ').trim();
                }
                function visible(el){
                    if (!el) return false;
                    try {
                        var s = getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden') return false;
                        var r = el.getBoundingClientRect();
                        return r.width >= 6 && r.height >= 6;
                    } catch(e){ return false; }
                }
                var items = scope.querySelectorAll(
                    'li, [role="listitem"], '
                    + '[class*="resume-card" i], [class*="document-card" i], '
                    + '[class*="upload-card" i], [class*="resume-pill" i], '
                    + '[class*="ResumePicker" i] *, '
                    + 'div[class*="item" i], section[class*="item" i]'
                );
                var nameLc = fullName.toLowerCase();
                // Pass 1: prefer items whose text contains the FULL filename
                // (most specific). Pass 2: fall back to prefix match. Two
                // passes so cover letter / resume with the same truncated
                // prefix don't collide — the kind-specific suffix wins when
                // the modal shows enough of the filename.
                var passes = [nameLc, needle];
                for (var pass = 0; pass < passes.length; pass++) {
                    var key = passes[pass];
                    for (var i = 0; i < items.length; i++) {
                        var item = items[i];
                        if (!visible(item)) continue;
                        var t = txt(item);
                        if (!t || t.length > 1000) continue;
                        if (t.indexOf(key) === -1) continue;
                        // Try a radio first.
                        var radio = item.querySelector(
                            'input[type="radio"], [role="radio"], button[role="radio"]');
                        if (radio) {
                            try { radio.scrollIntoView({block:'center', behavior:'instant'}); } catch(e){}
                            try { radio.click(); return 'radio'; } catch(e){}
                            try {
                                radio.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true}));
                                return 'radio_event';
                            } catch(e){}
                        }
                        // Otherwise click the item itself.
                        try { item.scrollIntoView({block:'center', behavior:'instant'}); } catch(e){}
                        try { item.click(); return 'item'; } catch(e){}
                        try {
                            item.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true}));
                            return 'item_event';
                        } catch(e){}
                    }
                }
                // Generic fallback: the card markup didn't match the item
                // selectors above. Find the DEEPEST visible element whose
                // text contains the filename, climb to a card-ish ancestor,
                // and click its radio (or the ancestor itself).
                for (var pass2 = 0; pass2 < passes.length; pass2++) {
                    var key2 = passes[pass2];
                    var all = scope.querySelectorAll('*');
                    for (var k = 0; k < all.length; k++) {
                        var el = all[k];
                        if (!visible(el)) continue;
                        var t2 = txt(el);
                        if (!t2 || t2.length > 300) continue;
                        if (t2.indexOf(key2) === -1) continue;
                        // Skip if a child also contains it (want the deepest).
                        var deeper = false;
                        for (var c = 0; c < el.children.length; c++) {
                            if (txt(el.children[c]).indexOf(key2) !== -1) { deeper = true; break; }
                        }
                        if (deeper) continue;
                        var card = el.closest('li,label,[role="listitem"],[role="radio"]')
                                   || el.parentElement || el;
                        var radio2 = card.querySelector(
                            'input[type="radio"], [role="radio"], button[role="radio"]');
                        if (!radio2 && card.parentElement) {
                            radio2 = card.parentElement.querySelector(
                                'input[type="radio"], [role="radio"], button[role="radio"]');
                        }
                        var target = radio2 || card;
                        try { target.scrollIntoView({block:'center', behavior:'instant'}); } catch(e){}
                        try { target.click(); return 'deep_text'; } catch(e){}
                        try {
                            target.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true}));
                            return 'deep_text_event';
                        } catch(e){}
                    }
                }
                return '';
            """, needle, filename)
            if picked:
                log(f"  [easy-apply] selected uploaded {kind} in picker via {picked} "
                    f"(attempt {attempt + 1})")
                return True
        except Exception as _exc:
            log(f"  [easy-apply] picker-select JS error ({kind}): {_exc}")
            return False
        # Not found in current viewport — scroll DOWN by ~80% of the
        # picker's clientHeight, then look again. Repeat until we hit a
        # scroll position we've already seen (= bottom of the list).
        try:
            scroll_state = driver.execute_script(r"""
                var scope = window.__easy_apply_scope_el || document.body;
                function findAllScrollables(root){
                    var cands = root.querySelectorAll('*');
                    var out = [];
                    var maxH = window.innerHeight * 0.85;
                    for (var i = 0; i < cands.length; i++) {
                        try {
                            var n = cands[i];
                            if (n.clientHeight > maxH) continue;  // page-level scroller, not a picker
                            var s = getComputedStyle(n);
                            var oy = s.overflowY || s.overflow || '';
                            if ((oy === 'auto' || oy === 'scroll')
                                    && n.scrollHeight > n.clientHeight + 4) {
                                out.push(n);
                            }
                        } catch(e){}
                    }
                    return out;
                }
                var scs = findAllScrollables(scope);
                var states = [];
                for (var i = 0; i < scs.length; i++) {
                    var sc = scs[i];
                    try {
                        var step = Math.max(80, Math.floor(sc.clientHeight * 0.8));
                        var before = sc.scrollTop;
                        sc.scrollTop = Math.min(
                            sc.scrollHeight - sc.clientHeight,
                            sc.scrollTop + step);
                        states.push({before: before, after: sc.scrollTop,
                                     max: sc.scrollHeight - sc.clientHeight});
                    } catch(e){}
                }
                return states;
            """) or []
            # Hit-bottom detection: all scroll containers stayed at their
            # max position (scrollTop equals scrollHeight - clientHeight),
            # i.e. no movement on this iteration. Bail out.
            _moved_any = False
            for st in scroll_state:
                if isinstance(st, dict) and st.get("after", 0) > st.get("before", 0):
                    _moved_any = True
                    break
            if not _moved_any:
                # Covers both "hit bottom" and "no picker-sized scrollable
                # exists at all" — scrolling can't reveal anything new.
                log(f"  [easy-apply] picker scroll exhausted — {kind} "
                    f"file {filename!r} not found "
                    f"(scanned {attempt + 1} viewport(s))")
                return False
        except Exception:
            pass
        time.sleep(0.12)
    log(f"  [easy-apply] could NOT select {kind} in picker — filename "
        f"{filename!r} not visible in modal list (hit max {max_scroll_passes} passes)")
    return False


def _cdp_upload_classified(driver, *,
                           resume_path: Optional[str] = None,
                           cover_letter_path: Optional[str] = None,
                           transcript_path: Optional[str] = None,
                           log=print,
                           uploaded_kinds: Optional[set[str]] = None) -> int:
    """Discover every input[type=file] in the DOM via CDP, classify each by
    its attributes, and upload the matching file directly to it. No UI clicks.

    User 2026-06-09: "no need to click the upload button — find input file
    and see whether it is for resume, cover letter or transcript and then
    accordingly upload that". This is the canonical implementation.

    Returns the number of new uploads completed this pass.
    """
    uploaded_kinds = uploaded_kinds if uploaded_kinds is not None else set()
    path_for = {
        "resume": resume_path,
        "cover letter": cover_letter_path,
        "transcript": transcript_path,
    }
    if not any(path_for.values()):
        return 0
    node_ids = _cdp_find_all_file_inputs(driver)
    if not node_ids:
        return 0
    n = 0
    # Pre-scan: classify every input first so we never set the resume file on
    # the cover-letter input by accident if the latter appears earlier.
    classified: dict[str, list[int]] = {"resume": [], "cover letter": [],
                                        "transcript": []}
    unknown_ids: list[int] = []
    for nid in node_ids:
        attrs = _cdp_describe_attrs(driver, nid)
        kind = _classify_file_input_kind(attrs)
        if kind in classified:
            classified[kind].append(nid)
        else:
            unknown_ids.append(nid)
    for kind, ids in classified.items():
        if kind in uploaded_kinds:
            continue
        path = path_for.get(kind)
        if not path or not os.path.exists(path):
            continue
        for nid in ids:
            try:
                driver.execute_cdp_cmd("DOM.setFileInputFiles", {
                    "files": [path],
                    "nodeId": nid,
                })
                log(f"  [easy-apply] CDP-uploaded {kind}: "
                    f"{os.path.basename(path)} (nodeId={nid})")
                uploaded_kinds.add(kind)
                n += 1
                # ── Post-upload: SELECT the just-uploaded file in the picker ──
                # LinkedIn shows a resume library after upload, with the
                # PREVIOUSLY-selected file still active. Without this step
                # the deterministic Next click submitted the old resume.
                # 800ms settle so the new card has time to render before we
                # scan the list for it.
                time.sleep(0.4)
                try:
                    _select_uploaded_doc_in_picker(driver, path, kind, log)
                except Exception as _sel_exc:
                    log(f"  [easy-apply] picker-select raised ({kind}): {_sel_exc}")
                break
            except Exception as _exc:
                log(f"  [easy-apply] CDP set on nodeId={nid} for {kind} "
                    f"raised: {_exc}")
                continue
    # If there's a generic (unclassified) input and we still need to upload
    # the resume, last-resort: drop the resume on the first unclassified
    # input. Resume is the most common single-input case.
    if "resume" not in uploaded_kinds and resume_path and os.path.exists(resume_path):
        for nid in unknown_ids:
            try:
                driver.execute_cdp_cmd("DOM.setFileInputFiles", {
                    "files": [resume_path],
                    "nodeId": nid,
                })
                log(f"  [easy-apply] CDP-uploaded resume (unclassified input): "
                    f"{os.path.basename(resume_path)} (nodeId={nid})")
                uploaded_kinds.add("resume")
                n += 1
                break
            except Exception:
                continue
    return n


def _cdp_upload_any_file_input(driver, path: str, kind: str, log,
                               selector_hint: str = "input[type='file']") -> bool:
    """Legacy single-file CDP upload — kept for the post-click polling path
    inside `_upload_document_from_widget`. New code should use
    `_cdp_upload_classified` which finds + classifies + uploads in one shot.

    Also modal-scoped (user 2026-06-09 — was hitting LinkedIn's account-level
    resume manager file input and dumping every past upload into the modal).
    """
    try:
        # Prefer modal-scoped search to avoid touching account-level inputs.
        scope_nid = _cdp_get_modal_scope_node_id(driver)
        if scope_nid:
            result = driver.execute_cdp_cmd("DOM.querySelectorAll", {
                "nodeId": scope_nid,
                "selector": selector_hint,
            }) or {}
            node_ids = list(result.get("nodeIds") or [])
        else:
            doc = driver.execute_cdp_cmd(
                "DOM.getDocument", {"depth": -1, "pierce": True})
            root_id = (doc.get("root") or {}).get("nodeId")
            if not root_id:
                return False
            result = driver.execute_cdp_cmd("DOM.querySelectorAll", {
                "nodeId": root_id,
                "selector": selector_hint,
            }) or {}
            node_ids = list(result.get("nodeIds") or [])
        if not node_ids:
            return False
        for nid in node_ids:
            try:
                driver.execute_cdp_cmd("DOM.setFileInputFiles", {
                    "files": [path],
                    "nodeId": nid,
                })
                log(f"  [easy-apply] CDP-uploaded {kind}: {path} (nodeId={nid})")
                return True
            except Exception:
                continue
    except Exception as _exc:
        log(f"  [easy-apply] CDP upload error ({kind}): {_exc}")
    return False


def _force_show_file_input(driver, el) -> None:
    """LinkedIn hides the file input behind an `Upload …` label so the user
    only sees the styled button. Selenium 4 can `send_keys` to a hidden input
    but the Chromedriver in some versions still raises `element not interactable`
    when display:none. Inline-style override forces the input into the layout
    long enough for send_keys to succeed."""
    try:
        driver.execute_script(r"""
            var el = arguments[0];
            if (!el) return;
            try {
                el.style.display = 'block';
                el.style.visibility = 'visible';
                el.style.opacity = '1';
                el.style.height = el.style.width = 'auto';
                el.style.position = 'static';
                el.removeAttribute('hidden');
                el.disabled = false;
            } catch(e){}
        """, el)
    except Exception:
        pass


def _find_file_inputs_deep(driver, selector: str) -> list:
    """Fast deep scan for file inputs matching `selector` in current context.

    User 2026-06-09 live log: the previous version did Selenium frame-switching
    inside the upload polling loop, which took 6+ seconds per call (one frame
    switch ≈ 200-500ms, multiplied by tens of LinkedIn tracking iframes). Now
    we do ONE `driver.find_elements` against the current context — the CDP
    upload path (`_cdp_upload_any_file_input`) handles cross-iframe coverage
    via `DOM.querySelectorAll(pierce=True)` at a fraction of the cost.

    This keeps the polling loop tight: one JS round-trip per poll, no frame
    switching, no Selenium handle invalidation.
    """
    try:
        return driver.find_elements(By.CSS_SELECTOR, selector)
    except Exception:
        return []


def _upload_one(driver, selector: str, path: str, kind: str, log) -> bool:
    """Try every file input matching `selector` (across iframes) until one
    accepts the path. Returns True on the first success. Skips inputs that
    already have a value so reruns are idempotent.

    Hardening 2026-06-09 (user live-log report: "upload logic not working"):
      • Deep scan across all visible iframes, not just the current context.
      • Force-show hidden inputs (`display:none`/visibility:hidden) before
        send_keys — Chromedriver in some versions raises
        `element not interactable` on display:none even though Selenium 4
        normally allows it.
      • Verify the value was actually set before declaring success (post-check).
      • Log clear failure with selector + count when nothing accepted.
    """
    candidates = _find_file_inputs_deep(driver, selector)
    if not candidates:
        return False
    want_base = os.path.basename(path).lower() if path else ""
    for el in candidates:
        try:
            try:
                existing = el.get_attribute("value") or ""
            except Exception:
                existing = ""
            if existing:
                # User 2026-06-09 (evening) live log: cover-letter upload
                # falsely returned "already populated" because the
                # selector matched the RESUME input (which had the resume
                # path in `.value`). The old code treated ANY populated
                # input as success and added "cover letter" to
                # `uploaded_kinds`, so the real cover-letter input was
                # never touched. Fix: only call it idempotent when the
                # populated value's filename matches the file we're
                # actually trying to attach; otherwise this is the WRONG
                # input — skip it and try the next candidate.
                existing_base = os.path.basename(
                    existing.replace("\\", "/")).lower()
                if want_base and existing_base == want_base:
                    log(f"  [easy-apply] {kind} already has our file "
                        f"{want_base!r} (idempotent skip)")
                    return True
                log(f"  [easy-apply] {kind}: input already holds "
                    f"{existing_base!r} (not our {want_base!r}) — "
                    f"trying next input")
                continue
            _force_show_file_input(driver, el)
            try:
                el.send_keys(path)
            except Exception as _sk_exc:
                # Last-resort: drop the file via a synthetic DataTransfer.
                try:
                    driver.execute_script(r"""
                        var inp = arguments[0];
                        var p = arguments[1];
                        // Can't actually create a File from a path in JS — we just
                        // re-dispatch the change event in case the upload landed
                        // in a different input. The real fix is send_keys above.
                        try { inp.dispatchEvent(new Event('change', {bubbles:true})); } catch(e){}
                    """, el, path)
                except Exception:
                    pass
                log(f"  [easy-apply] send_keys failed on {kind} input: {_sk_exc}")
                continue
            # Verify the path actually landed.
            try:
                post = el.get_attribute("value") or ""
            except Exception:
                post = ""
            if post:
                log(f"  [easy-apply] uploaded {kind}: {path}")
                # Post-upload: select the just-uploaded file in the picker
                # so LinkedIn submits OUR file, not the previously-selected
                # one (user screenshot 2026-06-09).
                time.sleep(0.4)
                try:
                    _select_uploaded_doc_in_picker(driver, path, kind, log)
                except Exception as _sel_exc:
                    log(f"  [easy-apply] picker-select raised ({kind}): {_sel_exc}")
                return True
            # send_keys returned without error but value didn't stick — try next.
        except Exception:
            continue
    log(f"  [easy-apply] {kind} upload — found {len(candidates)} input(s) "
        f"but none accepted the file")
    return False


def _visible_modal_text(driver) -> str:
    try:
        return str(driver.execute_script(r"""
            var scope = window.__easy_apply_scope_el || document.body || document;
            // FAST PATH (2026-06-10): native innerText — runs once per loop
            // plus inside upload guards / Gemini asks; the recursive walk
            // cost hundreds of ms. Deep walk only when innerText is empty
            // (shadow-DOM SDUI variants).
            try {
                var fast = (scope.innerText || '');
                if (fast && fast.trim().length > 20) {
                    return fast.toLowerCase().replace(/\s+/g, ' ').trim();
                }
            } catch(e) {}
            function deepText(root) {
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    if (root.shadowRoot) t += deepText(root.shadowRoot);
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++) t += deepText(assigned[a]);
                    }
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e) {}
                return t;
            }
            return deepText(scope).toLowerCase().replace(/\s+/g, ' ').trim();
        """) or "")
    except Exception:
        return ""


def _is_final_review_or_submit_surface(driver, modal_text_lc: str = "") -> bool:
    """Return True when the modal is on the final Review/Submit surface."""
    text = (modal_text_lc or "").lower()
    if "review your application" in text or "submit application" in text:
        return True
    try:
        state = _detect_state_fast_any_context(driver)
        if state == State.SUBMIT:
            return True
    except Exception:
        pass
    try:
        return bool(driver.execute_script(r"""
            var scope = window.__easy_apply_scope_el || document.body || document;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 4 && r.height >= 4;
                } catch(e) { return false; }
            }
            var btns = scope.querySelectorAll(
                'button, [role="button"], input[type="submit"], input[type="button"]');
            for (var i = 0; i < btns.length; i++){
                if (!visible(btns[i])) continue;
                var txt = ((btns[i].innerText || btns[i].textContent || '') + ' ' +
                           (btns[i].getAttribute('aria-label') || '') + ' ' +
                           (btns[i].value || '')).toLowerCase();
                if (txt.indexOf('submit application') !== -1 ||
                        txt.trim() === 'submit' ||
                        txt.indexOf(' send application') !== -1) {
                    return true;
                }
            }
            return false;
        """))
    except Exception:
        pass
    return False


def _install_file_dialog_guard(driver) -> None:
    """Suppress the native OS file-picker before clicking an Upload widget.

    2026-06-10: clicking LinkedIn's "Upload resume" button fires
    `input.click()` which pops the Windows Open dialog — the file lands via
    send_keys/CDP anyway, so the dialog just sits open over the browser.
    A capture-phase listener that preventDefault()s clicks on
    input[type=file] stops the picker from opening while leaving the input
    fully usable for send_keys / DOM.setFileInputFiles."""
    try:
        driver.execute_script(r"""
            if (!window.__ea_file_dialog_guard) {
                window.__ea_file_dialog_guard = function(e){
                    var t = e.target;
                    if (t && t.tagName === 'INPUT'
                            && (t.type || '').toLowerCase() === 'file') {
                        e.preventDefault();
                    }
                };
                document.addEventListener(
                    'click', window.__ea_file_dialog_guard, true);
            }
        """)
    except Exception:
        pass


def _remove_file_dialog_guard(driver) -> None:
    try:
        driver.execute_script(r"""
            if (window.__ea_file_dialog_guard) {
                document.removeEventListener(
                    'click', window.__ea_file_dialog_guard, true);
                delete window.__ea_file_dialog_guard;
            }
        """)
    except Exception:
        pass


def _close_native_file_dialog(log=None) -> bool:
    """Close a stray Windows Open dialog if one slipped past the guard."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        closed = False
        # Only exact "Open" titles — a bare #32770 class match could hit an
        # unrelated app's dialog.
        for title in ("Open",):
            hwnd = user32.FindWindowW("#32770", title)
            if hwnd:
                user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
                closed = True
        if closed and log:
            log("  [easy-apply] closed stray native file-picker dialog")
        return closed
    except Exception:
        return False


def _click_upload_button_for_kind(driver, kind: str) -> bool:
    words = {
        "resume": ("upload resume", "replace resume", "add resume"),
        "cover letter": ("upload cover", "add cover", "replace cover"),
        "transcript": ("upload transcript", "add transcript", "replace transcript"),
    }.get(kind, (f"upload {kind}",))
    _install_file_dialog_guard(driver)
    try:
        return bool(driver.execute_script(r"""
            var words = arguments[0].map(function(w){ return w.toLowerCase(); });
            var scope = window.__easy_apply_scope_el || document.body || document;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 20 && r.height >= 14;
                } catch(e) { return false; }
            }
            function deepText(root) {
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    if (root.shadowRoot) t += deepText(root.shadowRoot);
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++) t += deepText(assigned[a]);
                    }
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e) {}
                return t;
            }
            function deepQueryAll(root, sel) {
                var out = [];
                if (!root) return out;
                try { out = out.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                try {
                    if (root.shadowRoot) {
                        out = out.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                        for (var i = 0; i < root.shadowRoot.children.length; i++)
                            out = out.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                    }
                    if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                        var assigned = root.assignedElements ? root.assignedElements() : [];
                        for (var a = 0; a < assigned.length; a++)
                            out = out.concat(deepQueryAll(assigned[a], sel));
                    }
                    for (var j = 0; j < root.children.length; j++)
                        out = out.concat(deepQueryAll(root.children[j], sel));
                } catch(e) {}
                return out;
            }
            var cands = deepQueryAll(scope, 'button, [role="button"], label, a');
            for (var i = 0; i < cands.length; i++) {
                var el = cands[i];
                if (!visible(el)) continue;
                var text = (deepText(el) + ' ' + (el.getAttribute('aria-label') || ''))
                    .toLowerCase().replace(/\s+/g, ' ').trim();
                for (var w = 0; w < words.length; w++) {
                    if (text.indexOf(words[w]) !== -1) {
                        try { el.scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}
                        try { el.click(); } catch(e) {
                            try {
                                el.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
                            } catch(e2) { return false; }
                        }
                        return true;
                    }
                }
            }
            return false;
        """, list(words)))
    except Exception:
        return False


def _upload_document_from_widget(driver, path: Optional[str], kind: str,
                                 log) -> bool:
    """Upload from LinkedIn's card-style document picker.

    The file input is frequently hidden or created only after clicking the
    visible "Upload resume/cover/transcript" button, so the plain selector
    upload path is not enough.

    Hardening 2026-06-09 (user live log: clicked but file never landed):
      • Try kind-specific selector FIRST (catches the case where the file
        input exists but has a non-generic `type=file` ancestor that the bare
        `input[type=file]` selector also matches).
      • Deeper iframe scan via `_find_file_inputs_deep`.
      • Longer post-click deadline (4.0 → 6.0 s) since LinkedIn sometimes
        mounts the input lazily, especially under split-screen layout.
      • Tighter poll (150 → 80 ms) so we react the instant the input appears.
    """
    if not path or not os.path.exists(path):
        return False
    text = _visible_modal_text(driver)
    basename = os.path.basename(path).lower()
    if basename and basename in text:
        log(f"  [easy-apply] {kind} already selected: {os.path.basename(path)}")
        return True
    if kind == "resume" and "resume" not in text:
        return False
    if kind == "cover letter" and "cover" not in text:
        return False
    if kind == "transcript" and "transcript" not in text:
        return False

    # Pick the kind-specific selector so we don't shove the resume into the
    # transcript input on a page that has both file pickers visible at once.
    kind_sel = {
        "resume": _RESUME_INPUT_SEL,
        "cover letter": _COVER_INPUT_SEL,
        "transcript": _TRANSCRIPT_INPUT_SEL,
    }.get(kind, "input[type='file']")

    # ── CDP backend pass FIRST (user 2026-06-09 ask) ──────────────────────
    # DOM.setFileInputFiles works on ANY input[type=file] in the DOM tree —
    # hidden, off-screen, inside iframes, inside shadow DOM. Zero UI clicks.
    # 2026-06-10: the GENERIC input[type=file] selector is resume-only.
    # `_cdp_upload_any_file_input` writes to the FIRST matching input without
    # checking its current value, so letting cover letter / transcript use it
    # on a single-input form would OVERWRITE the just-uploaded resume.
    if _cdp_upload_any_file_input(driver, path, kind, log, selector_hint=kind_sel):
        return True
    if kind == "resume" and _cdp_upload_any_file_input(
            driver, path, kind, log, selector_hint="input[type='file']"):
        return True

    # ── Selenium pre-click pass ────────────────────────────────────────────
    # (_upload_one is value-guarded — it skips inputs already holding a
    # different file — so the generic selector is safe here.)
    if _upload_one(driver, kind_sel, path, kind, log):
        return True
    if _upload_one(driver, "input[type='file']", path, kind, log):
        return True

    # ── Click the visible "Upload …" widget to materialize the input ──────
    # The click-capture guard installed by _click_upload_button_for_kind
    # preventDefault()s the input's synthetic click so the native Windows
    # Open dialog doesn't pop (user 2026-06-10: "it opened file explorer
    # when uploading resume"). Guard removed + stray dialog closed in the
    # finally below.
    clicked = _click_upload_button_for_kind(driver, kind)
    try:
        if clicked:
            log(f"  [easy-apply] clicked upload control for {kind}")
        else:
            log(f"  [easy-apply] could NOT click upload control for {kind} "
                f"(visible button not found)")
            # Even without a visible button, CDP may still find a
            # freshly-mounted input — one last try before giving up.
            if _cdp_upload_any_file_input(driver, path, kind, log,
                                          selector_hint="input[type='file']"):
                return True
            return False

        # ── Post-click polling: CDP first (fastest), Selenium fallback ────
        deadline = time.time() + 2.5  # was 6.0 — CDP is instant when an input exists
        poll_count = 0
        while time.time() < deadline:
            poll_count += 1
            if _cdp_upload_any_file_input(driver, path, kind, log,
                                          selector_hint=kind_sel):
                return True
            # Generic input[type=file] CDP is resume-only — it writes to the
            # first input without checking its value, so cover/transcript
            # here would overwrite the just-uploaded resume. (_upload_one is
            # value-guarded, so its generic pass below stays for all kinds.)
            if kind == "resume" and _cdp_upload_any_file_input(
                    driver, path, kind, log,
                    selector_hint="input[type='file']"):
                return True
            if _upload_one(driver, kind_sel, path, kind, log):
                return True
            if _upload_one(driver, "input[type='file']", path, kind, log):
                return True
            time.sleep(0.05)
        log(f"  [easy-apply] {kind} upload TIMED OUT after click "
            f"(no file input materialized within 2.5s, {poll_count} polls)")
        return False
    finally:
        _remove_file_dialog_guard(driver)
        _close_native_file_dialog(log)


def _upload_files(driver, resume_path: Optional[str],
                  cover_letter_path: Optional[str],
                  transcript_path: Optional[str],
                  log,
                  uploaded_kinds: Optional[set[str]] = None,
                  widget_failed: Optional[set] = None) -> int:
    """Deterministic 3-file upload: resume + cover letter + transcript.

    `widget_failed` (2026-06-10): caller-owned per-step memo of kinds whose
    widget-click fallback already failed on THIS modal step. The full widget
    cascade (2 CDP scans + 2 Selenium scans + button hunt + 2.5s poll) was
    re-running identically every loop for forms that simply have no cover
    letter input. The cheap classified-CDP pass still runs every call so a
    late-mounting input is never missed; only the expensive widget fallback
    is skipped. The caller clears the memo when the step advances.

    2026-06-09 rewrite (user: "no need to click the upload button — find
    input file and see whether it is for resume / cover letter / transcript
    and accordingly upload"):
      • CDP-discover EVERY input[type=file] in the DOM (pierces iframes +
        shadow DOM) in ONE call.
      • For each input, classify by id/name/aria-label/accept attributes.
      • Upload the matching file directly via `DOM.setFileInputFiles`. No
        button clicks. No widget materialization. No polling.
      • Legacy widget-click path remains as a last-ditch fallback ONLY when
        the CDP scan finds zero file inputs at all.
    """
    uploaded_kinds = uploaded_kinds if uploaded_kinds is not None else set()
    # Primary path: pure CDP, attribute-classified, no clicks.
    n = _cdp_upload_classified(
        driver,
        resume_path=resume_path,
        cover_letter_path=cover_letter_path,
        transcript_path=transcript_path,
        log=log,
        uploaded_kinds=uploaded_kinds)

    # User 2026-06-09: "added little bit of delay as it goes so fast that
    # it skips cover letter upload". After each successful kind, give
    # LinkedIn time to render the next file input (the cover-letter widget
    # often mounts ~300-600ms after the resume one in the same step). Tunable
    # via AUTO_APPLY_EASY_PER_UPLOAD_DELAY_S (default 0.6).
    try:
        _per_upload_delay = float(os.environ.get(
            "AUTO_APPLY_EASY_PER_UPLOAD_DELAY_S", "0.6"))
    except Exception:
        _per_upload_delay = 0.6
    if n and _per_upload_delay > 0:
        time.sleep(_per_upload_delay)
        # After the delay, re-scan: a previously-empty cover-letter input
        # may have appeared once the resume upload settled.
        if not all(k in uploaded_kinds
                   for k in ("resume", "cover letter", "transcript")):
            _n2 = _cdp_upload_classified(
                driver,
                resume_path=resume_path,
                cover_letter_path=cover_letter_path,
                transcript_path=transcript_path,
                log=log,
                uploaded_kinds=uploaded_kinds)
            if _n2:
                n += _n2
                # Give the second wave its own settle so a third widget
                # (transcript) can render before we exit.
                time.sleep(_per_upload_delay)
                _n3 = _cdp_upload_classified(
                    driver,
                    resume_path=resume_path,
                    cover_letter_path=cover_letter_path,
                    transcript_path=transcript_path,
                    log=log,
                    uploaded_kinds=uploaded_kinds)
                if _n3:
                    n += _n3

    # Fallback: only used if CDP found NO file inputs in the entire DOM.
    # This happens on Easy Apply variants where the input is created lazily
    # only after the "Upload resume" button is clicked.
    widget_failed = widget_failed if widget_failed is not None else set()
    if not _cdp_find_all_file_inputs(driver):
        for _kind, _path in (("resume", resume_path),
                             ("cover letter", cover_letter_path),
                             ("transcript", transcript_path)):
            if _kind in uploaded_kinds or not _path:
                continue
            if _kind in widget_failed:
                continue  # already failed on this step; skip until step changes
            if _upload_document_from_widget(driver, _path, _kind, log):
                uploaded_kinds.add(_kind)
                n += 1
                if _per_upload_delay > 0:
                    time.sleep(_per_upload_delay)
            else:
                widget_failed.add(_kind)
    return n


def _uncheck_follow_company(driver, log) -> bool:
    """The submit step has a "Follow Company" checkbox checked by default —
    uncheck it via the label (LinkedIn hides the underlying input)."""
    try:
        cb = driver.find_element(By.ID, "follow-company-checkbox")
        if cb.is_selected():
            try:
                lab = driver.find_element(By.CSS_SELECTOR, "label[for='follow-company-checkbox']")
                lab.click()
            except Exception:
                driver.execute_script("arguments[0].click();", cb)
            log("  [easy-apply] unchecked Follow Company")
            return True
    except Exception:
        return False
    return False


_ALLOWED_EDU_KEYWORDS = (
    "arizona state", "asu", "amity",
)


_BLOCKED_EDU_KEYWORDS = (
    "columba",
    "columbus",
    "st. columba",
    "st columba",
    "st. columbus",
    "st columbus",
)


_ALLOWED_WORK_KEYWORDS = (
    "arizona state",
    "global futures",
    "remote mechanical tree operator",
    "rsrtechno",
    "rsr techno",
)


_BLOCKED_WORK_KEYWORDS = (
    "theoretical",
    "therotical",
    "theoritical",
)


def _claim_cleanup_for_easy_apply_step(driver, jid: str = "") -> bool:
    """Return True only the first time a job/form step reaches cleanup.

    The unified driver is re-entered after visual recovery. Without this guard,
    a work row created by that recovery can be mistaken for an old cached row
    and deleted immediately on the next deterministic pass.
    """
    try:
        step_signature = str(driver.execute_script(r"""
            var scope = window.__easy_apply_scope_el || document.body || document;
            if (!scope) return '';
            function clean(s) { return (s || '').replace(/\s+/g, ' ').trim().toLowerCase(); }
            var heading = scope.querySelector(
                'h1, h2, h3, [role="heading"], legend, [aria-current="step"]');
            var labels = Array.from(scope.querySelectorAll(
                'label, legend, input, textarea, select, [role="combobox"]'))
                .slice(0, 30)
                .map(function(el) {
                    return clean(el.innerText || el.getAttribute('aria-label') ||
                                 el.getAttribute('name') || el.getAttribute('placeholder'));
                })
                .filter(Boolean)
                .join('|');
            return clean(heading && (heading.innerText || heading.textContent)) + '::' + labels;
        """) or "")
    except Exception:
        step_signature = ""
    key = f"{jid or 'unknown-job'}::{step_signature or 'unknown-step'}"
    claimed = getattr(driver, "_codex_easy_apply_cleanup_steps", None)
    if not isinstance(claimed, set):
        claimed = set()
        setattr(driver, "_codex_easy_apply_cleanup_steps", claimed)
    if key in claimed:
        return False
    claimed.add(key)
    return True


def _clean_repeated_education_forms(
        driver, log,
        allowed_keywords: tuple[str, ...] = _ALLOWED_EDU_KEYWORDS,
        blocked_keywords: tuple[str, ...] = _BLOCKED_EDU_KEYWORDS) -> int:
    """Remove stale repeated form-builder education groups.

    LinkedIn can render education as editable repeated responses with a direct
    "Delete education" button. Keep ASU/Amity, delete known stale schools and
    invalid extra education rows that are blocking Review.
    """
    try:
        removed = int(driver.execute_script(r"""
            var ALLOWED = arguments[0].map(function(k){ return k.toLowerCase(); });
            var BLOCKED = arguments[1].map(function(k){ return k.toLowerCase(); });
            var scope = window.__easy_apply_scope_el || document.body || document;
            if (!scope) return 0;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 4 && r.height >= 4;
                } catch(e){ return false; }
            }
            function deepText(root){
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e){}
                return t;
            }
            function textOf(el){
                return deepText(el).toLowerCase().replace(/\s+/g, ' ').trim();
            }
            function hasAny(txt, words) {
                for (var i = 0; i < words.length; i++) {
                    if (words[i] && txt.indexOf(words[i]) !== -1) return true;
                }
                return false;
            }
            function confirmDeleteSoon() {
                // 2026-06-10: LinkedIn's new UI ships NATIVE <dialog> elements
                // (no role/aria-modal), and the confirm dialog mounts with an
                // animation — one 180ms shot missed it, leaving "Remove from
                // your application?" open on screen. Query native dialogs too
                // and retry at several delays. (Python-side
                // _confirm_remove_confirmation_dialog is the backstop.)
                function tryConfirm() {
                    var dialogs = document.querySelectorAll(
                        '[role="dialog"], [aria-modal="true"], dialog[open], dialog');
                    for (var di = dialogs.length - 1; di >= 0; di--) {
                        var dtxt = textOf(dialogs[di]);
                        if (dtxt.length > 600) continue;  // not a small confirm box
                        var bb = dialogs[di].querySelectorAll('button, [role="button"]');
                        for (var bi = 0; bi < bb.length; bi++) {
                            var bt = textOf(bb[bi]);
                            if (bt === 'delete' || bt === 'remove' || bt === 'yes' || bt === 'confirm') {
                                try { bb[bi].click(); return true; } catch(e){}
                            }
                        }
                    }
                    return false;
                }
                [180, 500, 950].forEach(function(ms){
                    setTimeout(function(){ tryConfirm(); }, ms);
                });
            }
            function findRepeatContainer(btn, needle) {
                var c = btn;
                for (var depth = 0; c && c !== scope && depth < 10; depth++, c = c.parentElement) {
                    if (!visible(c)) continue;
                    var txt = textOf(c);
                    if (txt.indexOf(needle) === -1) continue;
                    var hasForm = c.querySelector && c.querySelector('input, textarea, select, [role="combobox"]');
                    var looksEducation = /(school|university|college|institution|degree|field of study|dates attended|required)/.test(txt);
                    var r = c.getBoundingClientRect();
                    if ((hasForm || looksEducation) && r.height >= 70 && r.height <= window.innerHeight * 0.95) {
                        return c;
                    }
                }
                return null;
            }
            var buttons = scope.querySelectorAll('button, [role="button"]');
            var clicked = 0;
            var seen = [];
            function seenBtn(btn) {
                for (var i = 0; i < seen.length; i++) if (seen[i] === btn) return true;
                seen.push(btn); return false;
            }
            for (var bi = 0; bi < buttons.length; bi++) {
                var b = buttons[bi];
                if (!visible(b) || seenBtn(b)) continue;
                var bt = textOf(b) + ' ' + ((b.getAttribute('aria-label') || '').toLowerCase());
                if (bt.indexOf('delete education') === -1
                        && bt.indexOf('remove education') === -1
                        && bt.indexOf('delete this education') === -1) {
                    continue;
                }
                var group = findRepeatContainer(b, 'delete education') || findRepeatContainer(b, 'remove education');
                if (!group) continue;
                var txt = textOf(group);
                var isAllowed = hasAny(txt, ALLOWED);
                var isBlocked = hasAny(txt, BLOCKED);
                var hasValidation = /this field is required|required/.test(txt);
                if (isAllowed && !isBlocked) continue;
                if (!isBlocked && !hasValidation) continue;
                try { b.scrollIntoView({block:'center', behavior:'instant'}); } catch(e){}
                try {
                    b.click();
                    clicked++;
                    confirmDeleteSoon();
                } catch(e){}
            }
            return clicked;
        """, list(allowed_keywords), list(blocked_keywords)) or 0)
        if removed:
            log(f"  [easy-apply] repeated education cleaner removed {removed} "
                f"stale/invalid entry/entries")
        return removed
    except Exception as _exc:
        log(f"  [easy-apply] repeated education cleaner raised: {_exc}")
        return 0


def _clean_education_section(driver, log,
                              allowed_keywords: tuple[str, ...] = _ALLOWED_EDU_KEYWORDS
                              ) -> int:
    """Detect and remove unwanted education entries inside the Easy Apply
    Education step.

    User 2026-06-09: LinkedIn was caching a stale "St. Columbus" education
    entry that isn't in the user's LinkedIn profile but appears in the Easy
    Apply form. Real entries are Arizona State University + Amity. This
    helper scans the Education section, identifies each entry by its
    visible school text, and clicks the remove button on anything whose
    text doesn't match an allowed keyword.

    Approach (robust to LinkedIn's markup variants):
      1. Find the Education-labelled section inside the modal scope.
      2. Walk each top-level child card.
      3. Read the card's visible text.
      4. If the text contains NONE of `allowed_keywords`, click the card's
         delete button (or pencil → open dialog → Delete).
      5. Idempotent — running twice never removes an allowed entry.

    Returns the count of cards removed.
    """
    direct_removed = _clean_repeated_education_forms(
        driver, log, allowed_keywords=allowed_keywords)
    try:
        removed = int(driver.execute_script(r"""
            var ALLOWED = arguments[0].map(function(k){ return k.toLowerCase(); });
            var scope = window.__easy_apply_scope_el || document.body || document;
            if (!scope) return 0;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 4 && r.height >= 4;
                } catch(e){ return false; }
            }
            function deepText(root){
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e){}
                return t;
            }
            // Locate the Education section header inside the scope.
            var headers = scope.querySelectorAll
                ? scope.querySelectorAll('h1, h2, h3, h4, h5, h6, [role="heading"], legend, label, span, div')
                : [];
            var eduRoot = null;
            for (var i = 0; i < headers.length; i++) {
                var h = headers[i];
                if (!visible(h)) continue;
                var ht = (h.innerText || h.textContent || '').trim().toLowerCase();
                if (ht === 'education' || /^education\b/.test(ht)) {
                    // The cards live in the next sibling block or the parent
                    // form-section group. Climb to the nearest fieldset / section
                    // / grouping ancestor that wraps the cards.
                    var n = h, hops = 0;
                    while (n && n !== scope && hops < 6) {
                        if (n.nextElementSibling
                                && (n.nextElementSibling.querySelector
                                    ? n.nextElementSibling.querySelector('button, [role="button"]')
                                    : null)) {
                            eduRoot = n.parentElement || n.nextElementSibling;
                            break;
                        }
                        n = n.parentElement; hops++;
                    }
                    if (eduRoot) break;
                }
            }
            if (!eduRoot) return 0;
            // Iterate plausible card containers inside eduRoot.
            var cards = eduRoot.querySelectorAll(
                'li, [role="listitem"], '
                + '[class*="education" i] > div, '
                + '[class*="card" i], [class*="entity" i], '
                + 'fieldset > div, div[class*="item" i]'
            );
            // Deduplicate: a single LinkedIn card may match multiple selectors.
            var seen = [];
            function uniqueAdd(el){
                if (!el) return false;
                for (var k = 0; k < seen.length; k++) if (seen[k] === el) return false;
                seen.push(el); return true;
            }
            var removed = 0;
            for (var ci = 0; ci < cards.length; ci++) {
                var card = cards[ci];
                if (!visible(card)) continue;
                if (!uniqueAdd(card)) continue;
                var txt = deepText(card).toLowerCase().replace(/\s+/g, ' ').trim();
                if (!txt || txt.length < 6 || txt.length > 800) continue;
                // Must look like an education card — has school+date or school+degree.
                // Skip the "Add education" / empty state.
                if (!/(university|college|school|institute|academy|polytechnic)/.test(txt)) continue;
                // Allowed? Skip.
                var ok = false;
                for (var ak = 0; ak < ALLOWED.length; ak++) {
                    if (txt.indexOf(ALLOWED[ak]) !== -1) { ok = true; break; }
                }
                if (ok) continue;
                // Try direct delete buttons first.
                var delBtn = card.querySelector(
                    'button[aria-label*="delete" i], button[aria-label*="remove" i], '
                    + 'button[aria-label*="trash" i], button[title*="delete" i], '
                    + 'button[title*="remove" i], [data-test*="delete" i], '
                    + '[data-test*="remove" i]'
                );
                if (delBtn && visible(delBtn)) {
                    try { delBtn.scrollIntoView({block:'center', behavior:'instant'}); } catch(e){}
                    try { delBtn.click(); removed++; continue; } catch(e){}
                }
                // Otherwise: click the pencil/edit, then click Delete in the dialog.
                var editBtn = card.querySelector(
                    'button[aria-label*="edit" i], a[aria-label*="edit" i], '
                    + 'button[title*="edit" i], svg[aria-label*="edit" i], '
                    + '[class*="edit" i] button, [data-test*="edit" i]'
                );
                if (editBtn && visible(editBtn)) {
                    try { editBtn.scrollIntoView({block:'center', behavior:'instant'}); } catch(e){}
                    try { editBtn.click(); } catch(e){ continue; }
                    // Wait one rAF for the dialog to mount (synchronous JS, so
                    // we re-query immediately — works for synchronous edit
                    // dialogs; otherwise the Python caller will re-invoke).
                    var topLevelDialogs = document.querySelectorAll(
                        '[role="dialog"], [aria-modal="true"], dialog[open], dialog');
                    var foundDelete = false;
                    for (var di = topLevelDialogs.length - 1; di >= 0; di--) {
                        var d = topLevelDialogs[di];
                        if (!visible(d)) continue;
                        var dDel = d.querySelector(
                            'button[aria-label*="delete" i], button[aria-label*="remove" i], '
                            + 'button[data-test*="delete" i]'
                        );
                        if (!dDel) {
                            // Match by visible text "Delete" / "Remove".
                            var btns = d.querySelectorAll('button, [role="button"]');
                            for (var bi = 0; bi < btns.length; bi++) {
                                var bt = (btns[bi].innerText || btns[bi].textContent || '').trim().toLowerCase();
                                if (bt === 'delete' || bt === 'remove' || bt === 'delete this experience'
                                        || bt === 'delete entry' || bt === 'delete education') {
                                    dDel = btns[bi]; break;
                                }
                            }
                        }
                        if (dDel && visible(dDel)) {
                            try { dDel.click(); foundDelete = true; } catch(e){}
                            // Click any confirmation Yes/Delete in a possible
                            // confirmation dialog that mounts on top.
                            setTimeout(function(){
                                var conf = document.querySelectorAll(
                                    '[role="dialog"], [aria-modal="true"], dialog[open], dialog');
                                for (var ji = conf.length - 1; ji >= 0; ji--) {
                                    var c = conf[ji];
                                    var bb = c.querySelectorAll('button, [role="button"]');
                                    for (var bk = 0; bk < bb.length; bk++) {
                                        var bbt = (bb[bk].innerText || bb[bk].textContent || '').trim().toLowerCase();
                                        if (bbt === 'delete' || bbt === 'yes' || bbt === 'confirm') {
                                            try { bb[bk].click(); return; } catch(e){}
                                        }
                                    }
                                }
                            }, 250);
                            break;
                        }
                    }
                    if (foundDelete) { removed++; continue; }
                }
            }
            return removed;
        """, list(allowed_keywords)) or 0)
        if removed:
            log(f"  [easy-apply] education cleaner removed {removed} unwanted "
                f"entry/entries (kept only: {', '.join(allowed_keywords)})")
        return removed + direct_removed
    except Exception as _exc:
        log(f"  [easy-apply] education cleaner raised: {_exc}")
        return direct_removed


def _clean_work_experience_section(
        driver, log,
        blocked_keywords: tuple[str, ...] = _BLOCKED_WORK_KEYWORDS,
        allowed_keywords: tuple[str, ...] = _ALLOWED_WORK_KEYWORDS) -> int:
    """Remove stale repeated Easy Apply work-experience entries.

    The real resume-backed entries are ASU/Global Futures and RSRTechno. The
    user called out a stale "Theoretical..." work row; this only deletes rows
    with a visible Delete/Remove work-experience button and a blocked keyword.
    """
    try:
        removed = int(driver.execute_script(r"""
            var BLOCKED = arguments[0].map(function(k){ return k.toLowerCase(); });
            var ALLOWED = arguments[1].map(function(k){ return k.toLowerCase(); });
            var scope = window.__easy_apply_scope_el || document.body || document;
            if (!scope) return 0;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 4 && r.height >= 4;
                } catch(e){ return false; }
            }
            function deepText(root){
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e){}
                return t;
            }
            function textOf(el){
                return deepText(el).toLowerCase().replace(/\s+/g, ' ').trim();
            }
            function hasAny(txt, words) {
                for (var i = 0; i < words.length; i++) {
                    if (words[i] && txt.indexOf(words[i]) !== -1) return true;
                }
                return false;
            }
            function confirmDeleteSoon() {
                // 2026-06-10: LinkedIn's new UI ships NATIVE <dialog> elements
                // (no role/aria-modal), and the confirm dialog mounts with an
                // animation — one 180ms shot missed it, leaving "Remove from
                // your application?" open on screen. Query native dialogs too
                // and retry at several delays. (Python-side
                // _confirm_remove_confirmation_dialog is the backstop.)
                function tryConfirm() {
                    var dialogs = document.querySelectorAll(
                        '[role="dialog"], [aria-modal="true"], dialog[open], dialog');
                    for (var di = dialogs.length - 1; di >= 0; di--) {
                        var dtxt = textOf(dialogs[di]);
                        if (dtxt.length > 600) continue;  // not a small confirm box
                        var bb = dialogs[di].querySelectorAll('button, [role="button"]');
                        for (var bi = 0; bi < bb.length; bi++) {
                            var bt = textOf(bb[bi]);
                            if (bt === 'delete' || bt === 'remove' || bt === 'yes' || bt === 'confirm') {
                                try { bb[bi].click(); return true; } catch(e){}
                            }
                        }
                    }
                    return false;
                }
                [180, 500, 950].forEach(function(ms){
                    setTimeout(function(){ tryConfirm(); }, ms);
                });
            }
            function findRepeatContainer(btn) {
                var c = btn;
                for (var depth = 0; c && c !== scope && depth < 10; depth++, c = c.parentElement) {
                    if (!visible(c)) continue;
                    var txt = textOf(c);
                    if (!/(delete|remove).{0,30}(work|experience)|delete experience|remove experience/.test(txt)) continue;
                    var hasForm = c.querySelector && c.querySelector('input, textarea, select, [role="combobox"]');
                    var looksWork = /(company|title|employment|work experience|experience|dates employed|currently work|required)/.test(txt);
                    var r = c.getBoundingClientRect();
                    if ((hasForm || looksWork) && r.height >= 60 && r.height <= window.innerHeight * 0.95) {
                        return c;
                    }
                }
                return null;
            }
            var buttons = scope.querySelectorAll('button, [role="button"]');
            var clicked = 0;
            var seen = [];
            function seenBtn(btn) {
                for (var i = 0; i < seen.length; i++) if (seen[i] === btn) return true;
                seen.push(btn); return false;
            }
            for (var bi = 0; bi < buttons.length; bi++) {
                var b = buttons[bi];
                if (!visible(b) || seenBtn(b)) continue;
                var bt = textOf(b) + ' ' + ((b.getAttribute('aria-label') || '').toLowerCase());
                if (!/(delete|remove).{0,30}(work|experience)|delete experience|remove experience/.test(bt)) continue;
                var group = findRepeatContainer(b);
                if (!group) continue;
                var txt = textOf(group);
                var isAllowed = hasAny(txt, ALLOWED);
                var isBlocked = hasAny(txt, BLOCKED);
                // 2026-06-10: also delete non-allowed rows that are blocking
                // Review with empty required fields (mirrors the education
                // cleaner) — the stale "theoretical research" row sits at the
                // bottom with unfilled required dates.
                var hasValidation = /this field is required/.test(txt);
                if (isAllowed && !isBlocked) continue;
                if (!isBlocked && !hasValidation) continue;
                try { b.scrollIntoView({block:'center', behavior:'instant'}); } catch(e){}
                try {
                    b.click();
                    clicked++;
                    confirmDeleteSoon();
                } catch(e){}
            }
            return clicked;
        """, list(blocked_keywords), list(allowed_keywords)) or 0)
        if removed:
            log(f"  [easy-apply] work cleaner removed {removed} stale "
                f"entry/entries (blocked: {', '.join(blocked_keywords)})")
        return removed
    except Exception as _exc:
        log(f"  [easy-apply] work cleaner raised: {_exc}")
        return 0


def _confirm_remove_confirmation_dialog(driver, log, timeout_s: float = 2.0) -> bool:
    """Python-side backstop for the delete-entry confirmation dialog.

    After the cleaners click "Delete education" / "Delete experience",
    LinkedIn mounts a small "Remove from your application?" confirmation
    (new UI: a NATIVE <dialog> with Remove/Cancel). The in-JS setTimeout
    confirm can miss it (animation timing), leaving the dialog open and
    blocking the whole step — poll from Python and click Remove/Delete.
    Never clicks Cancel; only acts on small confirm boxes, not the Easy
    Apply modal itself.
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            clicked = bool(driver.execute_script(r"""
                var dialogs = document.querySelectorAll(
                    '[role="dialog"], [aria-modal="true"], dialog[open], dialog');
                for (var di = dialogs.length - 1; di >= 0; di--) {
                    var d = dialogs[di];
                    var r;
                    try { r = d.getBoundingClientRect(); } catch(e) { continue; }
                    if (r.width < 100 || r.height < 60) continue;
                    var txt = ((d.innerText || '')).toLowerCase()
                        .replace(/\s+/g, ' ').trim();
                    if (!txt || txt.length > 600) continue;  // confirm boxes are small
                    var isConfirm = txt.indexOf('remove from your application') !== -1
                        || ((txt.indexOf('remove') !== -1 || txt.indexOf('delete') !== -1)
                            && txt.indexOf('cancel') !== -1);
                    if (!isConfirm) continue;
                    var bb = d.querySelectorAll('button, [role="button"]');
                    for (var bi = 0; bi < bb.length; bi++) {
                        var bt = (bb[bi].innerText || '').trim().toLowerCase();
                        if (bt === 'remove' || bt === 'delete' || bt === 'yes'
                                || bt === 'confirm') {
                            try { bb[bi].click(); return true; } catch(e){}
                        }
                    }
                }
                return false;
            """))
        except Exception:
            clicked = False
        if clicked:
            log("  [easy-apply] confirmed 'Remove from your application?' dialog")
            return True
        time.sleep(0.15)
    return False


_CONSENT_TOKENS = (
    "i certify", "i agree", "i acknowledge", "i confirm", "i consent",
    "agree to", "consent to", "accept the", "have read",
    "privacy notice", "privacy policy", "terms", "data processing",
    "true and correct", "true and complete",
)
_CONSENT_OPT_OUT_TOKENS = (
    "marketing", "newsletter", "promotional", "sms", "text message",
    "email updates", "subscribe", "third-party", "third party",
    "follow company", "follow this company",
)


def _auto_accept_consents(driver, log) -> int:
    """Auto-tick consent / certify / agree / terms checkboxes inside the modal.

    Ported from the hybrid bot's `maybe_accept_certification`. The Easy Apply
    submit step often blocks Submit until the applicant ticks an "I certify
    the information is accurate" / "I agree to the terms" checkbox. The
    deterministic fillers skip these (they aren't labeled like fields), so
    Submit remained disabled and the loop stalled.

    Marketing / SMS / newsletter / follow-company opt-ins are EXCLUDED so
    we never enroll the applicant in spam.

    Returns the number of checkboxes ticked.
    """
    try:
        ticked = int(driver.execute_script(r"""
            var consent = arguments[0];
            var optout = arguments[1];
            var scope = window.__easy_apply_scope_el || document;
            function visible(el){
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 0 && r.height >= 0;
                } catch(e){ return false; }
            }
            function deepText(root) {
                if (!root) return '';
                if (root.nodeType === 3) return root.textContent || '';
                var t = '';
                try {
                    if (root.shadowRoot) t += deepText(root.shadowRoot);
                    for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                } catch(e){}
                return t;
            }
            function labelFor(cb){
                var bits = [];
                try {
                    if (cb.labels && cb.labels.length) {
                        for (var i=0; i<cb.labels.length; i++)
                            bits.push(deepText(cb.labels[i]));
                    }
                    var aria = cb.getAttribute('aria-label'); if (aria) bits.push(aria);
                    var ariaby = cb.getAttribute('aria-labelledby');
                    if (ariaby) {
                        var parts = ariaby.split(/\s+/);
                        for (var p=0; p<parts.length; p++) {
                            var ref = document.getElementById(parts[p]);
                            if (ref) bits.push(deepText(ref));
                        }
                    }
                    var parentLab = cb.closest('label');
                    if (parentLab) bits.push(deepText(parentLab));
                    var fs = cb.closest('fieldset');
                    if (fs) {
                        var lg = fs.querySelector('legend');
                        if (lg) bits.push(deepText(lg));
                    }
                } catch(e){}
                return bits.join(' ').toLowerCase().replace(/\s+/g, ' ').trim();
            }
            var cbs = scope.querySelectorAll
                ? scope.querySelectorAll('input[type="checkbox"]')
                : document.querySelectorAll('input[type="checkbox"]');
            var n = 0;
            for (var i=0; i<cbs.length; i++) {
                var cb = cbs[i];
                try {
                    if (cb.checked || cb.disabled) continue;
                    if (cb.id === 'follow-company-checkbox') continue;
                    if (!visible(cb)) {
                        // Try the label even if input itself is offscreen/hidden.
                        var lp = cb.closest('label');
                        if (!lp || !visible(lp)) continue;
                    }
                    var lbl = labelFor(cb);
                    if (!lbl) continue;
                    var skip = false;
                    for (var o=0; o<optout.length; o++) {
                        if (lbl.indexOf(optout[o]) !== -1) { skip = true; break; }
                    }
                    if (skip) continue;
                    var match = false;
                    for (var c=0; c<consent.length; c++) {
                        if (lbl.indexOf(consent[c]) !== -1) { match = true; break; }
                    }
                    if (!match) continue;
                    var clicked = false;
                    try {
                        var lab = cb.labels && cb.labels[0];
                        if (lab) { lab.click(); clicked = true; }
                    } catch(e){}
                    if (!clicked) {
                        try { cb.click(); clicked = true; } catch(e){}
                    }
                    if (!clicked) {
                        try {
                            cb.checked = true;
                            cb.dispatchEvent(new Event('change', {bubbles:true}));
                            clicked = true;
                        } catch(e){}
                    }
                    if (clicked) n++;
                } catch(e){}
            }
            return n;
        """, list(_CONSENT_TOKENS), list(_CONSENT_OPT_OUT_TOKENS)) or 0)
        if ticked:
            log(f"  [easy-apply] auto-accepted {ticked} consent/certify checkbox(es)")
        return ticked
    except Exception as _exc:
        log(f"  [easy-apply] consent auto-accept skipped: {_exc}")
        return 0


def _has_validation_errors(driver) -> bool:
    try:
        for el in driver.find_elements(By.CSS_SELECTOR, _VALIDATION_ERR_SEL):
            try:
                if el.is_displayed() and (el.text or "").strip():
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


# ──────────────────────────────────────────────────────────────────────────
# Inline error-feedback retry
# ──────────────────────────────────────────────────────────────────────────
def _collect_inline_errors_for_field(driver, field_el) -> str:
    """Return the most relevant inline error text near `field_el`, or "".

    LinkedIn's Easy Apply attaches validation errors using
    `artdeco-inline-feedback__message`, usually as a sibling or descendant
    of the field's container. We walk up at most 4 levels looking for any
    visible error message, then return its text trimmed."""
    if driver is None or field_el is None:
        return ""
    try:
        text = driver.execute_script(r"""
            const el = arguments[0];
            if (!el) return '';
            let cur = el;
            for (let hop = 0; hop < 5 && cur; hop++) {
                // Look in this container for any visible error message.
                const errs = cur.querySelectorAll(
                    '.artdeco-inline-feedback__message, ' +
                    '.jobs-easy-apply-form-error, ' +
                    '[role="alert"], ' +
                    '[class*="error" i]'
                );
                for (const e of errs) {
                    const r = e.getBoundingClientRect();
                    if (r.width < 4 || r.height < 4) continue;
                    const t = (e.innerText || e.textContent || '').trim();
                    if (t && t.length < 240 &&
                        !t.toLowerCase().includes('required') ||
                        t.toLowerCase().includes('format') ||
                        t.toLowerCase().includes('invalid') ||
                        t.toLowerCase().includes('must')) {
                        return t;
                    }
                }
                cur = cur.parentElement;
            }
            return '';
        """, field_el)
    except Exception:
        return ""
    return str(text or "").strip()


def _retry_typed_field_on_error(driver, field_el, *,
                                 question: str, original_answer: str,
                                 inline_error: str, applicant,
                                 gemini_ask: Optional[Callable],
                                 kind: str = "text", log=print) -> str:
    """When TYPE-ing an answer triggered an inline validation error, ask
    Gemini for a corrected answer with the error text + the failed answer
    as context. Returns the new answer (typed in place) or "" if no
    correction was possible.

    Free — single extra Gemini call per failed field, only when an inline
    error appears. The corrected answer goes through the same JSON-mode
    pipeline as the initial answer so it inherits shape validation."""
    if not gemini_ask or not inline_error or not question:
        return ""
    log(f"  [retry] field {question[:50]!r}: error={inline_error[:80]!r}; "
        f"asking Gemini for correction")
    # Build a one-shot correction prompt — same JSON schema as the main path
    # so the answer is structured + shape-validated.
    facts: list[str] = []
    for key in ("name", "first_name", "last_name", "email", "phone",
                "current_university", "current_degree",
                "graduation_year", "gpa", "visa_status", "citizenship"):
        v = _profile_lookup(applicant, key)
        if v:
            facts.append(f"  - {key}: {v}")
    fact_block = "\n".join(facts) if facts else "  (no profile facts)"
    prompt = (
        "You are CORRECTING an answer that failed validation on a LinkedIn "
        "Easy Apply form. Read the error and reply with a properly-formatted "
        "value.\n\n"
        f"Question: {question}\n"
        f"Failed answer: {original_answer!r}\n"
        f"Validation error: {inline_error}\n\n"
        f"Applicant facts:\n{fact_block}\n\n"
        'Reply with VALID JSON: {"answer": "<corrected value>", '
        '"confidence": "high|medium|low"}\n'
        "Output the JSON object only — no markdown, no preamble."
    )
    try:
        reply = gemini_ask(prompt) or ""
    except Exception as exc:
        log(f"  [retry] gemini ask raised: {exc}")
        return ""
    ans, conf, perr = _parse_gemini_json(reply)
    if perr or not ans or ans.upper() == "SKIP":
        log(f"  [retry] no usable correction (parse_err={perr!r}, "
            f"ans={ans!r})")
        return ""
    # Type the corrected answer.
    try:
        driver.execute_script(r"""
            const el = arguments[0];
            const val = arguments[1];
            if (!el) return;
            const setter = Object.getOwnPropertyDescriptor(
                window.HTMLInputElement.prototype, 'value');
            try { setter.set.call(el, val); }
            catch(e) { el.value = val; }
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            el.dispatchEvent(new Event('blur', {bubbles: true}));
        """, field_el, ans)
        log(f"  [retry] corrected to {ans[:50]!r} (confidence={conf})")
    except Exception as exc:
        log(f"  [retry] type-replace failed: {exc}")
        return ""
    # Persist the corrected answer so we don't repeat the same mistake.
    if conf in ("high", "medium"):
        try:
            import easy_apply_qa_bank as _qab
            _qab.record(question, ans, source=f"gemini-correction-{conf}")
        except Exception:
            pass
    return ans


# ──────────────────────────────────────────────────────────────────────────
# Gemini vision review of the Easy Apply modal (user 2026-06-07: "use
# Gemini for easy apply as well — will make easy apply more robust").
#
# RIGHT before the Submit Application click, we take a screenshot of the
# scoped Easy Apply modal and ask Gemini (vision-mode):
#   "Any required field unfilled or wrong? Any error visible? Reply JSON."
# The reply identifies fields to fix; the driver then runs one more fill
# pass through the full cascade (applicant.json → QA bank → YoE → Gemini)
# targeting only those labels, then re-screenshots and retries the review
# up to 2 times before clicking Submit.
#
# Cost: 1-2 extra Gemini calls per Easy Apply submit. Worth it — this is
# the difference between "submitted with one blank field and silently
# bounced by ATS" vs "submitted clean". Opt-out: AUTO_APPLY_NO_GEMINI_REVIEW=1.
# ──────────────────────────────────────────────────────────────────────────

def _modal_screenshot_b64(driver) -> str:
    """Take a screenshot scoped to the Easy Apply modal (or the full
    viewport if no modal is found). Returns base64-encoded PNG."""
    import base64
    if driver is None:
        return ""
    try:
        modal = _find_modal(driver)
        if modal is not None:
            try:
                # Element-level screenshot keeps the prompt focused on
                # the modal and avoids the noisy LinkedIn header chrome.
                png = modal.screenshot_as_png
                return base64.b64encode(png).decode("ascii")
            except Exception:
                pass
        png = driver.get_screenshot_as_png()
        return base64.b64encode(png).decode("ascii")
    except Exception:
        return ""


def _gemini_modal_review(driver, *,
                          gemini_ask_with_screenshot: Optional[Callable],
                          log: Callable[..., None] = print,
                          ) -> dict:
    """Ask Gemini to inspect the Easy Apply modal screenshot for any
    unfilled-required / error-state field. Returns:
        {"clean": bool, "issues": [{"label": str, "problem": str}, ...]}

    Free — single Gemini vision call. Falls through cleanly when no
    gemini_ask_with_screenshot is available."""
    if not gemini_ask_with_screenshot:
        return {"clean": True, "issues": []}
    if os.environ.get("AUTO_APPLY_NO_GEMINI_REVIEW", "").strip().lower() in (
            "1", "true", "yes"):
        return {"clean": True, "issues": []}
    shot = _modal_screenshot_b64(driver)
    if not shot:
        return {"clean": True, "issues": []}
    prompt = (
        "You are reviewing a LinkedIn Easy Apply modal RIGHT BEFORE the "
        "applicant clicks Submit. Inspect the screenshot for:\n"
        "  - Required fields that are EMPTY (red asterisk + no value)\n"
        "  - Required fields with VALIDATION ERRORS shown in red text "
        "(e.g. 'This field is required', 'Invalid email format', "
        "'Please enter a number')\n"
        "  - Required dropdowns / radios where no option is selected\n"
        "  - Required checkboxes (like 'I certify...') that are unticked\n"
        "\n"
        "If everything looks complete and error-free, reply EXACTLY:\n"
        '  {"clean": true, "issues": []}\n'
        "\n"
        "Otherwise, reply with JSON listing each problem:\n"
        '  {"clean": false, "issues": [\n'
        '      {"label": "Phone number", "problem": "empty required"},\n'
        '      {"label": "Email", "problem": "validation error: invalid format"}\n'
        '  ]}\n'
        "\n"
        "Reply with the JSON object ONLY — no markdown, no preamble."
    )
    try:
        reply = gemini_ask_with_screenshot(prompt, shot) or ""
    except Exception as exc:
        log(f"  [gemini-review] call failed: {exc}")
        return {"clean": True, "issues": []}
    try:
        import json as _json
        s = str(reply).strip()
        if s.startswith("```"):
            s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
            s = re.sub(r"\n?```\s*$", "", s).strip()
        if not s.startswith("{"):
            m = re.search(r"\{.*\}", s, re.DOTALL)
            if m:
                s = m.group(0)
        data = _json.loads(s)
    except Exception as exc:
        log(f"  [gemini-review] parse failed: {exc}; raw={reply[:80]!r}")
        return {"clean": True, "issues": []}  # don't block submit on parser errors
    clean = bool(data.get("clean", False))
    issues_raw = data.get("issues") or []
    issues: list[dict] = []
    if isinstance(issues_raw, list):
        for it in issues_raw[:10]:
            if isinstance(it, dict) and it.get("label"):
                issues.append({
                    "label": str(it.get("label"))[:120],
                    "problem": str(it.get("problem", ""))[:160],
                })
    log(f"  [gemini-review] clean={clean} issues={len(issues)}")
    for it in issues[:5]:
        log(f"    - {it['label']!r}: {it['problem']!r}")
    return {"clean": clean and not issues, "issues": issues}


def _try_fix_field_by_label(driver, applicant, label: str, *,
                              gemini_ask_with_ss: Optional[Callable] = None,
                              log: Callable[..., None] = print) -> bool:
    """Find an input/select/radio whose label matches `label` and run it
    through the full answer cascade. Returns True if a value landed.

    User 2026-06-09: Gemini fallback is now SOM-via-screenshot, no SKIP."""
    if not label or driver is None:
        return False
    try:
        el = driver.execute_script(r"""
            const want = arguments[0].toLowerCase();
            const cands = document.querySelectorAll('input, select, textarea');
            for (const e of cands) {
                const lab = (
                    (e.labels && e.labels[0] && e.labels[0].innerText) ||
                    e.getAttribute('aria-label') ||
                    e.getAttribute('placeholder') || ''
                ).toLowerCase();
                if (!lab) continue;
                if (lab.includes(want) || want.includes(lab)) {
                    const r = e.getBoundingClientRect();
                    if (r.width >= 4 && r.height >= 4) return e;
                }
            }
            return null;
        """, label[:80])
    except Exception:
        return False
    if el is None:
        return False
    # Resolve the answer through the cascade.
    answer = _answer_for_question(label, applicant)
    if not answer and gemini_ask_with_ss:
        answer = _ask_gemini_via_som(
            driver, gemini_ask_with_ss, label, "text", applicant, log=log)
    if not answer:
        return False
    try:
        tag = (el.get_attribute("tagName") or "").lower()
        if tag == "select":
            from selenium.webdriver.support.ui import Select as _S
            try:
                _S(el).select_by_visible_text(answer)
                return True
            except Exception:
                pass
        else:
            el.clear()
            el.send_keys(answer)
            return True
    except Exception:
        return False
    return False


def _presubmit_gemini_review_loop(driver, applicant, *,
                                    gemini_ask: Optional[Callable] = None,
                                    gemini_ask_with_screenshot: Optional[Callable] = None,
                                    max_passes: int = 2,
                                    log: Callable[..., None] = print) -> None:
    """Driver loop for the Gemini vision review: review → fix issues →
    re-review. Up to max_passes iterations before giving up. Always
    returns (never raises); the caller proceeds to click Submit even if
    a review pass still reports issues — at least we tried, and if the
    issues are real the post-submit completeness pass will catch them."""
    if not gemini_ask_with_screenshot:
        return
    for attempt in range(max_passes):
        review = _gemini_modal_review(
            driver,
            gemini_ask_with_screenshot=gemini_ask_with_screenshot,
            log=log)
        if review.get("clean"):
            if attempt > 0:
                log(f"  [gemini-review] modal clean after {attempt + 1} pass(es)")
            return
        issues = review.get("issues") or []
        if not issues:
            return
        any_fixed = False
        for it in issues:
            lbl = (it.get("label") or "").strip()
            if not lbl:
                continue
            if _try_fix_field_by_label(driver, applicant, lbl,
                                         gemini_ask_with_ss=gemini_ask_with_screenshot,
                                         log=log):
                log(f"  [gemini-review] fixed {lbl!r}")
                any_fixed = True
        if not any_fixed:
            log(f"  [gemini-review] could not auto-fix issues — proceeding to "
                f"submit anyway (post-submit verification will catch real "
                f"failures)")
            return
        time.sleep(0.12)
    log(f"  [gemini-review] {max_passes} pass(es) exhausted — proceeding")


# ──────────────────────────────────────────────────────────────────────────
# Pre-submit completeness gate
# ──────────────────────────────────────────────────────────────────────────
def _presubmit_completeness_pass(driver, applicant, *,
                                   log: Callable[..., None] = print,
                                   gemini_ask_with_ss: Optional[Callable] = None,
                                   ) -> dict:
    """Final sweep BEFORE clicking Submit. Walks every required field still
    visible in the modal; for any field that's blank, runs it through the
    full answer cascade (applicant.json → QA bank → YoE deriver → Gemini).
    Returns stats {scanned, filled, still_blank}.

    Free — uses the same deterministic fillers + cached Gemini calls the
    main loop uses; no extra round-trips for already-known answers."""
    stats = {"scanned": 0, "filled": 0, "still_blank": 0, "labels_blank": []}
    if driver is None:
        return stats
    modal = _find_modal(driver)
    scope = modal if modal is not None else None
    # Scan visible required-empty fields via the same scanner the cache-
    # warm step uses — that ensures we share its label resolution.
    try:
        unknown = _scan_unknown_required_fields(driver, applicant)
    except Exception as exc:
        log(f"[presubmit] scan failed: {exc}")
        return stats
    stats["scanned"] = len(unknown)
    if not unknown:
        return stats
    # ONE batched Gemini call for everything still unknown, so the fillers
    # below hit the cache instead of asking per field (user 2026-06-12).
    try:
        _batched_warm_gemini_cache(driver, applicant, gemini_ask_with_ss,
                                   log, unknown=unknown)
    except Exception as exc:
        log(f"[presubmit] batched warm failed (continuing): {exc}")
    # Drive the text / select / radio fillers one more time. The fillers
    # call _answer_for_question internally, which now consults the QA
    # bank and YoE deriver, so any previously-unanswered question that
    # we have data for gets filled this pass.
    try:
        _fill_required_text_inputs(driver, applicant, log,
                                    gemini_ask_with_ss=gemini_ask_with_ss)
    except Exception as exc:
        log(f"[presubmit] text fill failed: {exc}")
    try:
        _fill_required_selects(driver, applicant, log,
                                gemini_ask_with_ss=gemini_ask_with_ss)
    except Exception as exc:
        log(f"[presubmit] select fill failed: {exc}")
    try:
        _fill_required_radios(driver, applicant, log,
                                gemini_ask_with_ss=gemini_ask_with_ss)
    except Exception as exc:
        log(f"[presubmit] radio fill failed: {exc}")
    # Re-scan after the fill pass. Anything still blank is genuinely
    # unanswerable from local data + Gemini — log so the user can teach
    # the bank via triage tomorrow.
    try:
        remaining = _scan_unknown_required_fields(driver, applicant)
    except Exception:
        remaining = []
    stats["still_blank"] = len(remaining)
    stats["filled"] = max(0, len(unknown) - len(remaining))
    stats["labels_blank"] = [(u.get("label") or "")[:120] for u in remaining]
    if stats["filled"]:
        log(f"[presubmit] filled {stats['filled']} field(s) in completeness pass")
    if stats["still_blank"]:
        log(f"[presubmit] {stats['still_blank']} required field(s) still blank — "
            f"Submit may fail. Labels: {stats['labels_blank'][:5]}")
    return stats


# ──────────────────────────────────────────────────────────────────────────
# Public entry point
# ──────────────────────────────────────────────────────────────────────────

def _cdp_click_viewport(driver, x: int, y: int) -> bool:
    """Dispatch a real viewport mouse click through Chrome input events."""
    try:
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": int(x), "y": int(y), "button": "none"
        })
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": int(x), "y": int(y),
            "button": "left", "clickCount": 1
        })
        driver.execute_cdp_cmd("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": int(x), "y": int(y),
            "button": "left", "clickCount": 1
        })
        return True
    except Exception:
        return False


def _click_easy_apply_button_deterministic(driver, log=print) -> bool:
    """Find and click LinkedIn's visible Easy Apply button using viewport coords."""
    try:
        info = driver.execute_script(r"""
            function visible(el) {
                if (!el) return false;
                try {
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') return false;
                    if (parseFloat(s.opacity || '1') < 0.05) return false;
                    var r = el.getBoundingClientRect();
                    return r.width >= 20 && r.height >= 16;
                } catch(e) { return false; }
            }
            function textOf(el) {
                return ((el.innerText || el.textContent || '') + ' ' +
                        (el.getAttribute('aria-label') || '') + ' ' +
                        (el.value || '')).toLowerCase().replace(/\s+/g, ' ').trim();
            }
            function inspect(el) {
                try { el.scrollIntoView({block:'center', behavior:'instant'}); } catch(e) {}
                void el.offsetHeight;
                var r = el.getBoundingClientRect();
                window.__easy_apply_button_ref = el;
                return {
                    ok: true,
                    text: textOf(el).substring(0, 100),
                    x: Math.round(r.left + r.width / 2),
                    y: Math.round(r.top + r.height / 2),
                    w: Math.round(r.width),
                    h: Math.round(r.height)
                };
            }
            var selectors = [
                'button.jobs-apply-button',
                '.jobs-apply-button--top-card',
                'button.jobs-apply-button--top-card',
                'button[data-control-name="jobdetails_topcard_inapply"]',
                'a[data-view-name="job-apply-button"]',
                'a.jobs-apply-button',
                '.jobs-apply-button',
                '[aria-label*="Easy Apply" i]',
                '[data-view-name*="apply" i]',
                'button, a, [role="button"], input[type="submit"], input[type="button"]'
            ];
            var seen = new Set();
            for (var s = 0; s < selectors.length; s++) {
                var els = [];
                try { els = Array.from(document.querySelectorAll(selectors[s])); } catch(e) {}
                for (var i = 0; i < els.length; i++) {
                    var el = els[i];
                    if (seen.has(el) || !visible(el)) continue;
                    seen.add(el);
                    var t = textOf(el);
                    if (t.indexOf('easy apply') === -1) continue;
                    return inspect(el);
                }
            }
            return {ok:false};
        """) or {}
    except Exception as exc:
        log(f"[unified-easy-apply] Easy Apply locator failed: {exc}")
        return False

    if not info.get("ok"):
        log("[unified-easy-apply] No visible Easy Apply button found for retry click.")
        return False

    x, y = int(info.get("x") or 0), int(info.get("y") or 0)
    time.sleep(0.12)
    try:
        fresh = driver.execute_script(r"""
            var el = window.__easy_apply_button_ref;
            if (!el || !el.isConnected) return null;
            var r = el.getBoundingClientRect();
            return {
                x: Math.round(r.left + r.width / 2),
                y: Math.round(r.top + r.height / 2)
            };
        """)
        if fresh:
            x, y = int(fresh.get("x") or x), int(fresh.get("y") or y)
    except Exception:
        pass

    if _cdp_click_viewport(driver, x, y):
        log(f"[unified-easy-apply] CDP-clicked Easy Apply retry at ({x},{y}) "
            f"text={info.get('text', '')!r}")
        return True

    try:
        driver.execute_script("if (window.__easy_apply_button_ref) window.__easy_apply_button_ref.click();")
        log("[unified-easy-apply] JS-clicked Easy Apply retry button.")
        return True
    except Exception as exc:
        log(f"[unified-easy-apply] Easy Apply retry click failed: {exc}")
        return False


def open_or_focus_easy_apply_surface(driver, *, timeout: float = 8.0,
                                     log: Callable[..., None] = print) -> str:
    """Focus an already-open modal, or deterministically click Easy Apply once."""
    surface = _focus_easy_apply_surface_by_structure(driver, timeout=1.2, log=log)
    if surface:
        return surface
    if not _click_easy_apply_button_deterministic(driver, log=log):
        return ""
    return _focus_easy_apply_surface_by_structure(driver, timeout=timeout, log=log)


def run_unified_easy_apply(driver, applicant, *, jid: str,
                          log: Callable[..., None] = print,
                          gemini_ask: Optional[Callable] = None,
                          gemini_ask_with_screenshot: Optional[Callable] = None,
                          resume_path: Optional[str] = None,
                          cover_letter_path: Optional[str] = None,
                          transcript_path: Optional[str] = None,
                          max_loops: int = 25,
                          stall_timeout_s: float = 15.0,
                          dry_run: bool = False) -> EasyApplyResult:
    """Unified Easy Apply driver — detect open modal, then fill + submit.

    2026-06-08 redesign. Replaces the old 4-layer chain
    (CDP click → apply_to_job verify → easy_apply_driver → Gemini legacy).

    Flow:
      Phase 1: DETECT — detect the already-open modal (caller clicked it).
      Phase 2: FILL — deterministic fill from applicant.json + Gemini Q&A.
      Phase 3: SUBMIT — click Next/Review/Submit until DONE.

    The caller (general_auto_apply.py's click_linkedin_primary_apply) handles
    the CDP click before calling this function. This function only detects the
    already-open modal, then fills and submits.
    """
    # ── KILL implicit_wait (root cause of every multi-second stall) ────────
    # User live log 2026-06-09: every Selenium find_element call that missed
    # was blocking 3s. `_get_progress` hit 2 misses (6s, fixed via JS),
    # `_find_linkedin_easy_apply_modal` hit 6 iframes (18s, fixed by
    # bypassing the Python iframe loop), `_wait_for_progress_change` x N
    # polls (7s instead of 1.2s cap), `_fill_required_radios` 6-14s due to
    # per-radio `find_element("label[for=…]")` misses. The driver's global
    # `implicitly_wait(3)` was poisoning EVERY hot path. We set it to 0 for
    # the duration of this function and ALWAYS restore on exit.
    # `find_elements` (plural) is unaffected by implicit_wait, so cancelling
    # it has no logical impact — only speed.
    _saved_implicit_wait_s = 3.0
    try:
        _saved_implicit_wait_s = float(driver.timeouts.implicit_wait)
    except Exception:
        pass
    try:
        driver.implicitly_wait(0)
        log(f"[unified-easy-apply] implicit_wait killed for duration "
            f"(was {int(_saved_implicit_wait_s * 1000)}ms)")
    except Exception as _iw_exc:
        log(f"[unified-easy-apply] could not zero implicit_wait: {_iw_exc}")

    try:
        # ── Phase 1: DETECT (modal was already clicked open by caller) ──
        # Clear any stale lock from a previous run.
        driver.__easy_apply_locked = False
        surface = open_or_focus_easy_apply_surface(driver, timeout=8.0, log=log)
        if surface:
            log(f"[unified-easy-apply] Focused Easy Apply surface via structure: {surface}")
            driver.__easy_apply_locked = False
            return run_easy_apply(
                driver, applicant,
                jid=jid, log=log,
                gemini_ask=gemini_ask,
                gemini_ask_with_screenshot=gemini_ask_with_screenshot,
                resume_path=resume_path,
                cover_letter_path=cover_letter_path,
                transcript_path=transcript_path,
                max_loops=max_loops,
                stall_timeout_s=stall_timeout_s,
                dry_run=dry_run,
            )

        log("[unified-easy-apply] FAILED: no structured Easy Apply modal/dialog/iframe detected.")
        _log_terminal_diag(driver, log=log)
        return EasyApplyResult(
            status="failed", reason="structured_modal_not_detected",
            loops=0, final_progress=None, states_seen=["detect_failed"])
    finally:
        try:
            driver.implicitly_wait(_saved_implicit_wait_s)
        except Exception:
            pass


def run_easy_apply(driver, applicant, *, jid: str,
                   log: Callable[..., None] = print,
                   gemini_ask: Optional[Callable] = None,
                   gemini_ask_with_screenshot: Optional[Callable] = None,
                   resume_path: Optional[str] = None,
                   cover_letter_path: Optional[str] = None,
                   transcript_path: Optional[str] = None,
                   max_loops: int = 25,
                   stall_timeout_s: float = 30.0,
                   dry_run: bool = False) -> EasyApplyResult:
    """Run the Easy Apply fill+submit flow. Caller must ensure modal is open.

    This is the inner loop — it assumes the Easy Apply modal is already open
    and focused. For click+detect+fill+submit in one call, use
    `run_unified_easy_apply`.

    User 2026-06-08: rewritten from scratch following the canonical open-source
    pattern (madingess / NathanDuma / nicolomantini), backed by deep-research
    into how working Easy Apply bots drive the modal in 2026.

    Canonical algorithm (literally what madingess does):
        while "submit application" not in button_text.lower():
            fill_up()
            next_button = browser.find_element(By.CLASS_NAME,
                                               "artdeco-button--primary")
            button_text = next_button.text.lower()
            if "submit application" in button_text: unfollow()
            next_button.click()

    NO state machine. NO MODAL_NO_CTA. NO precedence walks. Fill first, find
    primary button second, classify by visible text, click, wait. Repeat
    until the button literally says "Submit application".

    Our enhancements layered on top:
      • Iframe handoff (LinkedIn's new variant renders the form inside an
        iframe — Selenium switch_to.frame keeps the fillers operating on
        the right document).
      • Multi-context primary-button finder (current → parent → each iframe)
        so a parent-only footer button is still reachable.
      • Deterministic fillers from applicant.json + tailored docs.
      • Gemini fallback for unknown answers (one-call-per-step batched cache
        warming when a vision-capable adapter is wired in).
      • Pre-submit completeness pass + optional Gemini vision review.
      • Dry-run flag: stop before the final Submit click.

    Pre-conditions:
      - The LinkedIn job page is open AND the Easy Apply button has been
        clicked (the caller handles that — `apply_to_job` already does).
      - `applicant` is either an ApplicantStore (with `.profile` / `.answers`
        attributes), the loaded applicant.json dict, or something compatible.
      - `gemini_ask` (optional): a `gemini_ask(prompt: str) -> str` callable.
        If omitted, unknown questions are simply left blank.
      - `gemini_ask_with_screenshot` (optional):
        `gemini_ask_with_screenshot(prompt: str, screenshot_b64: str) -> str`.
        When supplied, each loop iteration first runs a batched FIELD SUMMARY
        + modal-screenshot Gemini call covering ALL required-empty fields
        applicant.json can't satisfy — the answers warm `_GEMINI_ANSWER_CACHE`
        so the per-field `gemini_ask` calls inside the deterministic fillers
        become cache hits (net 1 Gemini call per modal step instead of N).

    Returns:
      EasyApplyResult with status `applied` | `skipped` | `handoff` |
      `failed` | `dry_run`. `handoff` means deterministic filled what it
      could and another layer should take the next action; it is not a form
      fill failure.
    """
    # Local alias for the 2-arg adapter. Default is OFF: deterministic fills
    # only local/applicant-owned answers, then the caller falls directly to the
    # OS-level visual driver for unknown/additional questions. Re-enable the
    # old in-deterministic Gemini path only for debugging.
    _deterministic_gemini_on = (
        os.environ.get("AUTO_APPLY_EASY_DETERMINISTIC_GEMINI", "0") != "0")
    _gemini_ask_with_ss = (
        gemini_ask_with_screenshot if _deterministic_gemini_on else None)

    # User 2026-06-09: timing logs so we can see where every millisecond goes.
    # `_t0` = function-entry epoch. `_tprev` = epoch of the previous timed call.
    # `_lap(label)` prints "[ea-time] T+{since_start}ms +{since_prev}ms {label}"
    # and advances _tprev. Cheap (one time.time() per call). Enable/disable via
    # `AUTO_APPLY_EASY_TIMING=1` (default ON).
    _timing_on = os.environ.get("AUTO_APPLY_EASY_TIMING", "1") != "0"
    _t0 = time.time()
    _tprev = [_t0]
    def _lap(label: str):
        if not _timing_on:
            return
        _now = time.time()
        _tot = int((_now - _t0) * 1000)
        _dt = int((_now - _tprev[0]) * 1000)
        _tprev[0] = _now
        log(f"  [ea-time] T+{_tot}ms +{_dt}ms {label}")

    _lap("run_easy_apply entry")

    # Per-job reset of the in-process Gemini answer cache (QA bank persists).
    _GEMINI_ANSWER_CACHE.clear()
    log(f"[easy-apply] per-job Gemini cache reset (QA bank still persistent)")
    # Manus-style event stream: reset only when the JOB changes — the stream
    # must survive the deterministic ↔ SOM ping-pong re-entries.
    ea_begin_job(jid)
    _lap("gemini cache cleared")

    # Seed the persistent Q&A bank from applicant.json (free, idempotent).
    try:
        import easy_apply_qa_bank as _qab
        _ap_dict = applicant
        if hasattr(applicant, "data"):
            _ap_dict = getattr(applicant, "data") or {}
        elif hasattr(applicant, "as_dict"):
            try:
                _ap_dict = applicant.as_dict()
            except Exception:
                _ap_dict = {}
        if isinstance(_ap_dict, dict) and _ap_dict:
            _seeded = _qab.bootstrap_from_applicant(_ap_dict)
            if _seeded:
                log(f"[easy-apply] QA bank seeded with {_seeded} new entries")
    except Exception as _qexc:
        log(f"[easy-apply] QA bank bootstrap skipped: {_qexc}")
    _lap("QA bank bootstrap done")

    # Quick settle: brief pause so the modal DOM stabilises after click.
    # User 2026-06-09 (afternoon): "in deterministic approach add that much
    # of time delay so that the page loads and settle" — bumped 100ms → 350ms.
    try:
        _settle_initial_s = float(os.environ.get(
            "AUTO_APPLY_EASY_INITIAL_SETTLE_S", "0.35"))
    except Exception:
        _settle_initial_s = 0.35
    time.sleep(_settle_initial_s)
    _lap(f"post-bootstrap settle ({int(_settle_initial_s * 1000)}ms)")

    last_progress = _get_progress(driver)
    _lap("initial _get_progress done")
    last_button_signature = ""
    last_transition_at = time.time()
    states_seen: list = []
    uploaded_kinds: set[str] = set()
    widget_upload_failed: set[str] = set()  # per-step widget-fallback memo
    consecutive_no_advance = 0
    gemini_warmed_steps: set = set()
    # User 2026-06-09: speed pass — default click_wait dropped from 2.5 → 1.2.
    # _wait_for_progress_change polls every 80ms and exits the instant the
    # progress meter advances / signature changes / validation error appears,
    # so a shorter ceiling only matters when nothing happens (no-op clicks).
    try:
        click_wait_s = float(os.environ.get("AUTO_APPLY_EASY_CLICK_WAIT_S", "1.2"))
    except Exception:
        click_wait_s = 1.2

    log(f"[easy-apply] starting canonical fill→button loop jid={jid} "
        f"initial_progress={last_progress} dry_run={dry_run}")
    _lap("loop entry (post-bootstrap)")

    for loop in range(1, max_loops + 1):
        # Hard cap on stall.
        if time.time() - last_transition_at > stall_timeout_s:
            log(f"[easy-apply] timed out after {stall_timeout_s}s without "
                f"transition (loop {loop})")
            _log_terminal_diag(driver, log=log)
            return EasyApplyResult(
                status="failed", reason="timeout", loops=loop,
                final_progress=last_progress, states_seen=states_seen)

        # User 2026-06-09 (evening): "no idle delay in transfer from
        # deterministic to SOM." Run the screening-handoff check BEFORE
        # the per-loop courtesy pause so the handoff iteration adds zero
        # idle. Normal (non-handoff) iterations still pause to let the
        # page settle.
        try:
            _switch_to_easy_apply_form_context(driver)
        except Exception as _ctx_exc:
            log(f"[easy-apply] form-context recovery skipped: {_ctx_exc}")
        try:
            if _reset_easy_apply_scroll_to_top(driver, log=log):
                _lap(f"loop {loop} scroll-top reset")
        except Exception as _scroll_top_exc:
            log(f"[easy-apply] loop scroll-top reset skipped: {_scroll_top_exc}")

        # User 2026-06-10: real Additional/Screening Questions pages should
        # go through screenshot-QA before SOM. LinkedIn's final
        # Review/Submit page can still show "Additional Questions" as summary
        # text, so explicitly skip the handoff there.
        # Cache the modal text walk — it deep-walks the DOM and was previously
        # invoked twice per loop (handoff + screening sections). Cache lives
        # for this loop iteration only.
        try:
            _modal_text_lc_loop = _visible_modal_text(driver) or ""
        except Exception:
            _modal_text_lc_loop = ""
        _modal_text_lc_handoff = _modal_text_lc_loop
        _QA_HANDOFF_MARKERS = (
            "additional questions",
            "additional question",
            "screening questions",
            "screening question",
        )
        _VOLUNTARY_MARKERS = (
            "voluntary self-identification",
            "voluntary self identification",
        )
        _qa_handoff_hit = next(
            (_mk for _mk in _QA_HANDOFF_MARKERS
             if _mk in _modal_text_lc_handoff),
            "")
        _voluntary_hit = next(
            (_mk for _mk in _VOLUNTARY_MARKERS
             if _mk in _modal_text_lc_handoff),
            "")
        _screening_handoff_hit = _qa_handoff_hit or _voluntary_hit
        _screening_qna_handled = False
        if _screening_handoff_hit:
            if _is_final_review_or_submit_surface(
                    driver, _modal_text_lc_handoff):
                log(f"[easy-apply] loop={loop} screening title "
                    f"({_screening_handoff_hit!r}) appears on final Review/Submit "
                    f"surface — staying deterministic.")
            else:
                log(f"[easy-apply] loop={loop} additional/screening title "
                    f"({_screening_handoff_hit!r}) visible — deterministic "
                    f"local fill first; unfilled fields go to OS visual.")

        # ── 1b. CONFIRMATION FAST-PATH ──────────────────────────────────
        if _is_confirmation(driver):
            log(f"[easy-apply] loop={loop} confirmation text present → applied")
            return EasyApplyResult(
                status="applied", reason="confirmation_text_present",
                loops=loop, final_progress=_get_progress(driver),
                states_seen=states_seen + ["done"])

        # ── 1c. Per-loop courtesy pause (NORMAL path only) ──────────────
        # Small gap so freshly mounted widgets are visible to the next scan.
        # The loop already reset the modal/page scroll to top before this.
        try:
            _loop_pause_s = float(os.environ.get(
                "AUTO_APPLY_EASY_LOOP_PAUSE_S", "0"))
        except Exception:
            _loop_pause_s = 0.0
        if _loop_pause_s > 0:
            time.sleep(_loop_pause_s)
        _lap(f"loop {loop} start")

        # ── 1d. CLEAN stale education / work rows FIRST (2026-06-10) ───
        # Moved BEFORE the fill phase: a stale row (St. Columbus education /
        # "theoretical research" experience) carries empty required selects
        # that otherwise count as "unknown required fields" and trigger a
        # multi-second batched Gemini warm call — for fields the cleaner is
        # about to delete anyway. Cleaners are one cheap JS call each and
        # idempotent. The Python confirm backstop handles the
        # "Remove from your application?" dialog (new native <dialog> UI).
        _n_cleaned = 0
        _cleanup_claimed = _claim_cleanup_for_easy_apply_step(driver, jid)
        if _cleanup_claimed:
            try:
                _n_cleaned += _clean_education_section(driver, log)
            except Exception as _eecexc:
                log(f"[easy-apply] education cleaner error (continuing): {_eecexc}")
            _lap("education cleaned")
            try:
                _n_cleaned += _clean_work_experience_section(driver, log)
            except Exception as _ewcexc:
                log(f"[easy-apply] work cleaner error (continuing): {_ewcexc}")
            _lap("work experience cleaned")
        else:
            log("  [easy-apply] cleanup already ran for this job/form step; "
                "preserving entries created by visual recovery")
        if _n_cleaned:
            try:
                _confirm_remove_confirmation_dialog(driver, log)
            except Exception as _cnf_exc:
                log(f"[easy-apply] remove-confirm backstop raised: {_cnf_exc}")
            last_transition_at = time.time()  # cleaning is progress
            ea_event("clean", f"removed {_n_cleaned} stale education/work "
                              f"row(s)")
            _lap("remove-confirm backstop done")

        # ── 2. FILL — applicant.json + QA bank ──────────────────────────

        # Batched Gemini warm (user 2026-06-12: "why ONE unanswered question
        # — there could be multiple"): ONE Gemini call answers ALL required-
        # empty fields applicant.json can't fill, populating the answer
        # cache so the per-field asks inside the fillers below become cache
        # hits instead of N separate ~20s round-trips. No-op when nothing
        # is unknown. (_batched_warm_gemini_cache existed but had lost its
        # call site in a refactor.)
        try:
            _n_warmed = _batched_warm_gemini_cache(
                driver, applicant, _gemini_ask_with_ss, log)
            if _n_warmed:
                log(f"[easy-apply] batched Gemini warm answered "
                    f"{_n_warmed} unknown field(s) in one call")
                _lap("batched Gemini warm done")
        except Exception as _bw_exc:
            log(f"[easy-apply] batched warm failed (continuing): {_bw_exc}")

        _n_filled_this_loop = 0
        try:
            _n_filled_this_loop += _fill_required_radios(
                driver, applicant, log,
                gemini_ask_with_ss=_gemini_ask_with_ss)
        except Exception as _rexc:
            log(f"[easy-apply] radio fill error (continuing): {_rexc}")
        _lap("radios filled")
        try:
            _n_filled_this_loop += _fill_required_selects(
                driver, applicant, log,
                gemini_ask_with_ss=_gemini_ask_with_ss)
        except Exception as _sexc:
            log(f"[easy-apply] select fill error (continuing): {_sexc}")
        _lap("selects filled")
        try:
            _n_filled_this_loop += _fill_required_text_inputs(
                driver, applicant, log,
                gemini_ask_with_ss=_gemini_ask_with_ss)
        except Exception as _texc:
            log(f"[easy-apply] text fill error (continuing): {_texc}")
        _lap("text inputs filled")
        # Filling fields IS progress — refresh the stall clock so a slow but
        # productive iteration can't trip the stall timeout (2026-06-10).
        if _n_filled_this_loop:
            last_transition_at = time.time()
            ea_event("fill", f"loop {loop}: filled {_n_filled_this_loop} "
                             f"field(s) from applicant.json / QA bank")

        # ── 4. UPLOAD — resume / cover / transcript (once per session) ──
        try:
            n = _upload_files(driver, resume_path, cover_letter_path,
                              transcript_path, log,
                              uploaded_kinds=uploaded_kinds,
                              widget_failed=widget_upload_failed)
            if n:
                ea_event("upload", f"attached {n} file(s); done so far: "
                                   f"{', '.join(sorted(uploaded_kinds)) or '?'}")
                # User 2026-06-09: "add that much of time delay so that the
                # page loads and settle" — was 80ms, bumped to 500ms so the
                # next-file widget (e.g. cover letter after resume) has time
                # to mount before the loop re-scans. Per-kind delay inside
                # `_upload_files` itself is governed by
                # AUTO_APPLY_EASY_PER_UPLOAD_DELAY_S (default 0.6s).
                time.sleep(0.5)
        except Exception as _uexc:
            log(f"[easy-apply] upload error (continuing): {_uexc}")
        _lap("uploads tried")

        # ── 4b. AUTO-ACCEPT CONSENT / CERTIFY CHECKBOXES ─────────────────
        # Ported from auto_apply_hybrid_bot/form_filler.maybe_accept_certification.
        # The Submit step on many companies' Easy Apply screens blocks Submit
        # until "I certify"/"I agree"/"privacy notice"/"terms" is ticked —
        # the deterministic fillers don't label these as questions, so without
        # this auto-tick the primary button stays disabled and the loop stalls.
        try:
            _auto_accept_consents(driver, log)
        except Exception as _cexc:
            log(f"[easy-apply] consent auto-accept error (continuing): {_cexc}")
        _lap("consents ticked")

        # No SOM / screenshot-QA — only deterministic then OS visual.
        if _screening_handoff_hit:
            try:
                _remaining_for_os = _visible_unanswered_modal_fields(
                    driver, include_optional=True)
            except Exception:
                _remaining_for_os = []
            if _remaining_for_os:
                _labels = "; ".join(
                    (f.get("label") or "")[:70] for f in _remaining_for_os[:5])
                log("[easy-apply] deterministic local fill left "
                    f"{len(_remaining_for_os)} additional/screening field(s) "
                    f"unresolved - handing directly to OS visual. "
                    f"Unfilled: {_labels}")
                ea_event(
                    "handoff",
                    f"additional/screening unresolved after local fill: "
                    f"{len(_remaining_for_os)} field(s) - OS visual",
                    ok=False)
                return EasyApplyResult(
                    status="handoff",
                    reason="additional_questions_os_handoff",
                    loops=loop,
                    final_progress=last_progress,
                    states_seen=states_seen + ["additional_questions_os"])

        # (Education/work cleaners moved to section 1d — before the fill
        # phase — 2026-06-10.)

        # ── 5. FIND PRIMARY BUTTON ──────────────────────────────────────
        # _find_any_visible_primary_button handles scrolling internally
        # (class-agnostic, works inside SDUI iframes) and finds buttons by
        # text/aria-label matching, not CSS class names.
        # .artdeco-button--primary → ANY visible primary button. Walks
        # current → parent → iframes so the iframe + footer-in-parent split
        # is handled transparently.
        btn = _find_any_visible_primary_button(driver)
        _lap("primary-button search done")
        if btn is None:
            consecutive_no_advance += 1
            log(f"[easy-apply] loop={loop} no primary button found "
                f"(streak={consecutive_no_advance})")
            if consecutive_no_advance >= 4:
                # Diagnostic dump so the next round of triage knows what was on
                # screen when we couldn't find any primary button.
                _log_terminal_diag(driver, log=log)
                return EasyApplyResult(
                    status="handoff", reason="no_primary_button",
                    loops=loop, final_progress=last_progress,
                    states_seen=states_seen + ["no_button"])
            # User 2026-06-09: was 0.5 — slashed so the retry fires fast.
            # _find_any_visible_primary_button already scrolls scrollable
            # ancestors to the bottom on every call, so a missed button is
            # most often a transient render gap rather than a real absence.
            time.sleep(0.15)
            continue

        # ── 6. CLASSIFY BY VISIBLE TEXT ─────────────────────────────────
        try:
            raw_text = (btn.text or "").strip()
            aria = (btn.get_attribute("aria-label") or "").strip()
        except Exception:
            raw_text, aria = "", ""
        button_text = (raw_text + " " + aria).strip().lower()
        button_sig = button_text[:80]
        is_submit = any(t in button_text for t in _SUBMIT_TEXTS)
        is_review = (not is_submit) and any(t in button_text for t in _REVIEW_TEXTS)
        is_next   = (not is_submit and not is_review)  # Next / Continue / fallback

        action_name = "submit" if is_submit else ("review" if is_review else "next")
        progress = _get_progress(driver)
        log(f"[easy-apply] loop={loop} button={button_sig!r} → {action_name} "
            f"progress={progress}")
        if not states_seen or states_seen[-1] != action_name:
            states_seen.append(action_name)
            last_transition_at = time.time()

        # ── 7. SUBMIT PATH ──────────────────────────────────────────────
        if is_submit:
            try:
                _uncheck_follow_company(driver, log)
            except Exception as _fcexc:
                log(f"[easy-apply] uncheck-follow error (continuing): {_fcexc}")
            # Final completeness pass — refills any blank required field
            # using the full answer cascade (applicant.json → QA bank →
            # YoE deriver → Gemini).
            try:
                _presubmit_completeness_pass(
                    driver, applicant, log=log,
                    gemini_ask_with_ss=_gemini_ask_with_ss)
            except Exception as _gexc:
                log(f"[easy-apply] presubmit completeness error: {_gexc}")
            # User 2026-06-09: "ensure deterministic doesn't leave any fields
            # empty and for unknown fields ask from Gemini using SOM". After
            # the completeness + Gemini-review passes, count remaining
            # required-empty fields. If any are still blank we DO NOT click
            # Submit (that would just trigger validation_blocked); return an
            # `incomplete_fields` handoff so the caller escalates to the SOM
            # tier — SOM has numbered-box annotation and is better at the
            # truly unknown questions.
            try:
                _remaining_empty = _scan_unknown_required_fields(
                    driver, applicant)
            except Exception:
                _remaining_empty = []
            if _remaining_empty:
                _labels = "; ".join(
                    (e.get("label") or "")[:60] for e in _remaining_empty[:4])
                log(f"[easy-apply] presubmit shows {len(_remaining_empty)} "
                    f"required field(s) still empty after completeness pass — "
                    f"escalating to SOM instead of clicking Submit. "
                    f"Unfilled: {_labels}")
                return EasyApplyResult(
                    status="handoff",
                    reason="incomplete_required_fields",
                    loops=loop, final_progress=progress,
                    states_seen=states_seen + ["presubmit_incomplete"])

            # User 2026-06-09: "ensure deterministic doesn't leave any cover
            # letter / transcript / resume upload empty". One more CDP pass
            # for each kind whose tailored path was supplied but never
            # uploaded this run. Then verify: if any file input in the modal
            # exists for a kind we have a path for AND that input still has
            # no value, bail to SOM instead of clicking Submit.
            try:
                _retry_n = _cdp_upload_classified(
                    driver,
                    resume_path=resume_path,
                    cover_letter_path=cover_letter_path,
                    transcript_path=transcript_path,
                    log=log,
                    uploaded_kinds=uploaded_kinds,
                )
                if _retry_n:
                    log(f"  [easy-apply] presubmit upload retry: {_retry_n} "
                        f"new file(s) attached")
                    time.sleep(0.5)
            except Exception as _rexc:
                log(f"  [easy-apply] presubmit upload retry raised: {_rexc}")
            try:
                _missing_uploads = []
                for _ek, _ep, _esel in (
                    ("resume", resume_path, _RESUME_INPUT_SEL),
                    ("cover letter", cover_letter_path, _COVER_INPUT_SEL),
                    ("transcript", transcript_path, _TRANSCRIPT_INPUT_SEL),
                ):
                    if not _ep or not os.path.exists(_ep):
                        continue
                    try:
                        _vals = driver.execute_script(r"""
                            var sel = arguments[0];
                            var scope = window.__easy_apply_scope_el || document;
                            var inps;
                            try { inps = scope.querySelectorAll(sel); }
                            catch(e) { inps = []; }
                            var vals = [];
                            for (var i = 0; i < inps.length; i++) {
                                try { vals.push(inps[i].value || ''); } catch(e){}
                            }
                            return vals;
                        """, _esel) or []
                    except Exception:
                        _vals = []
                    if _vals and not any(v for v in _vals):
                        _missing_uploads.append(_ek)
                if _missing_uploads:
                    log(f"[easy-apply] presubmit shows missing upload(s) "
                        f"for: {', '.join(_missing_uploads)} — escalating to "
                        f"SOM instead of clicking Submit.")
                    return EasyApplyResult(
                        status="handoff",
                        reason="missing_uploads",
                        loops=loop, final_progress=progress,
                        states_seen=states_seen + ["presubmit_missing_uploads"])
            except Exception as _uchk:
                log(f"  [easy-apply] presubmit upload check raised: {_uchk}")

            # Refresh the button handle — completeness pass may have
            # mutated the modal.
            btn = _find_any_visible_primary_button(driver) or btn

            if dry_run:
                log("[easy-apply] dry_run=True — stopping BEFORE Submit click.")
                return EasyApplyResult(
                    status="dry_run", reason="stopped_before_submit",
                    loops=loop, final_progress=progress,
                    states_seen=states_seen)

            if not _safe_click(driver, btn):
                return EasyApplyResult(
                    status="handoff", reason="submit_click_failed",
                    loops=loop, final_progress=progress,
                    states_seen=states_seen)
            log("[easy-apply] clicked SUBMIT — polling for confirmation")
            ea_event("click", "clicked SUBMIT — awaiting confirmation")
            _lap("SUBMIT clicked")
            # Poll for confirmation up to 10s. Tighter cadence (0.4 → 0.15)
            # so the result is reported within ~150ms of the page settling.
            _conf_deadline = time.time() + 10.0
            while time.time() < _conf_deadline:
                if _is_confirmation(driver):
                    ea_event("done", "application submitted — confirmation "
                                     "detected")
                    return EasyApplyResult(
                        status="applied", reason="confirmation_after_submit",
                        loops=loop, final_progress=_get_progress(driver),
                        states_seen=states_seen + ["done"])
                time.sleep(0.15)
            # No confirmation. Check for validation errors — Submit can
            # reveal blocked fields the completeness pass missed.
            if _has_validation_errors(driver):
                log("[easy-apply] SUBMIT click revealed validation errors — "
                    "refilling on next loop")
                states_seen.append("validation_after_submit")
                continue
            log("[easy-apply] SUBMIT clicked but no confirmation within 10s")
            return EasyApplyResult(
                status="handoff", reason="submitted_no_confirmation",
                loops=loop, final_progress=_get_progress(driver),
                states_seen=states_seen)

        # ── 8. NEXT / REVIEW PATH ───────────────────────────────────────
        before_step_sig = _easy_apply_step_signature(driver)
        before_state = _detect_state_fast_any_context(driver)
        if not _safe_click(driver, btn):
            return EasyApplyResult(
                status="handoff", reason=f"{action_name}_click_failed",
                loops=loop, final_progress=progress, states_seen=states_seen)
        log(f"[easy-apply] clicked {action_name} button")
        ea_event("click", f"clicked {action_name} (loop {loop})")
        _lap(f"{action_name.upper()} clicked")

        # Wait for advance — progress meter change OR confirmation OR
        # button signature change OR validation error appearing.
        new_progress = _wait_for_progress_change(
            driver, progress, timeout_s=click_wait_s,
            previous_state=before_state,
            previous_signature=before_step_sig)
        _lap(f"wait-for-advance returned (cap {click_wait_s}s)")
        # MutationObserver-based DOM-idle wait. Adaptive: fast pages settle
        # in ~50ms, slow pages get up to the cap.
        # User 2026-06-09 (afternoon): "add that much of time delay so that
        # the page loads and settle". Bumped idle 200→350ms and cap 2.0→3.5s
        # so a page that's still hydrating widgets (lazy-mounted upload
        # buttons, validation labels, the resume picker rendering its
        # library) doesn't get skipped.
        try:
            _settle_idle_ms = int(os.environ.get(
                "AUTO_APPLY_EASY_SETTLE_IDLE_MS", "350"))
        except Exception:
            _settle_idle_ms = 350
        try:
            _settle_max_ms = int(os.environ.get(
                "AUTO_APPLY_EASY_SETTLE_MAX_MS", "3500"))
        except Exception:
            _settle_max_ms = 3500
        _settle_result = _wait_for_modal_settled(
            driver, idle_ms=_settle_idle_ms, max_ms=_settle_max_ms, log=log)
        _lap(f"modal-settle: {_settle_result} (idle={_settle_idle_ms}ms cap={_settle_max_ms}ms)")
        advanced = False
        if new_progress is not None and new_progress != progress:
            advanced = True
        elif _is_confirmation(driver):
            advanced = True
        if not advanced and before_step_sig:
            try:
                after_step_sig = _easy_apply_step_signature(driver)
            except Exception:
                after_step_sig = ""
            if after_step_sig and after_step_sig != before_step_sig:
                advanced = True
        if not advanced:
            # Re-check the primary button — if its text changed, we advanced.
            _new_btn = _find_any_visible_primary_button(driver)
            if _new_btn is not None:
                try:
                    _new_text = ((_new_btn.text or "") + " " +
                                 (_new_btn.get_attribute("aria-label") or "")
                                ).strip().lower()[:80]
                except Exception:
                    _new_text = ""
                if _new_text and _new_text != button_sig:
                    advanced = True

        if advanced:
            last_progress = new_progress if new_progress is not None else last_progress
            last_button_signature = button_sig
            last_transition_at = time.time()
            consecutive_no_advance = 0
            ea_event("advance", f"step advanced after {action_name}")
            # New step — let the widget-upload fallback try again here.
            widget_upload_failed.clear()
        else:
            consecutive_no_advance += 1
            ea_event("advance", f"{action_name} click did NOT advance the "
                                f"step (attempt {consecutive_no_advance})",
                     ok=False)
            if _has_validation_errors(driver):
                log(f"[easy-apply] {action_name} click revealed validation "
                    f"errors — refilling on next loop")
                ea_event("validation", "validation errors visible after "
                                       f"{action_name} click", ok=False)
                # User 2026-06-09: with the new outer hand-off loop in
                # general_auto_apply.py (deterministic ↔ SOM ↔ deterministic),
                # we want to escalate fast when validation keeps blocking the
                # same step. Dropped 3 → 2: one retry after the first
                # validation_blocked (gives the auto-refill a chance to see
                # any newly-revealed required fields), then bail to SOM
                # rescue. SOM's numbered-box screenshot resolves the
                # specific blocking question faster than another deterministic
                # retry pass.
                if consecutive_no_advance >= 2:
                    return EasyApplyResult(
                        status="handoff", reason="validation_blocked",
                        loops=loop, final_progress=progress,
                        states_seen=states_seen)

    return EasyApplyResult(
        status="handoff", reason="max_loops_exceeded",
        loops=max_loops, final_progress=last_progress,
        states_seen=states_seen)


def _scroll_modal_to_cta(driver) -> bool:
    """Scroll the Easy Apply modal's internal scroll container to the bottom
    so footer CTAs (Next / Review / Submit) come into the visible viewport.

    User 2026-06-08: in split-screen the modal is narrower and the footer
    CTA falls below the fold. `_find_any_visible_primary_button` filters by
    visibility, so without scrolling first the button is treated as missing
    and the loop stalls.

    Walks current context first, then default content + each visible iframe
    via Selenium so the iframe-form / parent-footer split is handled. JS
    finds the deepest visible scrollable ancestor of any primary button
    candidate and sets scrollTop = scrollHeight on it (also scrolls window
    as a belt-and-suspenders).
    """
    _JS = r"""
        function isVisible(el){
            if (!el) return false;
            try {
                var s = getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden') return false;
                if (parseFloat(s.opacity || '1') < 0.05) return false;
            } catch(e) { return false; }
            return true;
        }
        function findScrollableAncestor(el){
            var n = el;
            while (n && n !== document.body) {
                try {
                    var s = getComputedStyle(n);
                    var oy = s.overflowY || s.overflow || '';
                    if ((oy === 'auto' || oy === 'scroll') && n.scrollHeight > n.clientHeight + 4) {
                        return n;
                    }
                } catch(e){}
                n = n.parentElement;
            }
            return null;
        }
        // Candidate: any modal-scope primary CTA (covers Next/Review/Submit
        // and any obfuscated-class equivalents inside a footer).
        var candSel = (
            "button[data-live-test-easy-apply-submit-button],"
            + "button[data-live-test-easy-apply-review-button],"
            + "button[data-live-test-easy-apply-next-button],"
            + "button.artdeco-button--primary,"
            + "button[aria-label*='Submit' i],"
            + "button[aria-label*='Review' i],"
            + "button[aria-label*='Continue' i],"
            + "[class*='footer'] button"
        );
        var cands = document.querySelectorAll(candSel);
        var scrolled = false;
        for (var i = 0; i < cands.length; i++) {
            var c = cands[i];
            var sc = findScrollableAncestor(c);
            if (sc) {
                sc.scrollTop = sc.scrollHeight;
                scrolled = true;
            }
            try { c.scrollIntoView({block:'center', behavior:'instant'}); }
            catch(e){}
        }
        // Belt: also scroll the modal scope itself to the bottom if it's
        // a scroll container.
        var modalSels = [
            "div.jobs-easy-apply-modal__content",
            "div.jobs-easy-apply-content",
            "[role='dialog']",
            "[aria-modal='true']",
            "div.artdeco-modal__content"
        ];
        for (var s2 = 0; s2 < modalSels.length; s2++) {
            var nodes = document.querySelectorAll(modalSels[s2]);
            for (var n2 = 0; n2 < nodes.length; n2++) {
                var m = nodes[n2];
                if (!isVisible(m)) continue;
                if (m.scrollHeight > m.clientHeight + 4) {
                    m.scrollTop = m.scrollHeight;
                    scrolled = true;
                }
            }
        }
        // Last resort: window scroll (covers parent-footer variants).
        try { window.scrollTo(0, document.body.scrollHeight); } catch(e){}
        return scrolled;
    """
    scrolled_any = False
    # Current context
    try:
        if driver.execute_script(_JS):
            scrolled_any = True
    except Exception:
        pass
    # Default content + each visible iframe via Selenium so cross-context
    # footer scopes also get scrolled.
    try:
        driver.switch_to.default_content()
        if driver.execute_script(_JS):
            scrolled_any = True
    except Exception:
        pass
    try:
        frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
    except Exception:
        frames = []
    for frame in frames:
        try:
            if not frame.is_displayed():
                continue
            sz = frame.size or {}
            if sz.get("width", 0) < 250 or sz.get("height", 0) < 150:
                continue
            driver.switch_to.default_content()
            driver.switch_to.frame(frame)
            if driver.execute_script(_JS):
                scrolled_any = True
        except Exception:
            try: driver.switch_to.default_content()
            except Exception: pass
            continue
    # Return to the form iframe so the next fill pass operates there.
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    try:
        _switch_to_easy_apply_form_context(driver)
    except Exception:
        pass
    # Brief settle so async layout reflows before the next visibility probe.
    time.sleep(0.18)
    return scrolled_any


# ──────────────────────────────────────────────────────────────────────────
# Unified Easy Apply Driver — 2026-06-08 redesign
# Single code path: CLICK → DETECT → FILL → SUBMIT
# No Gemini fallback for navigation. Gemini only answers screening questions.
# ──────────────────────────────────────────────────────────────────────────

def _poll_for_modal(driver, timeout: float = 8.0, log=print) -> Optional[WebElement]:
    """5-strategy modal detection cascade + activeElement climb + shadow DOM.

    LinkedIn's SDUI renders the Easy Apply modal with obfuscated class names
    that break class-based selectors. This polls 5 strategies sequentially:
      1. Visible iframe ≥300×200 — polls for up to 3s after switching to
         let React/SDUI bootstrap before rejecting.
      2. [aria-modal='true'] element (ARIA spec attribute, survives redesigns).
      3. Fixed/absolute-positioned overlay >300×200 containing form fields.
      4. document.activeElement climb — after CDP click, climb from focused
         element to find the modal container.
      5. Generic positioned overlay (relative/sticky with z-index) + shadow DOM.

    NOTE: is_displayed() is deliberately avoided for all strategies because
    LinkedIn's modal uses position:fixed, which means offsetParent is null,
    causing is_displayed() to always return False.
    """
    deadline = time.time() + max(0.0, timeout)
    while time.time() < deadline:
        # Strategy 1: visible iframe with form fields.
        # Sorts candidates by area ascending — the modal is smaller than a
        # page-wrapper iframe. Polls for up to 3s after switch to let React
        # bootstrap before rejecting.
        try:
            candidates = driver.execute_script(r"""
                var frames = document.querySelectorAll('iframe');
                var results = [];
                for (var i = 0; i < frames.length; i++) {
                    try {
                        var s = getComputedStyle(frames[i]);
                        if (s.display === 'none' || s.visibility === 'hidden') continue;
                        var r = frames[i].getBoundingClientRect();
                        if (r.width >= 300 && r.height >= 200)
                            results.push({idx: i, area: r.width * r.height});
                    } catch(e) { continue; }
                }
                results.sort(function(a,b){ return a.area - b.area; });
                return results.map(function(x){ return x.idx; });
            """) or []
            if candidates:
                driver.switch_to.default_content()
                all_frames = driver.find_elements(By.CSS_SELECTOR, "iframe")
                for idx in candidates:
                    try:
                        if idx >= len(all_frames):
                            continue
                        driver.switch_to.default_content()
                        driver.switch_to.frame(all_frames[idx])
                        # Async wait: poll for form content up to ~3s
                        _found = False
                        for _wait_i in range(10):
                            if _current_context_has_easy_apply_form(driver):
                                _found = True
                                break
                            time.sleep(0.3)
                        if not _found:
                            _dump = driver.execute_script(r"""
                                try {
                                    var t = (document.body ? document.body.innerText.substring(0, 200) : '(no body)');
                                    var h = document.querySelectorAll('input, select, textarea').length;
                                    return 'text="' + t.replace(/\n/g, ' ').trim().substring(0, 120) + '" fields=' + h;
                                } catch(e) { return '(error: ' + e.message + ')'; }
                            """) or "?"
                            log(f"[diag-iframe] idx={idx} rejected (no form): {_dump}")
                            continue
                        # Iframe has form fields — return it. The page-wrapper
                        # iframe will be rejected later by button verification
                        # in _ensure_modal_open if the modal hasn't loaded.
                        return all_frames[idx]
                    except Exception:
                        continue
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
        except Exception:
            try:
                driver.switch_to.default_content()
            except Exception:
                pass

        # Strategy 2: aria-modal
        try:
            modal_am = driver.execute_script(r"""
                var all = document.querySelectorAll('[aria-modal="true"]');
                for (var i = 0; i < all.length; i++) {
                    var el = all[i];
                    try {
                        var s = getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden') continue;
                        var r = el.getBoundingClientRect();
                        if (r.width >= 200 && r.height >= 100) return el;
                    } catch(e) { continue; }
                }
                return null;
            """)
            if modal_am is not None:
                return modal_am
        except Exception:
            pass

        # Strategy 3: fixed/absolute overlay with form fields (no class names)
        # Ranks candidates by proximity to viewport center, z-index, and field
        # count — prefers the actual modal over page-header false positives.
        try:
            overlay = driver.execute_script(r"""
                var all = document.querySelectorAll('div, section, aside, main, form');
                var best = null, bestScore = -999999;
                for (var i = 0; i < all.length; i++) {
                    var el = all[i];
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') continue;
                    if (parseFloat(s.opacity || '1') < 0.05) continue;
                    var pos = s.position;
                    if (pos !== 'fixed' && pos !== 'absolute') continue;
                    var r = el.getBoundingClientRect();
                    if (r.width < 200 || r.height < 150) continue;
                    var fields = el.querySelectorAll(
                        'input, textarea, select, [role="combobox"], fieldset'
                    );
                    if (fields.length === 0) continue;
                    var cx = r.left + r.width / 2;
                    var cy = r.top + r.height / 2;
                    var dist = Math.abs(cx - window.innerWidth / 2) + Math.abs(cy - window.innerHeight / 2);
                    var z = parseInt(s.zIndex) || 0;
                    var score = -dist + z * 10 + fields.length * 5;
                    if (score > bestScore) { bestScore = score; best = el; }
                }
                if (best) { window.__easy_apply_scope_el = best; return best; }
                return null;
            """)
            if overlay is not None:
                return overlay
        except Exception:
            pass

        # Strategy 4: activeElement climb — after CDP click, climb from focused
        # element to find the modal container. Also handles shadow DOM: if the
        # active element is inside a shadow root, returns the shadow host.
        try:
            modal_ae = driver.execute_script(r"""
                var el = document.activeElement;
                if (!el || el === document.body || el === document.documentElement) return null;
                // Shadow DOM fast-path: if activeElement is in a shadow root,
                // return the host immediately (skip the parent climb).
                try {
                    var aeRoot = el.getRootNode();
                    if (aeRoot instanceof ShadowRoot) {
                        var aeHost = aeRoot.host;
                        if (aeHost) {
                            var aeR = aeHost.getBoundingClientRect();
                            if (aeR.width >= 200 && aeR.height >= 100) {
                                window.__easy_apply_scope_el = aeHost;
                                return aeHost;
                            }
                        }
                    }
                } catch(e) {}
                while (el && el !== document.body) {
                    var tag = (el.tagName || '').toLowerCase();
                    if (tag === 'iframe') {
                        try {
                            var r = el.getBoundingClientRect();
                            if (r.width >= 200 && r.height >= 100) return el;
                        } catch(e) {}
                        return null;
                    }
                    var fields = el.querySelectorAll(
                        'input, textarea, select, [role="combobox"]'
                    );
                    if (fields.length > 0) {
                        var s = getComputedStyle(el);
                        if (s.display !== 'none' && s.visibility !== 'hidden') {
                            var r = el.getBoundingClientRect();
                            if (r.width >= 200 && r.height >= 100) {
                                window.__easy_apply_scope_el = el;
                                return el;
                            }
                        }
                    }
                    el = el.parentElement;
                }
                return null;
            """)
            if modal_ae is not None:
                return modal_ae
        except Exception:
            pass

        # Strategy 5: generic positioned overlay + shadow DOM.
        # Catches modal containers with position:relative/sticky + z-index
        # that are missed by strategies 1-4. Ranks by proximity to center,
        # z-index, and field count. Also catches position:static elements
        # that are centered in the viewport (for React portals without
        # explicit positioning).
        try:
            overlay_g = driver.execute_script(r"""
                function isFieldy(el) {
                    return el.querySelectorAll('input:not([type=hidden]), textarea, select, [role="combobox"]').length;
                }
                var all = document.querySelectorAll('div, section, aside, form, article, main');
                var best = null, bestScore = -999999;
                for (var i = 0; i < all.length; i++) {
                    var el = all[i];
                    var s = getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden') continue;
                    if (parseFloat(s.opacity || '1') < 0.05) continue;
                    var pos = s.position;
                    if (pos === 'fixed' || pos === 'absolute') continue;
                    var r = el.getBoundingClientRect();
                    if (r.width < 200 || r.height < 100) continue;
                    var fields = isFieldy(el);
                    if (fields === 0) continue;
                    var cx = r.left + r.width / 2;
                    var cy = r.top + r.height / 2;
                    var dist = Math.abs(cx - window.innerWidth / 2) + Math.abs(cy - window.innerHeight / 2);
                    var z = parseInt(s.zIndex) || 0;
                    // Score centered-ness, z-index, field count
                    var score = -dist + z * 8 + fields * 5;
                    // Bonus for relative/sticky, slight for static (likely modal)
                    if (pos === 'relative' || pos === 'sticky') score += 20;
                    if (dist < 200) score += 50;  // very close to center
                    if (score > bestScore) { bestScore = score; best = el; }
                }
                if (best) { window.__easy_apply_scope_el = best; return best; }
                // Shadow DOM search
                try {
                    var sr_candidates = document.querySelectorAll('*');
                    for (var i = 0; i < sr_candidates.length; i++) {
                        var sr = sr_candidates[i].shadowRoot;
                        if (sr) {
                            var fields = sr.querySelectorAll('input:not([type=hidden]), textarea, select');
                            if (fields.length > 0) {
                                var r = sr_candidates[i].getBoundingClientRect();
                                if (r.width >= 200 && r.height >= 100) {
                                    window.__easy_apply_scope_el = sr_candidates[i];
                                    return sr_candidates[i];
                                }
                            }
                        }
                    }
                } catch(e) {}
                return null;
            """)
            if overlay_g is not None:
                return overlay_g
        except Exception:
            pass

        # Strategy 6: HTML <dialog> element (native modal dialog, top-layer).
        # LinkedIn may use <dialog showModal()> which renders outside normal
        # z-index stacking context — invisible to position-based strategies.
        try:
            dialog_el = driver.execute_script(r"""
                var d = document.querySelector('dialog[open]');
                if (!d) return null;
                var s = getComputedStyle(d);
                if (s.display === 'none') return null;
                var r = d.getBoundingClientRect();
                if (r.width >= 100 && r.height >= 100) {
                    window.__easy_apply_scope_el = d;
                    return d;
                }
                return null;
            """)
            if dialog_el is not None:
                return dialog_el
        except Exception:
            pass

        # Strategy 7: elementsFromPoint — find what's visually topmost at the
        # viewport center (after CDP click, the modal should overlay there).
        # When a leaf element (e.g. <input>) is found, climbs parents to find
        # the modal-sized container.
        try:
            ep_el = driver.execute_script(r"""
                function climbForContainer(el, minW, minH) {
                    var cur = el;
                    while (cur && cur !== document.body && cur !== document.documentElement) {
                        var cr = cur.getBoundingClientRect();
                        if (cr.width >= minW && cr.height >= minH) {
                            var cs = getComputedStyle(cur);
                            if (cs.display !== 'none' && cs.visibility !== 'hidden') {
                                return cur;
                            }
                        }
                        cur = cur.parentElement;
                    }
                    return null;
                }
                var points = [
                    [window.innerWidth / 2, window.innerHeight / 2],
                    [window.innerWidth * 0.3, window.innerHeight / 2],
                    [window.innerWidth * 0.7, window.innerHeight / 2],
                    [window.innerWidth / 2, window.innerHeight * 0.4],
                    [window.innerWidth / 2, window.innerHeight * 0.6],
                    [81, 310],  // where Easy Apply button was clicked
                ];
                for (var p = 0; p < points.length; p++) {
                    var px = points[p][0], py = points[p][1];
                    try {
                        var els = document.elementsFromPoint(px, py);
                        for (var i = els.length - 1; i >= 0; i--) {
                            var el = els[i];
                            var tag = (el.tagName || '').toLowerCase();
                            if (tag === 'body' || tag === 'html') continue;
                            var fields = el.querySelectorAll(
                                'input:not([type=hidden]), textarea, select, [role="combobox"]'
                            );
                            if (fields.length > 0) {
                                var container = climbForContainer(el, 200, 100);
                                if (container) {
                                    window.__easy_apply_scope_el = container;
                                    return container;
                                }
                                // No big container found — use the element itself
                                // (scope search will find siblings)
                                window.__easy_apply_scope_el = el;
                                return el;
                            }
                            if (tag === 'dialog' || el.getAttribute('role') === 'dialog') {
                                var container = climbForContainer(el, 100, 100);
                                if (container) {
                                    window.__easy_apply_scope_el = container;
                                    return container;
                                }
                            }
                        }
                    } catch(e) { continue; }
                }
                return null;
            """)
            if ep_el is not None:
                return ep_el
        except Exception:
            pass

        # Strategy 8: <dialog> without [open] attribute — some frameworks
        # manage dialog visibility via CSS class instead of the open attribute.
        try:
            dialog_css = driver.execute_script(r"""
                var all = document.querySelectorAll('dialog');
                for (var i = 0; i < all.length; i++) {
                    var d = all[i];
                    var s = getComputedStyle(d);
                    if (s.display === 'none' || s.visibility === 'hidden') continue;
                    var r = d.getBoundingClientRect();
                    if (r.width >= 100 && r.height >= 100) {
                        window.__easy_apply_scope_el = d;
                        return d;
                    }
                }
                return null;
            """)
            if dialog_css is not None:
                return dialog_css
        except Exception:
            pass

        # Strategy 9: Content-replacement detection.
        # LinkedIn SDUI may re-render the root div's content with the Easy Apply
        # form (SPA-style) instead of using an overlay/iframe. Detect this by
        # monitoring total form field count — Easy Apply adds many fields.
        # Baseline is captured on first call and persists across retries.
        try:
            modal_cr = driver.execute_script(r"""
                if (typeof window.__ea_field_baseline === 'undefined') {
                    window.__ea_field_baseline = document.querySelectorAll(
                        'input:not([type=hidden]), textarea, select'
                    ).length;
                }
                var cur = document.querySelectorAll(
                    'input:not([type=hidden]), textarea, select'
                ).length;
                // Easy Apply form adds many more fields than the job listing page
                if (cur >= window.__ea_field_baseline + 3 && cur >= 4) {
                    var body = (document.body.innerText || '').toLowerCase();
                    var hasMarker = body.indexOf('contact info') !== -1 ||
                                    body.indexOf('mobile phone') !== -1 ||
                                    body.indexOf('resume') !== -1;
                    if (hasMarker) {
                        // Find element with most form fields
                        var all = document.querySelectorAll('div, section, form, article, main');
                        var best = null, bestCnt = 0;
                        for (var i = 0; i < all.length; i++) {
                            try {
                                var el = all[i];
                                var s = getComputedStyle(el);
                                if (s.display === 'none' || s.visibility === 'hidden') continue;
                                var r = el.getBoundingClientRect();
                                if (r.width < 200 || r.height < 100) continue;
                                var cnt = el.querySelectorAll('input:not([type=hidden]), textarea, select').length;
                                if (cnt > bestCnt) { bestCnt = cnt; best = el; }
                            } catch(e) { continue; }
                        }
                        if (best) {
                            window.__easy_apply_scope_el = best;
                            // Keep baseline so subsequent calls in same session
                            // don't re-detect the already-loaded form
                            return best;
                        }
                    }
                }
                return null;
            """)
            if modal_cr is not None:
                return modal_cr
        except Exception:
            pass

        # Strategy 10: Shadow DOM detection via getRootNode().
        # LinkedIn SDUI may render the modal inside a closed shadow root that
        # is invisible to querySelectorAll. getRootNode() returns the ShadowRoot
        # even for closed mode; shadowRoot.host gives the element to scope to.
        try:
            shadow_host = driver.execute_script(r"""
                // Check if document.activeElement is inside a shadow root
                var ae = document.activeElement;
                if (ae && ae !== document.body && ae !== document.documentElement) {
                    var rn = (typeof ae.getRootNode === 'function') ? ae.getRootNode() : null;
                    if (rn && rn instanceof ShadowRoot) {
                        var host = rn.host;
                        if (host) {
                            var hr = host.getBoundingClientRect();
                            if (hr.width >= 100 && hr.height >= 100) {
                                window.__easy_apply_scope_el = host;
                                return host;
                            }
                        }
                    }
                }
                // Check elementsFromPoint at multiple points for shadow roots
                var pts = [
                    [window.innerWidth / 2, window.innerHeight / 2],
                    [window.innerWidth * 0.3, window.innerHeight / 2],
                    [window.innerWidth * 0.7, window.innerHeight / 2],
                    [window.innerWidth / 2, window.innerHeight * 0.4],
                    [window.innerWidth / 2, window.innerHeight * 0.6],
                ];
                for (var p = 0; p < pts.length; p++) {
                    try {
                        var tpEl = document.elementFromPoint(pts[p][0], pts[p][1]);
                        if (!tpEl) continue;
                        var rn = (typeof tpEl.getRootNode === 'function') ? tpEl.getRootNode() : null;
                        if (rn && rn instanceof ShadowRoot) {
                            var host = rn.host;
                            if (host) {
                                var hr = host.getBoundingClientRect();
                                if (hr.width >= 100 && hr.height >= 100) {
                                    window.__easy_apply_scope_el = host;
                                    return host;
                                }
                            }
                        }
                    } catch(e) { continue; }
                }
                return null;
            """)
            if shadow_host is not None:
                return shadow_host
        except Exception:
            pass

        time.sleep(0.3)
    return None


def _ensure_modal_open(driver, log=print) -> Optional[WebElement]:
    """Detect the Easy Apply modal that the caller already opened.
    
    Caller (general_auto_apply.py's click_linkedin_primary_apply) handles the
    CDP click. This just detects the open modal so we can fill + submit.
    
    For non-iframe modals, verifies the element actually contains Easy Apply
    navigation buttons (Next/Review/Submit) to reject false positives from
    main-page fixed/absolute elements with form fields.
    
    If a false positive is rejected, polls again for a better candidate.
    Returns the modal element or None if detection times out.
    """
    modal = _poll_for_modal(driver, timeout=8.0, log=log)
    if modal is not None:
        # Log what element was detected for debugging
        _detag = _get_element_info(driver, modal)
        log(f"[unified-easy-apply] Candidate: {_detag}")
        try:
            if _modal_is_valid(driver, modal, log=log):
                return modal
        except Exception as _vexc:
            log(f"[unified-easy-apply] Candidate went stale during validation: {_vexc}")
        # Keep polling — modal may not have rendered yet, or a better
        # candidate may appear.
        for _retry in range(6):
            modal2 = _poll_for_modal(driver, timeout=1.5, log=log)
            if modal2 is None:
                continue
            _dt2 = _get_element_info(driver, modal2)
            log(f"[unified-easy-apply] Retry {_retry+1}: {_dt2}")
            try:
                if _modal_is_valid(driver, modal2, log=log):
                    return modal2
            except Exception as _vexc:
                log(f"[unified-easy-apply] Retry candidate stale: {_vexc}")
                continue

    log("[unified-easy-apply] Modal not detected after 8s.")
    return None


def _modal_is_valid(driver, modal: WebElement, log=print) -> bool:
    """Verify a detected modal element actually contains Easy Apply content.
    
    For iframes: switches into the iframe and checks for Easy Apply navigation
    buttons inside. For non-iframes: checks the element's descendants.
    """
    try:
        tag = (modal.tag_name or "").lower()
    except Exception as exc:
        log(f"[unified-easy-apply] modal candidate stale before tag read: {exc}")
        return False

    if tag == "iframe":
        try:
            driver.switch_to.default_content()
            driver.switch_to.frame(modal)
            if _current_context_has_easy_apply_form(driver):
                has_buttons = driver.execute_script(r"""
                    var buttons = document.querySelectorAll('button, [role="button"]');
                    for (var i = 0; i < buttons.length; i++) {
                        try {
                            var b = buttons[i];
                            var s = getComputedStyle(b);
                            if (s.display === 'none' || s.visibility === 'hidden') continue;
                            var text = (b.textContent || b.getAttribute('aria-label') || '').toLowerCase();
                            if (text.indexOf('next') !== -1 || text.indexOf('submit') !== -1 ||
                                text.indexOf('review') !== -1 || text.indexOf('continue') !== -1)
                                return true;
                        } catch(e) {}
                    }
                    return false;
                """)
                if has_buttons:
                    driver.switch_to.default_content()
                    log("[unified-easy-apply] Iframe verified: has Easy Apply buttons.")
                    return True
                driver.switch_to.default_content()
                parent_btn = _find_action_button_any_context(
                    driver,
                    _SUBMIT_SELECTORS + _REVIEW_SELECTORS + _NEXT_SELECTORS,
                    _SUBMIT_TEXTS + _REVIEW_TEXTS + _NEXT_TEXTS,
                    include_disabled=True,
                )
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
                if parent_btn is not None:
                    log("[unified-easy-apply] Iframe verified: form fields inside iframe, footer CTA in parent.")
                    return True
            driver.switch_to.default_content()
            log("[unified-easy-apply] Iframe rejected: no Easy Apply buttons inside.")
            return False
        except Exception:
            try: driver.switch_to.default_content()
            except: pass
            return False
    else:
        try:
            if _modal_contains_easy_apply_buttons(driver, modal):
                return True
        except Exception as exc:
            log(f"[unified-easy-apply] non-iframe modal validation stale: {exc}")
            return False
        try:
            return bool(driver.execute_script(r"""
                var el = arguments[0];
                if (!el || !el.isConnected) return false;
                function visible(node){
                    if (!node) return false;
                    try {
                        var s = getComputedStyle(node);
                        if (s.display === 'none' || s.visibility === 'hidden') return false;
                        if (parseFloat(s.opacity || '1') < 0.05) return false;
                        var r = node.getBoundingClientRect();
                        return r.width >= 4 && r.height >= 4;
                    } catch(e) { return false; }
                }
                function deepText(root) {
                    if (!root) return '';
                    if (root.nodeType === 3) return root.textContent || '';
                    var t = '';
                    try {
                        if (root.shadowRoot) t += deepText(root.shadowRoot);
                        if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                            var assigned = root.assignedElements ? root.assignedElements() : [];
                            for (var a = 0; a < assigned.length; a++) t += deepText(assigned[a]);
                        }
                        for (var c = root.firstChild; c; c = c.nextSibling) t += deepText(c);
                    } catch(e) {}
                    return t;
                }
                function deepQueryAll(root, sel) {
                    var out = [];
                    if (!root) return out;
                    try { out = out.concat(Array.from(root.querySelectorAll(sel))); } catch(e) {}
                    try {
                        if (root.shadowRoot) {
                            out = out.concat(Array.from(root.shadowRoot.querySelectorAll(sel)));
                            for (var i = 0; i < root.shadowRoot.children.length; i++)
                                out = out.concat(deepQueryAll(root.shadowRoot.children[i], sel));
                        }
                        if (root.tagName && root.tagName.toLowerCase() === 'slot') {
                            var assigned = root.assignedElements ? root.assignedElements() : [];
                            for (var a = 0; a < assigned.length; a++)
                                out = out.concat(deepQueryAll(assigned[a], sel));
                        }
                        for (var j = 0; j < root.children.length; j++)
                            out = out.concat(deepQueryAll(root.children[j], sel));
                    } catch(e) {}
                    return out;
                }
                var text = deepText(el).toLowerCase();
                var hasMarker = text.indexOf('apply to') !== -1 ||
                    text.indexOf('contact info') !== -1 ||
                    text.indexOf('mobile phone') !== -1 ||
                    text.indexOf('phone country code') !== -1 ||
                    text.indexOf('email address') !== -1 ||
                    text.indexOf('resume') !== -1 ||
                    text.indexOf('cover letter') !== -1 ||
                    text.indexOf('review your application') !== -1 ||
                    text.indexOf('submit application') !== -1 ||
                    text.indexOf('easy apply') !== -1;
                var hasFields = deepQueryAll(
                    el, 'input, textarea, select, [role="combobox"], fieldset'
                ).some(visible);
                return hasMarker && hasFields;
            """, modal))
        except Exception:
            return False


def _get_element_info(driver, el: WebElement) -> str:
    """Return a short diagnostic string for a detected element."""
    try:
        return (driver.execute_script(r"""
            try {
                var tag = arguments[0].tagName.toLowerCase();
                var id = arguments[0].id || '';
                var cls = (arguments[0].className || '').substring(0, 40);
                var r = arguments[0].getBoundingClientRect();
                return tag + '#' + id + (cls ? '.' + cls.replace(/ /g, '.') : '') +
                       ' [' + Math.round(r.width) + 'x' + Math.round(r.height) + ']';
            } catch(e) { return '(error)'; }
        """, el) or "?")
    except Exception:
        return "?"


def _modal_contains_easy_apply_buttons(driver, modal_el: WebElement) -> bool:
    """Return True if the given modal element contains Easy Apply navigation buttons."""
    try:
        return bool(driver.execute_script(r"""
            var el = arguments[0];
            var buttons = el.querySelectorAll('button, [role="button"]');
            for (var i = 0; i < buttons.length; i++) {
                try {
                    var s = getComputedStyle(buttons[i]);
                    if (s.display === 'none' || s.visibility === 'hidden') continue;
                    var text = (buttons[i].textContent || buttons[i].getAttribute('aria-label') || '').toLowerCase();
                    if (text.indexOf('next') !== -1 || text.indexOf('submit') !== -1 ||
                        text.indexOf('review') !== -1 || text.indexOf('continue') !== -1)
                        return true;
                } catch(e) { continue; }
            }
            return false;
        """, modal_el))
    except Exception:
        return False


def _collect_state_diag(driver) -> dict:
    """Tiny diagnostic snapshot used when we bail with no_primary_button."""
    try:
        return driver.execute_script(r"""
            function n(s){ try { return document.querySelectorAll(s).length; }
                           catch(e){ return -1; } }
            return {
                role_dialog: n('[role="dialog"]'),
                aria_modal: n('[aria-modal="true"]'),
                artdeco_primary: n('button.artdeco-button--primary'),
                iframes: n('iframe'),
                inputs: n('input'),
                selects: n('select'),
                visible_buttons: (function(){
                    var c = 0;
                    document.querySelectorAll('button').forEach(function(b){
                        try {
                            var s = getComputedStyle(b);
                            if (s.display !== 'none' && s.visibility !== 'hidden') c++;
                        } catch(e){}
                    });
                    return c;
                })()
            };
        """) or {}
    except Exception:
        return {}


def _log_terminal_diag(driver, log=print):
    """Print concise diagnostic to terminal so user can paste it for debugging.

    Call this on failure paths in easy_apply_driver. Output is compact enough
    to paste into a chat message. Shows button text, context info, field counts.
    """
    try:
        _ctx = driver.execute_script(r"""
            var info = {url: location.href, in_iframe: window !== window.top};
            // Visible buttons with text (class-agnostic, max 20 chars)
            info.buttons = [];
            var cands = document.querySelectorAll('button, [role="button"], input[type="submit"], input[type="button"]');
            for (var i = 0; i < cands.length; i++) {
                try {
                    var s = getComputedStyle(cands[i]);
                    if (s.display === 'none' || s.visibility === 'hidden') continue;
                    var r = cands[i].getBoundingClientRect();
                    if (r.width < 10 || r.height < 10) continue;
                    var text = (cands[i].textContent || cands[i].getAttribute('aria-label') || cands[i].value || '').trim().substring(0, 25);
                    if (text) info.buttons.push(text);
                } catch(e) {}
            }
            // Form fields
            info.fields = {
                inputs: document.querySelectorAll('input:not([type=hidden])').length,
                selects: document.querySelectorAll('select').length,
                textareas: document.querySelectorAll('textarea').length,
            };
            // Scroll state
            info.scroll_y = window.scrollY;
            info.body_h = document.body.scrollHeight;
            info.vp_h = window.innerHeight;
            return info;
        """) or {}
        log("[diag-btn] " + " | ".join(_ctx.get("buttons", []) or ["(none)"]))
        _f = _ctx.get("fields", {})
        log(f"[diag-ctx] iframe={_ctx.get('in_iframe')} "
            f"inputs={_f.get('inputs')} selects={_f.get('selects')} "
            f"textarea={_f.get('textareas')} "
            f"scroll={_ctx.get('scroll_y')}/{_ctx.get('body_h')} "
            f"vp={_ctx.get('vp_h')}")
    except Exception as e:
        log(f"[diag-err] {e}")


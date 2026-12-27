"""
apply_health.py — external apply health-and-recovery helpers.

Bundles the fixes for failure classes the user identified on 2026-06-07:

  1. SOM doesn't label fields that ARE in viewport (custom widgets).
     → `find_unlabeled_required` cross-checks the SOM map against the live
       DOM and returns the gap so the caller can scroll/expand/surface.

  2. SOM labels a field but Gemini ignores it; sometimes Gemini says DONE
     while required fields are still empty.
     → `check_completeness` enumerates empty-required fields with labels so
       the DONE/Submit gate can refuse and tell Gemini exactly what's missing.

  3. Local code executes the action but it lands in the wrong place / wrong
     value; sometimes triggers CAPTCHA.
     → `FieldFailureTracker` counts per-field exec failures by stable id
       (label-derived, scroll-resistant) and signals when to escalate input
       method.

  4. CAPTCHA appears on any action (TYPE, CLICK, SELECT, CHECK, …) on
     bot-strict hosts.
     → `CaptchaSnapshot` + `mark_captcha_appearance` detect first appearance,
       `StrictBotStore` remembers the host so the next apply starts with
       OS-level input (Win32 SendInput → real `isTrusted=true` events).

  5. Scrolls overshoot — `_ensure_empty_required_visible` plus Gemini's own
     SCROLL action stacks up and labels disappear.
     → `ScrollBudget` — only one auto-scroll per turn; cancelled if Gemini
       itself emitted SCROLL.

Pure helpers. No imports from `external_apply_som`; the orchestrator wires
them in. Drop in and use; each helper is opt-in.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse


# ---------------------------------------------------------------------------
# Storage paths
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
_STORE_DIR = os.path.join(_HERE, "others")
os.makedirs(_STORE_DIR, exist_ok=True)
_STRICT_BOT_PATH = os.path.join(_STORE_DIR, "strict_bot.json")


# ---------------------------------------------------------------------------
# Host helpers
# ---------------------------------------------------------------------------

def host_of(url: str) -> str:
    try:
        h = (urlparse(url or "").hostname or "").lower()
        if h.startswith("www."):
            h = h[4:]
        return h
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Strict-bot host registry
# ---------------------------------------------------------------------------

class StrictBotStore:
    """Hosts where typing/clicking via JS-dispatched events has triggered a
    CAPTCHA. On subsequent applies, the executor uses OS-level Win32
    SendInput from the start. JSON-backed so it survives restarts.

    Entry schema:
        { "host": {"first_seen": iso, "last_seen": iso, "reason": "...",
                   "hits": int} }
    """

    def __init__(self, path: str = _STRICT_BOT_PATH, ttl_days: int = 30):
        self._path = path
        self._ttl = ttl_days * 86400
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                self._data = json.load(f) or {}
        except Exception:
            self._data = {}

    def _save(self) -> None:
        try:
            tmp = self._path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, sort_keys=True)
            os.replace(tmp, self._path)
        except Exception:
            pass

    def contains(self, host: str) -> bool:
        host = (host or "").lower()
        if not host:
            return False
        rec = self._data.get(host)
        if not rec:
            return False
        try:
            last = float(rec.get("last_seen_ts", 0))
            if time.time() - last > self._ttl:
                # Expired — remove and let SOM-first lane retry.
                del self._data[host]
                self._save()
                return False
        except Exception:
            pass
        return True

    def add(self, host: str, reason: str = "captcha_after_action") -> None:
        host = (host or "").lower()
        if not host:
            return
        now = time.time()
        rec = self._data.get(host, {})
        if not rec:
            rec = {"first_seen_ts": now, "first_seen": _iso(now), "hits": 0}
        rec["last_seen_ts"] = now
        rec["last_seen"] = _iso(now)
        rec["reason"] = reason
        rec["hits"] = int(rec.get("hits", 0)) + 1
        self._data[host] = rec
        self._save()

    def all(self) -> dict[str, dict[str, Any]]:
        return dict(self._data)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


# Module-level singleton — cheap to share across the apply loop.
strict_bot = StrictBotStore()


# ---------------------------------------------------------------------------
# Anti-bot detection — decides the input cascade (user 2026-06-12):
#   anti-bot host  → OS-level FIRST (real Win32 mouse/keyboard, full human
#                    event stream the behavioral detectors can't flag)
#   clean host     → CDP/JS FIRST  (fast, trusted DOM events, no focus
#                    dependency — so keystrokes never land in the URL bar)
#   UNSURE         → OS-level by default (user: "if confused use OS level")
# ---------------------------------------------------------------------------

# ── Commercial bot-management fingerprints (deep research 2026-06-12;
# microlinkhq/is-antibot + vendor breakdowns). Presence of ANY one means the
# host actively profiles automation → stealth OS-level input. Cookie markers
# are matched against Selenium get_cookies() (sees httpOnly cookies that
# document.cookie CANNOT — __cf_bm/_abck/datadome are all httpOnly).
#   name == marker | name.startswith(marker) | name.startswith(marker+digit)
_ANTIBOT_COOKIE_MARKERS = (
    # DataDome
    "datadome",
    # PerimeterX / HUMAN Security
    "_px", "_px2", "_px3", "_pxvid", "_pxde", "_pxhd",
    # Akamai Bot Manager
    "_abck", "ak_bmsc", "bm_sz", "bm_mi", "bm_sv", "bm_so", "bm_lso",
    # Cloudflare — cf_clearance ONLY (set after solving a challenge).
    # __cf_bm/_cfuvid are set by Cloudflare-as-CDN on a huge share of ALL
    # sites (live 2026-06-12: they classified clean Ashby as anti-bot and
    # degraded the whole run) — they prove CDN use, not bot management.
    "cf_clearance",
    # Imperva / Incapsula
    "incap_ses_", "visid_incap_", "nlbi_", "reese84",
    # AWS WAF
    "aws-waf-token",
    # Shape Security (ts01/bigipserver removed — plain F5 load-balancer
    # session cookies, not bot defense)
    "_shape",
    # hCaptcha
    "hc_accessibility",
)
# Script-src substrings (lowercased). Includes the literal Kasada SDK UUID.
_ANTIBOT_SCRIPT_MARKERS = (
    "datadome.co", "js.datadome.co", "tags.datadome.co", "/dd.js",
    "client.perimeterx.net", "px-cdn.net", "perimeterx", "captcha.px-cdn.net",
    "challenges.cloudflare.com",
    "incapsula", "imperva", "/_incapsula_resource",
    "kpsdk", "kasada", "149e9513-01fa-4fb0-aad4-566afd725d1b",
    "client-api.arkoselabs.com", "funcaptcha.com",
    "recaptcha/enterprise",
    "hcaptcha.com", "newassets.hcaptcha.com",
    # bare "shape"/"f5" removed — they substring-matched random script srcs
    # (live 2026-06-12 false positive on a clean host).
)
# JS globals hanging off window that only these vendors install.
_ANTIBOT_JS_GLOBALS = (
    "DataDome", "ddCaptcha", "dd",          # DataDome
    "bmak",                                  # Akamai Bot Manager
    "_px", "_pxAppId", "_pxConfig", "PX",   # PerimeterX / HUMAN
    "KPSDK",                                 # Kasada
    "awsWafIntegration", "AwsWafIntegration",  # AWS WAF
    "ak",                                    # Akamai (loose; gated below)
)
# Globals above that are too short/loose to trust alone — only count them
# when their VALUE looks like the vendor object, not a stray page variable.
_ANTIBOT_LOOSE_GLOBALS = {"dd", "ak", "PX"}
# Challenge / CAPTCHA DOM + document signals (the active block state).
_ANTIBOT_DOM_PROBE = r"""
try {
    var hits = [];
    // Cloudflare interstitial
    if (document.getElementById('challenge-running') ||
        document.getElementById('cf-challenge-running') ||
        document.querySelector('#cf-please-wait, .cf-browser-verification') ||
        /just a moment|checking your browser|attention required/i.test(
            document.title || '')) hits.push('cf-challenge');
    // DataDome captcha delivery iframe
    if (document.querySelector(
        'iframe[src*="captcha-delivery.com"], iframe[src*="geo.captcha"]'))
        hits.push('datadome-captcha');
    // PerimeterX block page
    if (document.querySelector('#px-captcha, [id^="px-"]'))
        hits.push('px-block');
    // hCaptcha / reCAPTCHA ENTERPRISE / Arkose widgets. Classic reCAPTCHA
    // v2 is intentionally EXCLUDED — it's a spam checkbox the captcha
    // solver already handles, embedded on clean hosts like Ashby (live
    // 2026-06-12: it false-flagged Ashby as anti-bot), not behavioral
    // bot management.
    if (document.querySelector(
        'iframe[src*="hcaptcha.com"], iframe[src*="recaptcha/enterprise"],'
        + ' iframe[src*="arkoselabs"], iframe[src*="funcaptcha"]'))
        hits.push('captcha-widget');
    return hits;
} catch (e) { return []; }
"""
_ANTIBOT_SCRIPTGLOBAL_PROBE = r"""
try {
    var hits = [];
    var scripts = document.getElementsByTagName('script');
    var srcs = '';
    for (var j = 0; j < scripts.length; j++) {
        srcs += ' ' + ((scripts[j].src || '').toLowerCase());
    }
    // also scan inline-script text for vendor markers (DataDome/Kasada
    // often bootstrap inline with no external src)
    var inlineHay = '';
    for (var z = 0; z < scripts.length && z < 60; z++) {
        if (!scripts[z].src) inlineHay += ' ' +
            ((scripts[z].textContent || '').slice(0, 400).toLowerCase());
    }
    var scriptMarkers = arguments[0];
    for (var k = 0; k < scriptMarkers.length; k++) {
        if (srcs.indexOf(scriptMarkers[k]) !== -1 ||
            inlineHay.indexOf(scriptMarkers[k]) !== -1) {
            hits.push('script:' + scriptMarkers[k]);
        }
    }
    var globals = arguments[1];
    var loose = arguments[2];
    for (var g = 0; g < globals.length; g++) {
        var name = globals[g];
        try {
            var v = window[name];
            if (typeof v === 'undefined' || v === null) continue;
            if (loose.indexOf(name) !== -1) {
                // only trust loose names when the value is an object/function
                if (typeof v === 'object' || typeof v === 'function')
                    hits.push('global:' + name);
            } else {
                hits.push('global:' + name);
            }
        } catch (e) {}
    }
    return hits;
} catch (e) { return ['__probe_error']; }
"""
# ATS host substrings with a KNOWN anti-bot posture. Workday/iCIMS/Taleo/
# SuccessFactors/Brassring/Avature frequently sit behind enterprise bot
# management + CAPTCHA-after-submit. Treat as anti-bot by default.
_ANTIBOT_HOST_HINTS = (
    "myworkdayjobs.com", "workday.com", "wd1.", "wd3.", "wd5.",
    "icims.com",
    "taleo.net",
    "successfactors.com", "sapsf.com", "sapsf.eu",
    "brassring.com", "kenexa.com",
    "avature.net",
    "oraclecloud.com", "oracle.com/recruiting",
)
# ATS hosts known to be CLEAN — no bot management, CDP/JS is safe and fast.
# Keeps the common friendly ATSes off the "unsure → OS" default so they get
# the reliable CDP path (live 2026-06-12: OS-level on Ashby typed into the
# URL bar when the window lost foreground).
_CLEAN_HOST_HINTS = (
    "ashbyhq.com", "ashbyhq",
    "lever.co",
    "greenhouse.io", "boards.greenhouse.io",
    "workable.com",
    "bamboohr.com",
    "applytojob.com", "jazzhr",
    "smartrecruiters.com",
    "breezy.hr",
    "rippling.com",
    "jobvite.com",
    "dover.com",
)


def _host_of(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return (urlparse(url or "").netloc or "").lower()
    except Exception:
        return ""


def _cookie_name_hits(driver) -> list[str]:
    """Selenium get_cookies() sees httpOnly cookies (the ones that matter:
    __cf_bm/_abck/datadome). Returns vendor cookie marker hits."""
    hits: list[str] = []
    try:
        cookies = driver.get_cookies() or []
    except Exception:
        cookies = []
    for ck in cookies:
        name = (ck.get("name") or "").lower()
        if not name:
            continue
        for m in _ANTIBOT_COOKIE_MARKERS:
            if name == m or name.startswith(m) or (
                    m.endswith("_") and name.startswith(m)):
                hits.append("cookie:" + m)
                break
    return hits


def detect_antibot(driver, url: str = "", log=None) -> bool | None:
    """Decide the external-apply input cascade for the CURRENT page.

    Returns:
      True  — anti-bot host → OS-level input FIRST (stealth real mouse/kbd)
      False — clean host    → CDP/JS input FIRST (fast, no focus risk)
      None  — unsure        → caller defaults to OS-level

    Evidence order (strongest first):
      1. strict_bot store — a prior CAPTCHA-after-action on this host.
      2. Known anti-bot ATS host hint (Workday/iCIMS/Taleo/…).
      3. Live vendor fingerprints NOW: httpOnly cookies (Selenium
         get_cookies), external+inline script markers, window globals,
         and active challenge/CAPTCHA DOM.
      4. Known-clean ATS host hint with NO live fingerprint → clean.
      5. No signal → unsure.
    Easy Apply never calls this (LinkedIn modal, logged-in, no bot wall).
    """
    def _say(msg):
        if log is not None:
            try:
                log(f"[antibot] {msg}")
            except Exception:
                pass
    try:
        cur = url or (driver.current_url or "")
    except Exception:
        cur = url or ""
    host = _host_of(cur)

    # 1. History: this host CAPTCHA'd us after an action before.
    try:
        if host and strict_bot.contains(host):
            _say(f"{host}: prior CAPTCHA-after-action in strict_bot store")
            return True
    except Exception:
        pass

    # 2. Known anti-bot ATS host.
    if host and any(h in host for h in _ANTIBOT_HOST_HINTS):
        _say(f"{host}: known anti-bot ATS host")
        return True

    # 3. Live vendor fingerprints right now.
    hits: list[str] = []
    hits += _cookie_name_hits(driver)
    if not hits:
        try:
            hits += [h for h in (driver.execute_script(
                _ANTIBOT_SCRIPTGLOBAL_PROBE,
                list(_ANTIBOT_SCRIPT_MARKERS),
                list(_ANTIBOT_JS_GLOBALS),
                list(_ANTIBOT_LOOSE_GLOBALS)) or [])
                if h != "__probe_error"]
        except Exception:
            pass
    if not hits:
        try:
            hits += list(driver.execute_script(_ANTIBOT_DOM_PROBE) or [])
        except Exception:
            pass
    if hits:
        _say(f"{host}: live vendor fingerprints {hits[:5]}")
        return True

    # 4. Known-clean ATS host with NO live fingerprint → use CDP.
    if host and any(h in host for h in _CLEAN_HOST_HINTS):
        _say(f"{host}: known-clean ATS host, no live fingerprints")
        return False

    # 5. Nothing either way.
    _say(f"{host}: no signal either way (unsure)")
    return None


# ---------------------------------------------------------------------------
# SOM gap detector — "field visible but not labeled"
# ---------------------------------------------------------------------------

_FIND_UNLABELED_REQUIRED_JS = r"""
// Returns required-looking, visible, currently-unfilled form fields the
// SOM scanner did NOT label this turn. `som_ids` is the set of
// data-som-id values present after the most recent annotation.
//
// We compare two things:
//   what SOM labeled  → the rect set with [data-som-id]
//   what looks fillable → labeled-required visible empty controls,
//                         including custom widgets (role-based, MUI/shadcn
//                         <div tabindex=0> Selects, date pickers, etc.)
// The DIFFERENCE is the gap.
var labeledIds = new Set(arguments[0] || []);

function isVisible(el){
    if (!el) return false;
    var s; try { s = getComputedStyle(el); } catch(e){ return false; }
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    if (parseFloat(s.opacity||'1') < 0.05) return false;
    var r = el.getBoundingClientRect();
    if (r.width < 6 || r.height < 6) return false;
    // Must overlap viewport (we want fields the user can see).
    var vw = innerWidth, vh = innerHeight;
    if (r.right < 0 || r.left > vw || r.bottom < 0 || r.top > vh) return false;
    return true;
}

function isEmpty(el){
    var tag = (el.tagName||'').toLowerCase();
    var ty  = (el.getAttribute('type')||'').toLowerCase();
    var role= (el.getAttribute('role')||'').toLowerCase();
    if (ty==='radio'||ty==='checkbox'||role==='radio'||role==='checkbox'){
        var nm = el.name||'';
        if (nm){
            try {
                var g = document.querySelectorAll('input[name="'+CSS.escape(nm)+'"]');
                for (var i=0;i<g.length;i++) if (g[i].checked) return false;
                return true;
            } catch(e){ return !el.checked; }
        }
        return !el.checked;
    }
    if (tag==='select'){
        var so = el.selectedOptions && el.selectedOptions[0];
        var t = so ? (so.text||'').trim().toLowerCase() : '';
        return !t || /^(select|please select|choose)/.test(t);
    }
    // Custom widget — check visible text against placeholder patterns.
    if (role==='combobox' || role==='listbox' || el.getAttribute('aria-haspopup')){
        var v = (el.getAttribute('aria-activedescendant')||'').trim();
        if (v) return false;
        var disp = (el.textContent||'').trim().toLowerCase();
        if (!disp) return true;
        if (/^(select|choose|pick|--|—|please)/.test(disp)) return true;
        if (/^(mm.dd|dd.mm)/.test(disp)) return true;
        return false;  // has text — looks filled
    }
    return !((el.value||'').trim());
}

function labelOf(el){
    if (el.labels && el.labels.length){
        try { return (el.labels[0].innerText||'').trim().slice(0,200); } catch(e){}
    }
    var al = el.getAttribute('aria-label');
    if (al) return al.trim().slice(0,200);
    var lby = el.getAttribute('aria-labelledby');
    if (lby){
        var parts = [];
        lby.split(/\s+/).forEach(function(id){
            var r = document.getElementById(id);
            if (r) parts.push((r.innerText||'').trim());
        });
        if (parts.length) return parts.join(' ').slice(0,200);
    }
    if (el.id){
        try {
            var lab = document.querySelector('label[for="'+CSS.escape(el.id)+'"]');
            if (lab) return (lab.innerText||'').trim().slice(0,200);
        } catch(e){}
    }
    var p = el.closest && el.closest('label');
    if (p){
        try {
            var clone = p.cloneNode(true);
            clone.querySelectorAll('input,textarea,select,button').forEach(function(e){e.remove();});
            return (clone.innerText||'').trim().slice(0,200);
        } catch(e){}
    }
    return (el.getAttribute('placeholder')||el.getAttribute('name')||el.getAttribute('data-testid')||'').slice(0,200);
}

function isRequired(el){
    if (el.required) return true;
    if (el.getAttribute('aria-required')==='true') return true;
    // Asterisk in the labeled-text chain
    var txt = '';
    if (el.labels){ for (var i=0;i<el.labels.length;i++) txt += ' ' + (el.labels[i].innerText||''); }
    txt += ' ' + (el.getAttribute('aria-label')||'');
    var lby = el.getAttribute('aria-labelledby');
    if (lby){
        lby.split(/\s+/).forEach(function(id){
            var r = document.getElementById(id);
            if (r) txt += ' ' + (r.innerText||'');
        });
    }
    if (/[\*★＊]/.test(txt)) return true;
    if (/\brequired\b/i.test(txt)) return true;
    // Container hints
    var cur = el.parentElement;
    for (var i=0;i<4 && cur;i++){
        var cls = (cur.className||'').toString().toLowerCase();
        if (/\brequired\b/.test(cls)) return true;
        cur = cur.parentElement;
    }
    return false;
}

// Broad selector covers standard + custom controls.
var SEL = 'input:not([type=hidden]):not([type=submit]):not([type=button]),'
        + 'textarea, select, '
        + '[role=combobox], [role=listbox], [role=textbox], '
        + '[role=radio], [role=checkbox],'
        + '[aria-haspopup="listbox"], [aria-haspopup="menu"], [aria-haspopup="dialog"],'
        + '[contenteditable=""], [contenteditable="true"]';

// User 2026-06-07: when arguments[1] === true we drop the `isRequired`
// filter and surface ALL visible empty inputs the SOM missed. Used on
// pages where SOM labeled ZERO form-kind controls (auth pages where the
// email input was filtered out at the kind step). Without this, the gap
// detector returns nothing on the page where it matters most.
var includeOptional = !!arguments[1];
var out = [];
var seen = new WeakSet();
document.querySelectorAll(SEL).forEach(function(el){
    if (seen.has(el)) return;
    seen.add(el);
    if (!isVisible(el)) return;
    if (!includeOptional && !isRequired(el)) return;
    if (!isEmpty(el)) return;
    var somId = el.getAttribute('data-som-id');
    if (somId && labeledIds.has(parseInt(somId,10))) return;  // already labeled
    var r = el.getBoundingClientRect();
    var _isReq = isRequired(el);
    out.push({
        required: _isReq,
        label: labelOf(el),
        tag: (el.tagName||'').toLowerCase(),
        role: el.getAttribute('role') || '',
        type: el.getAttribute('type') || '',
        x: Math.round(r.left), y: Math.round(r.top),
        w: Math.round(r.width), h: Math.round(r.height),
        y_abs: Math.round(r.top + window.scrollY),
        has_haspopup: !!el.getAttribute('aria-haspopup'),
        contenteditable: el.isContentEditable === true
    });
});
return out;
"""


def find_unlabeled_required(driver, som_map: dict | None,
                             *, include_optional: bool = False,
                             log=print) -> list[dict]:
    """Return visible+empty fields the SOM scanner did NOT label. By
    default only required fields are reported. Pass `include_optional=True`
    to also surface optional inputs — useful when SOM came back with ZERO
    form-kind controls and we want to know what's actually fillable on
    the page (auth pages where the email input falls through the kind
    filter were the original 2026-06-07 case).

    `som_map` is the {id: meta} dict the SOM scanner just produced. We
    pass its keys so the JS only flags genuine gaps.
    """
    try:
        ids = [int(k) for k in (som_map or {}).keys()]
    except Exception:
        ids = []
    try:
        gap = driver.execute_script(
            _FIND_UNLABELED_REQUIRED_JS, ids, bool(include_optional)) or []
    except Exception as exc:
        log(f"[gap] find_unlabeled_required raised: {exc}")
        return []
    return gap


# ---------------------------------------------------------------------------
# Pre-DONE / pre-submit completeness gate
# ---------------------------------------------------------------------------

_COMPLETENESS_JS = r"""
// Enumerate every empty-required field on the page (not viewport).
// Mirrors `_required_empty_count` but also returns labels so the caller
// can tell Gemini exactly which fields are still empty.
function labelOf(el){
    if (el.labels && el.labels.length){
        try { return (el.labels[0].innerText||'').trim().slice(0,200); } catch(e){}
    }
    var al = el.getAttribute('aria-label');
    if (al) return al.trim().slice(0,200);
    if (el.id){
        try {
            var lab = document.querySelector('label[for="'+CSS.escape(el.id)+'"]');
            if (lab) return (lab.innerText||'').trim().slice(0,200);
        } catch(e){}
    }
    var lby = el.getAttribute('aria-labelledby');
    if (lby){
        var p = [];
        lby.split(/\s+/).forEach(function(id){
            var r = document.getElementById(id);
            if (r) p.push((r.innerText||'').trim());
        });
        if (p.length) return p.join(' ').slice(0,200);
    }
    return (el.getAttribute('placeholder')||el.getAttribute('name')||'').slice(0,200);
}
function isReqByAsterisk(el){
    var txt = '';
    if (el.labels){ for (var i=0;i<el.labels.length;i++) txt += ' ' + (el.labels[i].innerText||''); }
    txt += ' ' + (el.getAttribute('aria-label')||'');
    if (/[\*★＊]/.test(txt)) return true;
    if (/\brequired\b/i.test(txt)) return true;
    var cur = el.parentElement;
    for (var i=0;i<4 && cur;i++){
        var cls = (cur.className||'').toString().toLowerCase();
        if (/\brequired\b/.test(cls)) return true;
        cur = cur.parentElement;
    }
    return false;
}
var out = [];
document.querySelectorAll(
    'input:not([type=hidden]):not([type=submit]):not([type=button]),'
    + 'textarea, select, [role=combobox], [role=listbox], [role=textbox]'
).forEach(function(el){
    var s; try { s = getComputedStyle(el); } catch(e){ return; }
    if (s.display==='none' || s.visibility==='hidden') return;
    if (el.disabled || el.readOnly) return;
    var r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return;
    var req = el.required || el.getAttribute('aria-required')==='true' || isReqByAsterisk(el);
    if (!req) return;
    var ty = (el.getAttribute('type')||'').toLowerCase();
    if (ty==='radio' || ty==='checkbox') return;  // group-level — handled separately
    var tag = (el.tagName||'').toLowerCase();
    var empty;
    if (tag === 'select'){
        var so = el.selectedOptions && el.selectedOptions[0];
        var t = so ? (so.text||'').trim().toLowerCase() : '';
        empty = !t || /^(select|please select|choose)/.test(t);
    } else {
        empty = !((el.value||'').trim());
    }
    if (!empty) return;
    out.push({label: labelOf(el) || '(unlabeled)',
              y_abs: Math.round(r.top + window.scrollY)});
});
// Required radio groups with nothing checked.
var groups = {};
document.querySelectorAll('input[type=radio][required], input[type=radio][aria-required="true"]').forEach(function(el){
    var n = el.name || '';
    if (!n) return;
    if (groups[n]) return;
    groups[n] = true;
    try {
        var g = document.querySelectorAll('input[name="'+CSS.escape(n)+'"]');
        var anyChecked = false;
        for (var i=0;i<g.length;i++) if (g[i].checked) { anyChecked = true; break; }
        if (!anyChecked){
            var r = el.getBoundingClientRect();
            out.push({label: labelOf(el) || n,
                      y_abs: Math.round(r.top + window.scrollY)});
        }
    } catch(e){}
});
return out;
"""


def check_completeness(driver, log=print) -> tuple[bool, list[dict]]:
    """Return (all_filled, list_of_empty_required_fields).
    Each entry: {"label": str, "y_abs": int}.
    """
    try:
        empties = driver.execute_script(_COMPLETENESS_JS) or []
    except Exception as exc:
        log(f"[completeness] gate raised: {exc}")
        return True, []  # don't block on errors
    return (len(empties) == 0), empties


# ---------------------------------------------------------------------------
# Submit-like CLICK detector
# ---------------------------------------------------------------------------

_SUBMIT_KEYWORDS = (
    "submit", "send application", "apply now", "apply",
    "send my application", "finish", "confirm and submit",
    "submit application", "review and submit",
)

# Words that LOOK like submit but are intermediate (allow without gating).
_NON_TERMINAL_KEYWORDS = (
    "next", "continue", "save and continue", "review", "save",
    "proceed", "step", "back",
)


def is_submit_like_click(meta: dict | None, value: str = "") -> bool:
    """True iff this CLICK action looks like a terminal Submit-the-application
    button (not Next / Continue / Save). The completeness gate runs on these.
    """
    label = ((meta or {}).get("label") or "").lower()
    val = (value or "").lower()
    text = (label + " " + val).strip()
    if not text:
        return False
    if any(k in text for k in _NON_TERMINAL_KEYWORDS):
        return False
    return any(k in text for k in _SUBMIT_KEYWORDS)


# ---------------------------------------------------------------------------
# CAPTCHA appearance detector (post-action)
# ---------------------------------------------------------------------------

_CAPTCHA_PRESENT_JS = r"""
// Lightweight presence check — returns true if a visible CAPTCHA widget
// is on the page right now. Mirrors `_detect_captcha` selectors so we
// don't double-count substring matches in body text.
function visible(el){
    if (!el) return false;
    var s; try { s = getComputedStyle(el); } catch(e){ return false; }
    if (s.display==='none' || s.visibility==='hidden') return false;
    if (parseFloat(s.opacity||'1') < 0.05) return false;
    var r = el.getBoundingClientRect();
    return r.width >= 20 && r.height >= 20;
}
var sels = [
    '.g-recaptcha', '.h-captcha', '.cf-turnstile', '#px-captcha',
    '[data-sitekey]',
    'div[id*="recaptcha"]', 'div[class*="recaptcha"]',
    'div[id*="hcaptcha"]',  'div[class*="hcaptcha"]',
    'div[id*="turnstile"]', 'div[class*="turnstile"]',
    'iframe[src*="recaptcha/api2"]',
    'iframe[src*="recaptcha/enterprise"]',
    'iframe[src*="hcaptcha.com"]',
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[title*="captcha" i]',
    'iframe[title*="hcaptcha" i]',
    'iframe[title*="recaptcha" i]'
];
for (var i=0;i<sels.length;i++){
    try {
        var ns = document.querySelectorAll(sels[i]);
        for (var j=0;j<ns.length;j++){
            if (visible(ns[j])) return true;
        }
    } catch(e){}
}
return false;
"""


def captcha_visible(driver) -> bool:
    try:
        return bool(driver.execute_script(_CAPTCHA_PRESENT_JS))
    except Exception:
        return False


@dataclass
class CaptchaSnapshot:
    """Captures CAPTCHA presence before an action so we can detect if the
    action triggered one. Use:
        snap = CaptchaSnapshot.take(driver)
        ... execute action ...
        if snap.appeared(driver):
            strict_bot.add(host_of(driver.current_url), reason=...)
    """
    was_present: bool

    @classmethod
    def take(cls, driver) -> "CaptchaSnapshot":
        return cls(was_present=captcha_visible(driver))

    def appeared(self, driver, settle_seconds: float = 1.5) -> bool:
        """Returns True iff CAPTCHA was NOT present before but IS now."""
        if self.was_present:
            return False  # already there — action didn't trigger it
        # Brief settle for the page to render the challenge.
        deadline = time.time() + settle_seconds
        while time.time() < deadline:
            if captcha_visible(driver):
                return True
            time.sleep(0.2)
        return False


# ---------------------------------------------------------------------------
# Stable field identity — survives scrolls, rerenders, DOM-id drift
# ---------------------------------------------------------------------------

def compute_stable_id(meta: dict | None, *, section: str = "") -> str:
    """Hash of (label, kind, section). Same field across turns = same id
    even when the DOM id / name / position changes."""
    if not meta:
        return ""
    label = (meta.get("label") or "").strip().lower()
    kind = (meta.get("kind") or "").strip().lower()
    label = re.sub(r"\s+", " ", label)[:120]
    section = (section or "").strip().lower()[:80]
    import hashlib
    h = hashlib.sha1(f"{label}|{kind}|{section}".encode("utf-8")).hexdigest()
    return h[:10]


# ---------------------------------------------------------------------------
# Per-field failure tracker
# ---------------------------------------------------------------------------

@dataclass
class FieldFailureTracker:
    """Per-stable_id failure counters across the apply. Caller calls
    `record(stable_id, stage, reason)` whenever a stage fails for a field
    and `should_escalate_input(stable_id)` to decide whether to skip the
    JS-eventing path and go straight to OS-level SendInput for that field.
    """
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    log: list[tuple[str, str, str, float]] = field(default_factory=list)

    def record(self, stable_id: str, stage: str, reason: str = "") -> None:
        if not stable_id:
            return
        bucket = self.counts.setdefault(stable_id, {})
        bucket[stage] = bucket.get(stage, 0) + 1
        self.log.append((stable_id, stage, reason, time.time()))

    def total(self, stable_id: str) -> int:
        return sum(self.counts.get(stable_id, {}).values())

    def stage_count(self, stable_id: str, stage: str) -> int:
        return self.counts.get(stable_id, {}).get(stage, 0)

    def should_escalate_input(self, stable_id: str, threshold: int = 2) -> bool:
        """True iff EXEC stage has failed >= threshold times for this field.
        Caller switches input method (OS-level SendInput instead of JS)."""
        return self.stage_count(stable_id, "EXEC") >= threshold

    def should_escalate_visual(self, stable_id: str, threshold: int = 3) -> bool:
        """True iff total failures for this field exceed threshold — last
        resort, hand the single field to a vision-based picker."""
        return self.total(stable_id) >= threshold


# ---------------------------------------------------------------------------
# Scroll budget — prevents double-scroll overshoot
# ---------------------------------------------------------------------------

class ScrollBudget:
    """One auto-scroll per turn, cancelled if Gemini emitted SCROLL the
    PRIOR turn (so the guard doesn't bounce against Gemini's intent).

    Turn-counter based so the caller never has to remember an explicit
    `end_turn`. Workflow per turn:

        budget.begin_turn()              # increments internal turn counter
        if budget.can_auto_scroll():
            ... run the no-miss guard ...
            if scrolled:
                budget.consume()
        ... parse Gemini actions ...
        if "SCROLL" in verbs:
            budget.mark_gemini_scroll()
    """

    def __init__(self):
        self._turn = 0
        self._gemini_scroll_turn = -2  # last turn Gemini issued SCROLL
        self._auto_scroll_turn = -2    # last turn the guard scrolled

    def begin_turn(self) -> None:
        self._turn += 1

    def mark_gemini_scroll(self) -> None:
        self._gemini_scroll_turn = self._turn

    def can_auto_scroll(self) -> bool:
        # Already used the auto-scroll for this turn.
        if self._auto_scroll_turn == self._turn:
            return False
        # Gemini scrolled in the immediately previous turn — give it room.
        if self._gemini_scroll_turn == self._turn - 1:
            return False
        return True

    def consume(self) -> None:
        self._auto_scroll_turn = self._turn


# ---------------------------------------------------------------------------
# OS-level click (for strict_bot hosts where JS click triggers CAPTCHA too)
# ---------------------------------------------------------------------------

def os_click_at(viewport_x: int, viewport_y: int, driver, log=print) -> bool:
    """Win32 SendInput mouse click at (viewport_x, viewport_y), where the
    coords are within the browser's CSS viewport. We add the browser window
    chrome offset to get screen coords, then send a real OS-level click.
    Trusted (isTrusted=true) — bypasses the dispatchEvent CAPTCHA trigger.

    Returns True iff the click was dispatched. Caller verifies the effect.
    """
    if sys.platform != "win32":
        log("[os-click] not on Windows; skipping")
        return False
    try:
        import ctypes
        from ctypes import wintypes
    except Exception as exc:
        log(f"[os-click] ctypes unavailable: {exc}")
        return False

    # Translate viewport coords → screen coords via the browser DPR / window.
    try:
        rect = driver.execute_script(
            "var r=document.documentElement.getBoundingClientRect();"
            "return {dpr: window.devicePixelRatio||1, "
            "        scx: window.screenX, scy: window.screenY, "
            "        innerW: window.innerWidth, innerH: window.innerHeight, "
            "        outerW: window.outerWidth, outerH: window.outerHeight};"
        ) or {}
        dpr = float(rect.get("dpr", 1.0))
        chrome_top = max(0, int(rect.get("outerH", 0)) - int(rect.get("innerH", 0)))
        chrome_left = max(0, (int(rect.get("outerW", 0)) - int(rect.get("innerW", 0))) // 2)
        screen_x = int(rect.get("scx", 0)) + chrome_left + int(viewport_x)
        screen_y = int(rect.get("scy", 0)) + chrome_top + int(viewport_y)
        # DPR scaling — physical pixels on high-DPI displays.
        screen_x = int(screen_x * dpr)
        screen_y = int(screen_y * dpr)
    except Exception as exc:
        log(f"[os-click] coord translate failed: {exc}")
        return False

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        # Make process per-monitor DPI aware so SetCursorPos uses real pixels.
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
        user32.SetCursorPos(int(screen_x), int(screen_y))
        time.sleep(0.06)
        # mouse_event: LEFTDOWN=0x0002, LEFTUP=0x0004
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.04 + (time.time() % 0.03))  # tiny jitter
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        return True
    except Exception as exc:
        log(f"[os-click] SendInput raised: {exc}")
        return False


def os_click_element(driver, el, log=print) -> bool:
    """OS-level click on a Selenium WebElement. Computes center, scrolls
    into view, then fires SendInput. For strict_bot hosts."""
    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({block:'center', inline:'center'});", el)
        time.sleep(0.18)
        r = driver.execute_script(
            "var r=arguments[0].getBoundingClientRect();"
            "return {x:r.left+r.width/2, y:r.top+r.height/2,"
            " inView: r.top>=0 && r.bottom<=window.innerHeight};", el) or {}
    except Exception as exc:
        log(f"[os-click] rect raised: {exc}")
        return False
    if not r:
        return False
    cx = int(r.get("x", 0))
    cy = int(r.get("y", 0))
    return os_click_at(cx, cy, driver, log=log)

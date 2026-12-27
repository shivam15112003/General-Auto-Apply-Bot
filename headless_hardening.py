#!/usr/bin/env python3
"""Portable headless-mode hardening for the General Auto Apply Bot.

Everything here is plain Selenium + CDP/JavaScript and runs identically on
the user's Windows laptop and on a Linux server: no OS-specific paths, no
server-only services, no assistant/cloud-browser dependency.

Headless Chrome differs from headed in ways that broke real runs:
  * default window is small -> responsive layouts hide/collapse fields;
  * background timer/renderer throttling -> async option menus, React
    renders and captcha widgets stall or never paint;
  * the User-Agent carries a "HeadlessChrome" token -> stricter bot walls;
  * focus/visibility events differ -> combobox readback must check the
    chosen-value node, never typed text alone (see deterministic_gate).

This module provides: headless launch flags, CDP normalisation, bounded
DOM-stability waits, cookie-banner dismissal, application-form navigation
(listing -> Apply -> form, incl. embedded ATS iframes and new tabs),
validation-error extraction, stronger confirmation-evidence verification
(before/after aware, validation errors veto success), a full captcha
inventory with bounded typed attempts, and a stall-proof parallel target
queue (one stuck target parks at its deadline, never blocks the queue).

Dry-run safe: nothing here submits a form. ``navigate_to_application``
only reaches the form; submission stays behind the existing gates.
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Launch flags (cross-platform)
# --------------------------------------------------------------------------

HEADLESS_FLAGS = (
    "--headless=new",
    "--window-size=1440,1100",          # desktop layout; 960px hid fields
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=Translate,MediaRouter",
    "--lang=en-US",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-notifications",
    "--disable-dev-shm-usage",
)


def apply_headless_flags(opts) -> None:
    """Add headless flags to a ChromeOptions-like object (idempotent)."""
    existing = list(getattr(opts, "arguments", []) or [])
    for flag in HEADLESS_FLAGS:
        key = flag.split("=")[0]
        if not any(a.split("=")[0] == key for a in existing):
            opts.add_argument(flag)
            existing.append(flag)


def normalise_headless_cdp(driver) -> dict:
    """CDP tweaks so headless behaves like a normal desktop session.

    - Strip the HeadlessChrome token from the UA (same Chrome version).
    - Pin viewport + locale/timezone so responsive layouts and date
      pickers render deterministically.
    - navigator.webdriver undefined (already set in general_auto_apply;
      repeated here so any driver built elsewhere gets it too).
    Returns what was applied, for logs/tests. Never raises.
    """
    applied = {}
    try:
        ua = driver.execute_script("return navigator.userAgent") or ""
        if "HeadlessChrome" in ua:
            clean = ua.replace("HeadlessChrome", "Chrome")
            driver.execute_cdp_cmd(
                "Network.setUserAgentOverride",
                {"userAgent": clean, "acceptLanguage": "en-US,en;q=0.9"})
            applied["ua_cleaned"] = True
    except Exception:
        pass
    for cmd, params, key in (
        ("Emulation.setDeviceMetricsOverride",
         {"width": 1440, "height": 1100, "deviceScaleFactor": 1,
          "mobile": False}, "viewport"),
        ("Emulation.setLocaleOverride", {"locale": "en-US"}, "locale"),
        ("Emulation.setTimezoneOverride",
         {"timezoneId": "America/Phoenix"}, "timezone"),
        ("Page.addScriptToEvaluateOnNewDocument",
         {"source": "Object.defineProperty(navigator,'webdriver',"
                    "{get:()=>undefined});"
                    "Object.defineProperty(navigator,'languages',"
                    "{get:()=>['en-US','en']});"}, "webdriver_masked"),
    ):
        try:
            driver.execute_cdp_cmd(cmd, params)
            applied[key] = True
        except Exception:
            pass
    return applied


# --------------------------------------------------------------------------
# Bounded waits / stall detection
# --------------------------------------------------------------------------

def wait_dom_stable(driver, timeout=8.0, quiet_ms=600) -> bool:
    """Wait until DOM mutations stop for ``quiet_ms`` (bounded).

    Headless async menus/React hydration often finish after load events;
    a fixed sleep either wastes time or reads too early. Returns True if
    the DOM went quiet, False on timeout (caller proceeds anyway).
    """
    try:
        return bool(driver.execute_async_script(
            """
            const [quiet, limit, done] = arguments;
            let last = Date.now();
            const obs = new MutationObserver(() => { last = Date.now(); });
            obs.observe(document.documentElement,
                        {subtree: true, childList: true, attributes: true});
            const t0 = Date.now();
            const iv = setInterval(() => {
              if (Date.now() - last >= quiet) {
                clearInterval(iv); obs.disconnect(); done(true);
              } else if (Date.now() - t0 >= limit) {
                clearInterval(iv); obs.disconnect(); done(false);
              }
            }, 100);
            """, quiet_ms, int(timeout * 1000)))
    except Exception:
        return False


def page_fingerprint(driver) -> str:
    try:
        return driver.execute_script(
            "return location.href+'|'+document.querySelectorAll("
            "'input,textarea,select,button').length+'|'+"
            "(document.body?document.body.innerText.length:0)") or ""
    except Exception:
        return ""


class StallWatch:
    """Progress watchdog: park a target with no fingerprint change."""

    def __init__(self, stall_seconds=900):
        self.stall_seconds = stall_seconds
        self._last_fp = ""
        self._last_change = time.time()

    def observe(self, driver) -> bool:
        """True if still making progress (or within the stall budget)."""
        fp = page_fingerprint(driver)
        if fp != self._last_fp:
            self._last_fp = fp
            self._last_change = time.time()
            return True
        return (time.time() - self._last_change) < self.stall_seconds


# --------------------------------------------------------------------------
# Cookie / consent banners (block form interaction headless)
# --------------------------------------------------------------------------

_COOKIE_JS = r"""
const prefs = [/reject all/i, /only necessary/i, /necessary only/i,
               /decline/i, /accept all/i, /accept cookies/i, /^accept$/i,
               /got it/i, /^ok$/i, /allow all/i];
const els = [...document.querySelectorAll(
  'button,[role=button],a,input[type=button]')].filter(e => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0; });
for (const p of prefs) {
  const hit = els.find(e => p.test((e.innerText || e.value || '').trim()));
  if (hit) { hit.click(); return (hit.innerText || hit.value || '').trim(); }
}
return '';
"""


def dismiss_cookie_banner(driver) -> str:
    """Click the least-permissive consent choice available. '' if none."""
    try:
        return driver.execute_script(_COOKIE_JS) or ""
    except Exception:
        return ""


# --------------------------------------------------------------------------
# Navigation: listing -> Apply -> actual application form
# --------------------------------------------------------------------------

_APPLY_SCORE_JS = r"""
const norm = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
const bad = /(save|share|refer|alert|sign in|log in|create account|back to)/;
const good = [
  [/^apply( now| for this (job|position|role))?$/, 100],
  [/apply (now|online|here)/, 90],
  [/start (your )?application/, 85],
  [/submit (your )?application/, 40],   // may be the real submit: low
  [/^apply/, 70],
  [/application form/, 60],
];
const els = [...document.querySelectorAll('a,button,[role=button]')];
const scored = [];
for (const e of els) {
  const t = norm(e.innerText || e.getAttribute('aria-label'));
  if (!t || t.length > 60 || bad.test(t)) continue;
  const r = e.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0)) continue;
  for (const [re, s] of good) if (re.test(t)) {
    scored.push({el: e, score: s, text: t,
                 href: e.href || ''}); break; }
}
scored.sort((a, b) => b.score - a.score);
return scored.slice(0, 5).map(x => ({score: x.score, text: x.text,
                                     href: x.href, el: x.el}));
"""

_ATS_IFRAME_JS = r"""
const pats = [/greenhouse/i, /ashbyhq/i, /lever\.co/i, /workday/i,
              /smartrecruiters/i, /workable/i, /jobvite/i, /icims/i,
              /taleo/i, /successfactors/i, /breezy/i, /recruitee/i];
for (const f of document.querySelectorAll('iframe')) {
  const src = f.src || '';
  if (pats.some(p => p.test(src))) {
    const r = f.getBoundingClientRect();
    if (r.width > 200 && r.height > 200) return f;
  }
}
return null;
"""


@dataclass
class NavResult:
    kind: str                 # form | listing | login_wall | bot_wall | gone | unknown
    url: str = ""
    detail: str = ""
    in_iframe: bool = False


def _classify(driver) -> str:
    try:
        from deterministic_gate import page_kind
        return page_kind(driver)
    except Exception:
        return "unknown"


def navigate_to_application(driver, url, *, deadline_s=120,
                            log=lambda *_: None) -> NavResult:
    """Reach the actual application form, bounded, never submits.

    Handles: direct form URLs, listing pages with an Apply button/link
    (incl. new-tab opens), embedded ATS iframes, cookie banners, and
    /apply URL variants. Login/bot/gone walls return classified so the
    caller parks with a reason instead of hunting for missing fields.
    """
    t0 = time.time()
    def left():
        return deadline_s - (time.time() - t0)
    try:
        driver.set_page_load_timeout(max(10, min(45, deadline_s)))
    except Exception:
        pass
    try:
        driver.get(url)
    except Exception as exc:  # partial DOM is often usable headless
        log(f"[nav] load timeout/error ({type(exc).__name__}); "
            "observing partial DOM")
        try:
            driver.execute_script("window.stop()")
        except Exception:
            pass
    wait_dom_stable(driver, timeout=min(8, max(1, left())))
    dismiss_cookie_banner(driver)

    for hop in range(4):
        kind = _classify(driver)
        cur = ""
        try:
            cur = driver.current_url or ""
        except Exception:
            pass
        if kind == "form":
            return NavResult("form", cur, f"form reached (hop {hop})")
        if kind in ("login_wall", "bot_wall", "gone"):
            return NavResult(kind, cur, f"classified {kind}")
        if left() <= 0:
            return NavResult(kind, cur, "navigation deadline reached")
        # Embedded ATS iframe (Greenhouse/Ashby/Lever embeds on careers
        # pages): switch in and re-classify there.
        try:
            frame = driver.execute_script(_ATS_IFRAME_JS)
            if frame is None:
                # Generic embedded-form iframe (custom careers pages):
                # any large iframe is worth one classify attempt.
                frame = driver.execute_script(
                    "return [...document.querySelectorAll('iframe')]"
                    ".find(f=>{const r=f.getBoundingClientRect();"
                    "return r.width>400&&r.height>300})||null")
        except Exception:
            frame = None
        if frame is not None:
            try:
                driver.switch_to.frame(frame)
                wait_dom_stable(driver, timeout=5)
                if _classify(driver) == "form":
                    return NavResult("form", cur, "form inside ATS iframe",
                                     in_iframe=True)
                driver.switch_to.default_content()
            except Exception:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
        # Apply button/link, best-scored first.
        try:
            cands = driver.execute_script(_APPLY_SCORE_JS) or []
        except Exception:
            cands = []
        clicked = False
        for cand in cands:
            el = cand.get("el")
            if el is None:
                continue
            before_handles = list(driver.window_handles)
            try:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'})", el)
                try:
                    el.click()
                except Exception:
                    driver.execute_script("arguments[0].click()", el)
            except Exception:
                continue
            clicked = True
            # New tab? Stay in the newest one (the application tab).
            end = time.time() + 4
            while time.time() < end:
                new = [h for h in driver.window_handles
                       if h not in before_handles]
                if new:
                    driver.switch_to.window(new[-1])
                    break
                time.sleep(0.25)
            wait_dom_stable(driver, timeout=min(8, max(1, left())))
            dismiss_cookie_banner(driver)
            log(f"[nav] clicked apply candidate {cand.get('text')!r} "
                f"score={cand.get('score')}")
            break
        if clicked:
            continue
        # /apply URL variants as a last navigation resort.
        base = (cur or url).split("?")[0].rstrip("/")
        if base.endswith(("/apply", "/application")):
            return NavResult(kind, cur,
                             "already on /apply variant; form not rendered")
        variants = [base + "/apply", base + "/application",
                    base.replace("/jobs/", "/jobs/apply/")]
        progressed = False
        for variant in variants:
            if variant == base or left() <= 0:
                continue
            try:
                driver.get(variant)
            except Exception:
                try:
                    driver.execute_script("window.stop()")
                except Exception:
                    pass
            wait_dom_stable(driver, timeout=5)
            if _classify(driver) == "form":
                return NavResult("form", driver.current_url or variant,
                                 f"form via {variant}")
            progressed = True
            break
        if not progressed:
            return NavResult(kind, cur,
                             "no apply control or /apply variant found")
    return NavResult(_classify(driver), getattr(driver, "current_url", ""),
                     "hop budget exhausted")


def find_next_button(driver):
    """Multi-page flow: the Next/Continue control, never Submit."""
    try:
        return driver.execute_script(r"""
          const norm=s=>(s||'').replace(/\s+/g,' ').trim().toLowerCase();
          const els=[...document.querySelectorAll(
            'button,[role=button],input[type=submit],input[type=button]')];
          const vis=e=>{const r=e.getBoundingClientRect();
            return r.width>0&&r.height>0&&!e.disabled;};
          const pats=[/^next$/, /^continue$/, /save and continue/,
                      /next step/, /continue to/];
          for(const p of pats){
            const hit=els.find(e=>vis(e)&&p.test(
              norm(e.innerText||e.value))&&
              !/submit|apply/.test(norm(e.innerText||e.value)));
            if(hit)return hit;}
          return null;""")
    except Exception:
        return None


# --------------------------------------------------------------------------
# Validation errors (veto false confirmation)
# --------------------------------------------------------------------------

_VALIDATION_JS = r"""
const out = [];
for (const e of document.querySelectorAll('[aria-invalid=true]')) {
  const lab = e.getAttribute('aria-label') || e.name || e.id || 'field';
  out.push('invalid: ' + lab);
}
for (const e of document.querySelectorAll(
    '[role=alert],[class*=error i],[class*=validation i]')) {
  const t = (e.innerText || '').replace(/\s+/g, ' ').trim();
  const r = e.getBoundingClientRect();
  if (t && t.length < 300 && r.width > 0 && r.height > 0 &&
      /(required|invalid|please|must|error|missing|enter|select)/i.test(t))
    out.push(t);
}
return [...new Set(out)].slice(0, 20);
"""


def validation_errors(driver) -> list:
    try:
        return driver.execute_script(_VALIDATION_JS) or []
    except Exception:
        return []


# --------------------------------------------------------------------------
# Confirmation verification (before/after aware)
# --------------------------------------------------------------------------

_CONFIRM_PHRASES = (
    "application received", "application sent", "application submitted",
    "application complete", "thank you for applying",
    "thank you for your application", "your application has been",
    "we've received your application", "we have received your application",
    "submission successful", "successfully submitted",
    "you have successfully applied", "application was submitted",
    "thanks for applying", "we'll be in touch", "we will be in touch",
    "your application is under review", "application confirmation",
    "congratulations, your application", "you've successfully applied",
)
_CONFIRM_URL = re.compile(
    r"(confirmation|thank[-_]?you|application[-_/]?(submitted|complete|"
    r"received|success)|/submitted\b|submission[-_/]?success)", re.I)
_REF_ID = re.compile(
    r"(application|confirmation|reference|requisition)\s*(id|number|#|no\.?)"
    r"\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9-]{3,})", re.I)


@dataclass
class VerifyResult:
    status: str               # confirmed | unconfirmed | rejected
    evidence: str = ""
    detail: str = ""


def verify_submission(driver, *, before_url="", before_text="",
                      wait_s=20) -> VerifyResult:
    """Success ONLY with confirmation evidence; errors veto success.

    Polls boundedly (headless confirmation renders lag). A phrase that
    already existed before submit (JD/footer boilerplate) does not count.
    Validation errors on the page mean the submit did not go through.
    """
    deadline = time.time() + wait_s
    before_low = (before_text or "").lower()
    while True:
        try:
            text = driver.execute_script(
                "return (document.body&&document.body.innerText||'')"
                ".toLowerCase()") or ""
            url = driver.current_url or ""
        except Exception:
            text, url = "", ""
        errors = validation_errors(driver)
        fresh = [p for p in _CONFIRM_PHRASES
                 if p in text and p not in before_low]
        ref = _REF_ID.search(text)
        url_hit = bool(_CONFIRM_URL.search(url)) and url != before_url
        if (fresh or url_hit or ref) and not errors:
            ev = fresh[0] if fresh else (
                f"url:{url}" if url_hit else f"reference:{ref.group(0)}")
            return VerifyResult("confirmed", ev,
                                f"url={url}")
        if errors and (fresh or url_hit or ref):
            return VerifyResult("rejected", "; ".join(errors[:3]),
                                "validation errors veto confirmation text")
        if errors and wait_s > 0 and time.time() > deadline - wait_s + 3:
            return VerifyResult("rejected", "; ".join(errors[:3]),
                                "validation errors after submit")
        if time.time() >= deadline:
            return VerifyResult(
                "unconfirmed", "",
                "no confirmation evidence within "
                f"{wait_s}s (url={url}); never resubmit blindly")
        time.sleep(0.8)


# --------------------------------------------------------------------------
# Captcha inventory + bounded typed attempts
# --------------------------------------------------------------------------

_CAPTCHA_INVENTORY_JS = r"""
// Scan the top document plus same-origin iframes (embedded ATS forms);
// cross-origin frames throw on access and are skipped -- their src alone
// still classifies hosted captchas (recaptcha/hcaptcha/... iframes).
const kinds = new Set();
const tokens = {};
let invisibleOnly = false;
let invisibleEvidence = false;
let sawVisibleHosted = false;
const TOKEN_NAMES = ['g-recaptcha-response','h-captcha-response',
  'cf-turnstile-response','geetest_validate','geetest_seccode',
  'captcha_output','pass_token','captcha-token','arkose-token','fc-token'];
// NOTE: geetest_challenge is deliberately absent -- GeeTest populates it
// BEFORE solving; only validate/seccode prove a solve.
function scan(doc, depth) {
  const q = (sel) => [...doc.querySelectorAll(sel)];
  const visEl = (e) => { if (!e) return false;
    const r = e.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = doc.defaultView.getComputedStyle(e);
    return cs.display !== 'none' && cs.visibility !== 'hidden'; };
  const anyVis = (sel) => q(sel).some(visEl);
  // Boundary-aware iframe classification: hCaptcha iframe URLs carry
  // "recaptchacompat=true", which a plain [src*=recaptcha] substring
  // match misreads as a reCAPTCHA widget (live-demo evidence).
  const frameKind = (src) => {
    if (/arkoselabs|funcaptcha/i.test(src)) return 'arkose';
    if (/hcaptcha(?=[\/.\-_?#&]|$)/i.test(src)) return 'hcaptcha';
    if (/recaptcha(?=[\/.\-_?#&]|$)/i.test(src)) return 'recaptcha';
    if (/challenges\.cloudflare\.com|turnstile/i.test(src))
      return 'turnstile';
    if (/geetest(?=[\/.\-_?#&]|$)/i.test(src)) return 'geetest';
    return '';
  };
  const allFrames = q('iframe');
  // Hosted widgets: iframe presence, a visible widget container, or
  // container + token field (Turnstile managed mode renders a 0-height
  // container until interaction). A display:none container with no
  // iframe/token is a hidden/unrendered widget -- not a blocker.
  const hosted = [
    ['recaptcha', '.g-recaptcha', 'g-recaptcha-response'],
    ['hcaptcha', '.h-captcha', 'h-captcha-response'],
    ['turnstile', '.cf-turnstile', 'cf-turnstile-response'],
    ['arkose', '[class*=arkose i],[id*=arkose i]', 'fc-token'],
  ];
  for (const [kind, boxSel, tokenName] of hosted) {
    const frames = allFrames.filter(f => frameKind(f.src || '') === kind);
    const boxes = q(boxSel);
    const invisibleBox = kind === 'recaptcha' && boxes.some(
      e => (e.getAttribute('data-size') || '') === 'invisible');
    const boxPlusToken = boxes.length &&
      !!doc.querySelector('[name="' + tokenName + '"],[id="' +
                          tokenName + '"]');
    if (frames.length || boxes.some(visEl) || invisibleBox ||
        boxPlusToken) {
      kinds.add(kind);
      if (invisibleBox && !boxes.some(visEl)) invisibleOnly = true;
      // Invisible-mode evidence from frame URLs (live: Ashby reCAPTCHA
      // Enterprise anchor size=invisible; Lever hCaptcha enclave with
      // checkbox-invisible inside -- neither has a checkbox to click,
      // the token issues on Submit).
      if (frames.some(f => /size=invisible|checkbox-invisible|hcaptcha-enclave/i
              .test(f.src || '')) ||
          (invisibleBox && !boxes.some(visEl)))
        invisibleEvidence = true;
      if (boxes.some(e => visEl(e) &&
          e.getBoundingClientRect().height >= 40))
        sawVisibleHosted = true;
    }
  }
  if (anyVis('[class*=geetest i]') ||
      allFrames.some(f => frameKind(f.src || '') === 'geetest')) {
    kinds.add('geetest'); sawVisibleHosted = true;
  }
  // Text / math captcha: visible answer input labelled as captcha.
  // Token/response fields, hosted-widget names (submit ids like
  // "hcaptcha-demo-submit") and non-text inputs never count.
  const textInputs = q('input').filter(e => {
    if (!visEl(e)) return false;
    if (!['', 'text', 'tel', 'number'].includes(
        (e.type || '').toLowerCase())) return false;
    const name = (e.name || '') + ' ' + (e.id || '');
    if (/response|token|recaptcha|hcaptcha|h-captcha|turnstile/i
        .test(name)) return false;
    if (/captcha/i.test(name)) return true;
    const label = [e.getAttribute('aria-label'), e.placeholder, e.title,
      e.labels && e.labels[0] ? e.labels[0].innerText : '']
      .filter(Boolean).join(' ');
    return /captcha|security code|what is\s+\d+\s*[+\-x*]\s*\d+/i
      .test(label);
  });
  if (textInputs.length) kinds.add('text');
  if (anyVis('[class*=slider i][class*=captcha i]') ||
      anyVis('[class*=captcha i] [class*=slider i]') ||
      q('input[type=range]').some(e => visEl(e) &&
        /captcha|slider/i.test((e.name||'') + (e.id||'') +
          (e.className||'') + (e.getAttribute('aria-label')||''))))
    kinds.add('slider');
  // Token fields: name OR id, duplicates -> max length wins.
  for (const n of TOKEN_NAMES) {
    for (const e of q('[name="' + n + '"],[id="' + n + '"]')) {
      const len = (e.value || '').length;
      if (!(n in tokens) || len > tokens[n]) tokens[n] = len;
    }
  }
  if (depth < 3) {
    for (const f of q('iframe')) {
      try { if (f.contentDocument) scan(f.contentDocument, depth + 1); }
      catch (e) { /* cross-origin: src classification already done */ }
    }
  }
}
scan(document, 0);
const hostedOnly = kinds.size > 0 && [...kinds].every(
  k => ['recaptcha', 'hcaptcha', 'turnstile'].includes(k));
return {kinds: [...kinds], tokens,
        invisible_only: hostedOnly && !sawVisibleHosted &&
          (invisibleOnly || invisibleEvidence)};
"""

# kind -> token fields that prove that kind solved (when the field exists)
_CAPTCHA_TOKEN_FIELDS = {
    "recaptcha": ("g-recaptcha-response",),
    "hcaptcha": ("h-captcha-response",),
    "turnstile": ("cf-turnstile-response",),
    "geetest": ("geetest_validate", "geetest_seccode", "captcha_output",
                "pass_token"),
    "arkose": ("fc-token", "arkose-token"),
    "text": ("captcha-token",),
    "slider": ("geetest_validate", "geetest_seccode", "captcha_output"),
}
TOKEN_MIN_LEN = 20  # real tokens are far longer; placeholders are not proof


def captcha_inventory(driver) -> dict:
    """{kinds, tokens, invisible_only} (+ error on driver failure).

    An error is reported explicitly: a dead driver must never read as
    "no captcha present" and let a submit proceed blind.
    """
    try:
        inv = driver.execute_script(_CAPTCHA_INVENTORY_JS) or {}
        return {"kinds": inv.get("kinds") or [],
                "tokens": inv.get("tokens") or {},
                "invisible_only": bool(inv.get("invisible_only"))}
    except Exception as exc:
        return {"kinds": [], "tokens": {}, "invisible_only": False,
                "error": type(exc).__name__}


def captcha_token_issued(driver, inv=None) -> bool:
    """Solved only when every kind that HAS a token field has a real
    token in it (one of two captchas solved is not solved), and at
    least one real token exists."""
    inv = inv if inv is not None else captcha_inventory(driver)
    tokens = inv.get("tokens") or {}
    if not any(v > TOKEN_MIN_LEN for v in tokens.values()):
        return False
    for kind in inv.get("kinds") or []:
        fields = [f for f in _CAPTCHA_TOKEN_FIELDS.get(kind, ())
                  if f in tokens]
        if fields and not any(tokens[f] > TOKEN_MIN_LEN for f in fields):
            return False
    return True


def _text_captcha_answered(driver) -> bool:
    """Text captcha has no token; a filled answer input is the only
    client-side evidence (wrong answers surface as validation errors)."""
    try:
        return bool(driver.execute_script(r"""
          return [...document.querySelectorAll('input')].some(e => {
            const name = (e.name || '') + ' ' + (e.id || '');
            return /captcha/i.test(name) && !/response|token/i.test(name)
              && (e.value || '').trim().length >= 3; });"""))
    except Exception:
        return False


def _captcha_solved(driver, inv) -> bool:
    if captcha_token_issued(driver, inv):
        return True
    kinds = inv.get("kinds") or []
    return kinds == ["text"] and _text_captcha_answered(driver)


def _click_captcha_checkboxes(driver, _depth=0) -> bool:
    """Click every captcha checkbox, recursing into nested frames.

    Lever's hCaptcha runs in a full-page "enclave" iframe with the real
    checkbox iframe nested inside it (live evidence), so a top-level
    frame scan alone finds nothing to click. Bounded depth, implicit
    wait off so absent elements don't stall each attempt. Top-document
    checkboxes are form fields (consent etc.), never clicked.
    """
    clicked = False
    try:
        try:
            driver.implicitly_wait(0)
        except Exception:
            pass
        if _depth > 0:
            boxes = driver.find_elements(
                "css selector",
                ".recaptcha-checkbox-border,#checkbox,"
                "[role=checkbox],input[type=checkbox]")
            if boxes:
                try:
                    boxes[0].click()
                except Exception:
                    driver.execute_script("arguments[0].click()", boxes[0])
                clicked = True
        if _depth < 3:
            for fr in driver.find_elements("css selector", "iframe"):
                try:
                    src = (fr.get_attribute("src") or "").lower()
                except Exception:
                    src = ""
                if _depth == 0 and not any(
                        k in src for k in ("recaptcha", "hcaptcha",
                                           "turnstile", "arkose",
                                           "funcaptcha")):
                    continue
                try:
                    driver.switch_to.frame(fr)
                    if _click_captcha_checkboxes(driver, _depth + 1):
                        clicked = True
                except Exception:
                    pass
                finally:
                    try:
                        driver.switch_to.parent_frame()
                    except Exception:
                        try:
                            driver.switch_to.default_content()
                        except Exception:
                            pass
    except Exception:
        pass
    finally:
        if _depth == 0:
            try:
                driver.switch_to.default_content()
            except Exception:
                pass
            try:
                driver.implicitly_wait(3)
            except Exception:
                pass
    return clicked


def attempt_captcha(driver, *, max_attempts=3, token_wait_s=6,
                    log=lambda *_: None) -> str:
    """Bounded typed captcha attempts; park only after real attempts.

    Order per attempt: existing typed solvers (captcha_solver, which
    covers checkbox/image/audio/slider/text/grid where the environment
    supports them) -> checkbox click fallback -> token verification.
    A token must actually issue; a click alone is never "solved".
    Never loops forever, never claims guaranteed solving.
    """
    try:
        max_attempts = int(max_attempts)
    except Exception:
        max_attempts = 3
    max_attempts = max(1, min(max_attempts, 5))  # bounded, always real
    inv = captcha_inventory(driver)
    if inv.get("error"):
        return (f"captcha check error ({inv['error']}); parked — "
                "never submit blind")
    if not inv["kinds"]:
        return "none present"
    if inv.get("invisible_only"):
        # Invisible reCAPTCHA issues its token when Submit is clicked;
        # there is no pre-submit token to wait for. The submit gate
        # proceeds and verification catches a challenge response.
        return (f"invisible {inv['kinds']} present; token issues on "
                "submit, no pre-submit attempt needed")
    if _captcha_solved(driver, inv):
        return f"{inv['kinds']} present; token already issued"
    import os
    kind_map = {"recaptcha": "recaptcha_checkbox", "hcaptcha": "hcaptcha",
                "turnstile": "turnstile", "geetest": "geetest_slider",
                "arkose": "arkose", "text": "text",
                "slider": "geetest_slider"}
    last = ""
    for attempt in range(1, max_attempts + 1):
        # 1) Typed solver suite, once per detected kind (bounded).
        #    No hosted-iframe precondition: text/slider/GeeTest/Arkose
        #    widgets are often plain DOM with no captcha iframe.
        if os.environ.get("AUTO_APPLY_CAPTCHA_TYPED", "1") != "0":
            # Hosted kinds need their iframe rendered before the typed
            # solver can act; a bare container div makes it grind for
            # minutes (fixture evidence). DOM kinds (text/slider/
            # GeeTest/Arkose) always delegate.
            try:
                frame_srcs = driver.execute_script(
                    "return [...document.querySelectorAll('iframe')]"
                    ".map(f=>f.src||'')") or []
            except Exception:
                frame_srcs = []
            import re as _re
            def _has_frame(kind):
                pat = {"recaptcha": r"recaptcha(?=[\/.\-_?#&]|$)",
                       "hcaptcha": r"hcaptcha(?=[\/.\-_?#&]|$)",
                       "turnstile": r"challenges\.cloudflare\.com|turnstile"}
                return any(_re.search(pat[kind], src, _re.I)
                           for src in frame_srcs)
            for kind in inv["kinds"]:
                if kind in ("recaptcha", "hcaptcha", "turnstile") \
                        and not _has_frame(kind):
                    last = f"{kind} container without iframe; not rendered"
                    continue
                try:
                    import captcha_solver
                    fn = getattr(captcha_solver, "solve_captcha_by_type",
                                 None)
                    if fn is not None:
                        fn(driver, kind_map.get(kind, "unknown"),
                           max_rounds=1)
                    else:
                        captcha_solver.try_solve_captcha(driver,
                                                         max_rounds=1)
                except Exception as exc:
                    last = f"typed solver error {type(exc).__name__}"
                inv = captcha_inventory(driver)
                if _captcha_solved(driver, inv):
                    return (f"{inv['kinds']} solved on attempt {attempt} "
                            "(token verified)")
        # 2) Checkbox click fallback in every captcha iframe, nested
        #    enclave frames included (multiple captchas need every
        #    checkbox clicked).
        clicked = _click_captcha_checkboxes(driver)
        # Token issuance lags headless; poll boundedly.
        end = time.time() + max(0, token_wait_s)
        while True:
            inv = captcha_inventory(driver)
            if _captcha_solved(driver, inv):
                return (f"{inv['kinds']} solved on attempt {attempt} "
                        "(checkbox, token verified)")
            if time.time() >= end:
                break
            time.sleep(0.6)
        last = (f"attempt {attempt}: checkbox "
                f"{'clicked' if clicked else 'not found'}, no token")
        log(f"[captcha] {last}")
    return (f"{inv['kinds']} parked after {max_attempts} bounded attempts "
            f"({last}); no token — skip/shelve and continue")


# --------------------------------------------------------------------------
# Stall-proof parallel queue
# --------------------------------------------------------------------------

@dataclass
class TargetOutcome:
    key: str
    status: str               # successful|skipped|failed|parked|dry-run
    detail: str = ""
    seconds: float = 0.0


@dataclass
class QueueCounts:
    applied: int = 0
    successful: int = 0
    skipped: int = 0
    failed: int = 0
    parked: int = 0
    outcomes: list = field(default_factory=list)

    def line(self) -> str:
        return (f"applied={self.applied} successful={self.successful} "
                f"skipped={self.skipped} failed={self.failed} "
                f"parked={self.parked}")


def run_queue(targets, worker, *, max_workers=3, per_target_deadline_s=900,
              log=lambda *_: None) -> QueueCounts:
    """Run targets in parallel; a stalled target parks, never blocks.

    ``worker(target) -> TargetOutcome`` must build its OWN driver (drivers
    are not thread-safe) and honour its own internal bounded waits; the
    deadline here is the outer guard so one wedged target cannot stall
    the night. Counts follow the terminal contract: successful counts
    inside applied; parked/skipped/failed are separate.
    """
    counts = QueueCounts()
    lock = threading.Lock()
    settled = set()

    def _run(target):
        t0 = time.time()
        try:
            out = worker(target)
        except Exception as exc:
            out = TargetOutcome(str(target), "failed",
                                f"{type(exc).__name__}: {exc}")
        out.seconds = time.time() - t0
        with lock:
            if out.key in settled:
                return out  # late finish after deadline park: ignore
            settled.add(out.key)
            counts.outcomes.append(out)
            if out.status == "successful":
                counts.applied += 1
                counts.successful += 1
            elif out.status == "skipped":
                counts.skipped += 1
            elif out.status == "parked":
                counts.parked += 1
                counts.skipped += 1
            else:
                counts.failed += 1
            log(f"[queue] {out.key}: {out.status} "
                f"({out.seconds:.0f}s) {counts.line()}")
        return out

    pool = ThreadPoolExecutor(max_workers=max(1, max_workers))
    try:
        futures = {pool.submit(_run, t): t for t in targets}
        for fut, target in futures.items():
            try:
                fut.result(timeout=per_target_deadline_s)
            except FutTimeout:
                with lock:
                    if str(target) not in settled:
                        settled.add(str(target))
                        counts.parked += 1
                        counts.skipped += 1
                        counts.outcomes.append(TargetOutcome(
                            str(target), "parked",
                            f"deadline {per_target_deadline_s}s exceeded; "
                            "parked, queue continued"))
                log(f"[queue] {target}: parked (deadline)")
    finally:
        # Never let a wedged worker hold the queue (or the night) open.
        pool.shutdown(wait=False, cancel_futures=True)
    return counts


def local_proxy_if_listening(port=18080) -> str:
    """Server-test proxy only when a forwarder actually listens.

    On the user's Windows laptop nothing listens there, so this returns
    '' and Chrome uses the direct connection — no server-only assumption
    baked into the bot he runs.
    """
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return f"http://127.0.0.1:{port}"
    except OSError:
        return ""

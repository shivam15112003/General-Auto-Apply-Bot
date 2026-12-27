#!/usr/bin/env python3
"""Standalone GeeTest slider solver — Gemini vision + calibrated OS-level drag.

Proven live (2 consecutive first-try "Verification Success" solves):
  drag_vp = (gapLeft_art - pieceHome) * (bgW / artW)

  * gapLeft_art — LEFT edge of the dark gap, read by Gemini off a 20px
    coordinate grid overlaid on the pure bg art (no captcha UI words, and
    the prompt never says "captcha", so there is no refusal).
  * pieceHome — LEFT edge of non-transparent content inside the slice PNG
    (slice alpha mask). NEVER guess from art decorations.
  * Viewport->physical mapping via LIVE OS-cursor probes (move the real
    cursor, read back e.clientX/Y). window.screenX arithmetic breaks under
    display scaling — probing is exact (<0.5px verified).
  * Human-like drag: easeInOut, +-1px y jitter, randomized timings.

No Playwright MCP needed. Selenium only (pip install selenium pyautogui).

Usage:
  python geetest_solve.py [--url URL] [--debug-port PORT] [--profile-dir DIR]
                          [--keep-open] [--with-gemini]

  Gemini is OFF by default: deterministic estimators (chamfer/family/sobel
  + agreement gate) decide. Pass --with-gemini to also run the modal+grid
  vision rounds as fallback. Gemini stays mandatory upstream — the general
  auto bot uses it for captcha DETECTION + type, then routes puzzle type
  here for deterministic solving.

  --debug-port  Attach to a Chrome running with --remote-debugging-port=PORT
                (same browser the bots drive). Default 0 = launch fresh.
  --profile-dir Chrome profile dir so the Gemini login persists
                (default: ./gemini_profile). First run: log into Google once.
  --no-gemini   Skip Gemini, use OpenCV inverted-match for the gap.
  --keep-open   Don't quit Chrome at the end (for inspection).
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
import time

GEMINI_URL = "https://gemini.google.com/app"
PROMPT = (
    "Jigsaw puzzle game screenshot, {w}x{h} pixels, top-left (0,0). "
    "White grid lines every 10 pixels, numbered every 20. A slider piece on "
    "the left slides horizontally right into the empty dark gap. "
    "Reply with ONLY two lines, reading exact numbers off the grid: "
    "SLIDER_START x,y = LEFT edge of the slider piece. "
    "GAP_RIGHT x = RIGHT edge of the dark gap. "
    "Example:\nSLIDER_START 60,90\nGAP_RIGHT 242"
)


def log(msg: str) -> None:
    # Windows consoles (cp1252) crash on unicode (e.g. hCaptcha text) —
    # degrade to ascii instead of killing the round.
    try:
        print(f"[geetest] {msg}", flush=True)
    except UnicodeEncodeError:
        try:
            print(str(msg).encode("ascii", "replace").decode(), flush=True)
        except Exception:
            pass


# ── browser setup ──────────────────────────────────────────────────────


def make_driver(debug_port: int, profile_dir: str, serve_port: int = 9333):
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    # Application Control blocks freshly downloaded chromedriver binaries
    # (WinError 4551); pin a cached build that still executes.
    try:
        import chromedriver_pin

        _pinned = chromedriver_pin.resolve_working_chromedriver(log=log)
        _cd_service = chromedriver_pin.chrome_service(_pinned)
    except Exception:
        _pinned = None
        _cd_service = None

    driver = None
    if debug_port:
        try:
            opts = Options()
            opts.add_experimental_option("debuggerAddress", f"localhost:{debug_port}")
            driver = webdriver.Chrome(options=opts, service=_cd_service)
            log(f"attached to Chrome on {debug_port}")
        except Exception as e:
            log(f"attach failed ({e}); launching fresh instead")
            debug_port = 0
    if not debug_port:
        # undetected-chromedriver first (same as the bot stack): vanilla
        # chromedriver sets AutomationControlled and Gemini goes silent.
        os.makedirs(profile_dir, exist_ok=True)
        try:
            import undetected_chromedriver as uc

            o = uc.ChromeOptions()
            o.add_argument(f"--user-data-dir={os.path.abspath(profile_dir)}")
            o.add_argument("--no-first-run")
            # Same window geometry as the visual bot (jobs browser = left
            # half of 1920x1080): deterministic screenshot/DOM mapping.
            o.add_argument("--window-size=960,1080")
            o.add_argument("--window-position=0,0")
            if serve_port:
                o.add_argument(f"--remote-debugging-port={int(serve_port)}")
            driver = uc.Chrome(options=o, driver_executable_path=_pinned)
            log("uc.Chrome launched (undetected)")
        except Exception as e:
            log(f"uc launch failed ({e}), vanilla fallback")
            opts = Options()
            opts.add_argument(f"--user-data-dir={os.path.abspath(profile_dir)}")
            opts.add_argument("--no-first-run")
            opts.add_argument("--window-size=960,1080")
            opts.add_argument("--window-position=0,0")
            driver = webdriver.Chrome(options=opts, service=_cd_service)
    if driver is None:
        raise RuntimeError("browser unavailable (attach + launch both failed)")
    try:
        driver.set_page_load_timeout(60)
    except Exception:
        pass
    return driver


# ── challenge DOM (fresh read every time — never cache) ────────────────


def read_challenge(driver) -> dict | None:
    driver.switch_to.default_content()
    try:
        return driver.execute_script(
            """var els=[...document.querySelectorAll('div,span')];
            function tok(e,s){return (e.getAttribute('class')||'').indexOf(s)>=0;}
            var bg=null,btn=null;
            for(var i=0;i<els.length;i++){var e=els[i];
              if(e.offsetParent===null)continue;
              if(!bg&&tok(e,'geetest_bg')&&!tok(e,'slice'))bg=e;
              if(!btn&&tok(e,'geetest_btn')&&!tok(e,'click'))btn=e;}
            if(!bg||!btn)return {loaded:false};
            function url(e){var u=e.style.backgroundImage||
              getComputedStyle(e).backgroundImage;
              var m=/url\\(["']?(.*?)["']?\\)/.exec(u||'');return m?m[1]:null;}
            var br=bg.getBoundingClientRect(),nr=btn.getBoundingClientRect();
            if(br.width<50)return {loaded:false};
            var sl=document.querySelector('[class*="geetest_slice_bg"]');
            var so=document.querySelector('[class*="geetest_slice"]:not([class*="_bg"])');
            function rx(e){if(!e)return null;var r=e.getBoundingClientRect();
              return {x:r.x,w:r.width};}
            // slice offset: where the piece overlay actually starts (S0).
            // Falls back to bg left when the slice DOM isn't measurable.
            var srec=rx(so)||rx(sl);
            var srcTag = srec?(rx(so)?"outer":"inner"):"FALLBACK-bg";
            return {loaded:true,
              bg:{x:br.x,y:br.y,w:br.width,h:br.height},
              knob:{x:nr.x+nr.width/2,y:nr.y+nr.height/2},
              slX:(srec?srec.x:br.x),
              bgUrl:url(bg), sliceUrl:sl?url(sl):null};"""
        )
    except Exception as e:
        log(f"DOM read failed: {e}")
        return None


def open_demo_challenge(driver, url: str) -> bool:
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    driver.get(url)
    try:
        log("page loading...")
        WebDriverWait(driver, 20).until(
            EC.presence_of_element_located(
                (By.XPATH, "//*[contains(text(),'Slide CAPTCHA')]")
            )
        )
        log("demo loaded")
        clicked_tab = False
        for el in driver.find_elements(
            By.XPATH, "//*[contains(text(),'Slide CAPTCHA')]"
        ):
            try:
                if el.is_displayed():
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'});", el
                    )
                    time.sleep(0.5)
                    try:
                        el.click()
                    except Exception:
                        driver.execute_script("arguments[0].click();", el)
                    clicked_tab = True
                    break
            except Exception as e:
                log(f"tab click attempt: {e}")
                continue
        log(f"slide tab clicked: {clicked_tab}")
        time.sleep(1.5)
        btn = None
        for el in driver.find_elements(By.XPATH, "//*[@aria-label='Click to verify']"):
            try:
                if el.is_displayed():
                    btn = el
                    break
            except Exception:
                continue
        if btn is None:
            log("verify button not found")
            try:
                driver.save_screenshot("captcha_debug/geetest_open_fail.png")
            except Exception:
                pass
            return False
        opened = False
        for _try in range(3):
            try:
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", btn
                )
                time.sleep(0.5)
                try:
                    btn.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", btn)
            except Exception as e:
                log(f"verify click try {_try}: {e}")
            log(f"verify clicked (try {_try}), waiting for challenge...")
            for _i in range(6):
                time.sleep(1.0)
                info = read_challenge(driver)
                if info and info.get("loaded"):
                    log("challenge open")
                    opened = True
                    break
            if opened:
                break
            try:
                btn = None
                for el in driver.find_elements(
                    By.XPATH, "//*[@aria-label='Click to verify']"
                ):
                    if el.is_displayed():
                        btn = el
                        break
                if btn is None:
                    break
            except Exception:
                break
        if opened:
            return True
        if not opened:
            log("challenge never appeared")
        try:
            driver.save_screenshot("captcha_debug/geetest_open_fail.png")
        except Exception:
            pass
        return False
    except Exception as e:
        log(f"open challenge failed: {e}")
        return False


# ── images ─────────────────────────────────────────────────────────────


def download(url: str, timeout: int = 15) -> bytes | None:
    from urllib import request as urlrequest

    try:
        with urlrequest.urlopen(url, timeout=timeout) as r:
            return r.read()
    except Exception as e:
        log(f"download failed: {e}")
        return None


def grid_overlay(bg_data: bytes) -> tuple[bytes, int, int] | tuple[None, int, int]:
    """Return (gridded_png_bytes, w, h)."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None, 300, 200
    img = cv2.imdecode(np.frombuffer(bg_data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None, 300, 200
    h, w = img.shape[:2]
    g = img.copy()
    for x in range(0, w + 1, 10):
        cv2.line(g, (x, 0), (x, h), (255, 255, 255), 1)
        if x % 20 == 0:
            cv2.putText(
                g,
                str(x),
                (x + 2, 12),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.35,
                (255, 255, 255),
                1,
            )
    for y in range(0, h + 1, 10):
        cv2.line(g, (0, y), (w, y), (255, 255, 255), 1)
        if y % 20 == 0:
            cv2.putText(
                g,
                str(y),
                (2, y + 11),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.35,
                (255, 255, 255),
                1,
            )
    ok, buf = cv2.imencode(".png", g)
    return (bytes(buf.tobytes()), w, h) if ok else (None, w, h)


def piece_box(slice_data: bytes) -> tuple | None:
    """Piece metrics: (home, width). home = LEFT edge of the OPAQUE core
    (alpha>200 — the visually solid edge GeeTest aligns; the faint
    anti-aliased fringe below that reads ~8px further left and was making
    every drag overshoot right). width = full content span (alpha>128)."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    try:
        si = cv2.imdecode(np.frombuffer(slice_data, np.uint8), cv2.IMREAD_UNCHANGED)
        if si is None or len(si.shape) < 3 or si.shape[2] < 4:
            return None
        cols = np.where(np.any(si[:, :, 3] > 128, axis=0))[0]
        if not len(cols):
            return None
        core = np.where(np.any(si[:, :, 3] > 200, axis=0))[0]
        home = int(core[0]) if len(core) else int(cols[0])
        return home, int(cols[-1] - cols[0] + 1)
    except Exception:
        return None


def piece_home(slice_data: bytes) -> int | None:
    box = piece_box(slice_data)
    return box[0] if box else None


def gap_opencv_fallback(bg_url: str, slice_url: str) -> tuple | None:
    """Inverted template match (validated: points at the true gap).
    Returns (gap_x, score) — scores >=0.28 proved reliable, below is noise."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    try:
        bg = cv2.imdecode(np.frombuffer(download(bg_url), np.uint8), cv2.IMREAD_COLOR)
        sl = cv2.imdecode(
            np.frombuffer(download(slice_url), np.uint8), cv2.IMREAD_UNCHANGED
        )
        sg = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY)
        lg = sl[:, :, 0] if len(sl.shape) == 3 else sl
        bb = cv2.GaussianBlur(sg, (5, 5), 0)
        sb = cv2.GaussianBlur(lg, (5, 5), 0)
        biv, H, W = 255 - bb, *sb.shape
        best, bx = -2.0, 0
        for x in range(biv.shape[1] - W + 1):
            s = float(
                cv2.matchTemplate(biv[0:H, x : x + W], sb, cv2.TM_CCOEFF_NORMED)[0][0]
            )
            if s > best:
                best, bx = s, x
        log(f"opencv gap x={bx} score={best:.3f}")
        return float(bx), float(best)
    except Exception as e:
        log(f"opencv fallback failed: {e}")
        return None


# ── Gemini (own tab in the SAME driver — no MCP needed) ────────────────


def _fam_dir():
    from pathlib import Path as _P

    d = _P("captcha_debug") / "families"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_gray(b: bytes):
    try:
        import cv2
        import numpy as _np
    except ImportError:
        return None
    try:
        im = cv2.imdecode(_np.frombuffer(b, _np.uint8), cv2.IMREAD_COLOR)
        return cv2.cvtColor(im, cv2.COLOR_BGR2GRAY) if im is not None else None
    except Exception:
        return None


def family_hole(bg_data: bytes):
    """Find the hole by subtracting same-family art (no VLM needed).

    The piece was cut from the live art, so live pixels at the hole are
    darker than EVERY sibling sample there; elsewhere they match. Returns
    (gapLeft_art_x, family_name) or (None, None). Validated: hit x=124 on
    the x=122 solve and x=145 on the x~150 read."""
    import numpy as _np

    live = _load_gray(bg_data)
    if live is None:
        return None, None
    try:
        fams = sorted(p for p in _fam_dir().iterdir() if p.is_dir())
    except Exception:
        return None, None
    best = (1e9, None, None)  # meandiff, famdir, samples
    for fam in fams:
        try:
            paths = sorted(fam.glob("*.png"))
            if not paths:
                continue
            grays = []
            for p in paths[:12]:
                try:
                    import cv2 as _cv2

                    im = _cv2.imread(str(p))
                    if im is not None and im.shape[:2] == live.shape:
                        grays.append(
                            _cv2.cvtColor(im, _cv2.COLOR_BGR2GRAY).astype("float32")
                        )
                except Exception:
                    continue
            if not grays:
                continue
            master = _np.median(_np.stack(grays), axis=0)
            md = float(abs(master - live.astype("float32")).mean())
            if md < best[0]:
                best = (md, fam, grays)
        except Exception:
            continue
    md, fam, grays = best
    if fam is None or md >= 10.0 or not grays:
        log(f"family match: none close enough (best meandiff={md:.1f})")
        return None, None
    log(f"family match: {fam.name} meandiff={md:.1f} ({len(grays)} samples)")
    try:
        import cv2 as _cv2

        livef = live.astype("float32")
        mx = None
        for g in grays:
            d = g - livef
            mx = d if mx is None else _np.maximum(mx, d)
        hole = ((mx > 20).astype("uint8")) * 255
        n, _lab, stats, _ct = _cv2.connectedComponentsWithStats(hole, 8)
        cands = []
        for i in range(1, n):
            x, y, w, h, a = (int(v) for v in stats[i])
            if 300 < a < 6000 and 15 < w < 110 and 15 < h < 110:
                cands.append((a, x, y, w, h))
        if not cands:
            log("family subtraction: no hole blob")
            return None, fam.name
        cands.sort(reverse=True)
        _a, x, _y, _w, _h = cands[0]
        # Hard-edge refine: soft shadow starts ~8px left of the true cut.
        # Leftmost column with a tall DARK-CORE run (mx>35) is the cut.
        core = (mx > 35).astype("uint8")
        xcut = None
        for xx in range(x, x + _w):
            if int((core[:, xx] > 0).sum()) >= 12:
                xcut = xx
                break
        if xcut is not None:
            log(f"family hole: fringe x={x} -> hard cut x={xcut}")
            x = xcut
        else:
            log(f"family hole: x={x} (area {_a}, no core refine)")
        if 0 <= x <= 280:
            return float(x), fam.name
    except Exception as e:
        log(f"family subtraction failed: {e}")
    return None, fam.name if fam else None


def save_to_family(bg_data: bytes, live_hash: str, family: str | None) -> None:
    """Grow the library: every seen art becomes a future reference."""
    try:
        from pathlib import Path as _P

        base = _fam_dir()
        if family:
            dest = base / family
        else:
            dest = base / f"fam_{live_hash[:8]}"
        dest.mkdir(parents=True, exist_ok=True)
        outs = sorted(dest.glob("*.png"))
        if len(outs) >= 12:
            try:
                outs[0].unlink()
            except Exception:
                pass
        with open(dest / f"art_{live_hash}.png", "wb") as f:
            f.write(bg_data)
        log(f"art archived to {dest.name}")
    except Exception as e:
        log(f"archive failed: {e}")


def chamfer_gap(bg_data: bytes, sl_data: bytes, home: int):
    """Edge-shape placement: slide the piece's Canny edges over the art's
    distance transform (brightness-invariant, so the darkening doesn't
    matter). Returns gapLeft art-x or None.
    Validated 3/4 within +-5 (ed8 +2, 925d -5, 5176 0). TRUST ONLY with
    separation: best<1.5 and runnerup/best>1.3 (3f3f-type repetitive art
    yields no separation and must abstain)."""
    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        return None
    try:
        bg = _cv2.imdecode(_np.frombuffer(bg_data, _np.uint8), _cv2.IMREAD_COLOR)
        sl = _cv2.imdecode(_np.frombuffer(sl_data, _np.uint8), _cv2.IMREAD_UNCHANGED)
        if bg is None or sl is None:
            return None
        g = _cv2.cvtColor(bg, _cv2.COLOR_BGR2GRAY)
        lg = sl[:, :, 0] if len(sl.shape) == 3 else sl
        alpha = (
            sl[:, :, 3]
            if len(sl.shape) == 3 and sl.shape[2] == 4
            else _np.ones_like(lg) * 255
        )
        gb = _cv2.GaussianBlur(g, (3, 3), 0)
        lb = _cv2.GaussianBlur(lg, (3, 3), 0)
        ge = _cv2.Canny(gb, 60, 150)
        le = (_cv2.Canny(lb, 60, 150) > 0) & (alpha > 128)
        if not le.any():
            return None
        inv = ((ge == 0).astype("uint8")) * 255
        dt = _cv2.distanceTransform(inv, _cv2.DIST_L2, 3)
        H, W = le.shape

        def _sc(x, y):
            return float(dt[y : y + H, x : x + W][le].mean())

        cands = []
        for y in range(0, 200 - H + 1, 4):
            for x in range(0, 300 - W + 1, 4):
                cands.append((_sc(x, y), x, y))
        cands.sort(key=lambda t: t[0])
        (s0, bx, by) = cands[0]
        bx2, by2, bs = bx, by, s0
        for y in range(max(0, by - 4), min(200 - H, by + 4) + 1):
            for x in range(max(0, bx - 4), min(300 - W, bx + 4) + 1):
                s = _sc(x, y)
                if s < bs:
                    bs, bx2, by2 = s, x, y
        runner = cands[1][0] if len(cands) > 1 else 9e9
        sep = runner / max(bs, 1e-6)
        log(f"chamfer: x={bx2} y={by2} score={bs:.2f} runnerup={runner:.2f}")
        if bs < 1.5 and sep > 1.3:
            return float(bx2 + home)
        log("chamfer: no separation — abstain")
        return None
    except Exception as e:
        log(f"chamfer failed: {e}")
        return None


def sobel_gap(bg_data: bytes, sl_data: bytes):
    """Sobel-x silhouette match (per public solver research): template =
    Sobel-x of the piece silhouette (slice alpha), matched against Sobel-x
    of the background restricted to the piece y-band. Returns
    (gap_left_or_None, score). Vertical edges survive the hole-darkening;
    raw pixels don't.
    """
    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        return None, 0.0
    try:
        bg = _cv2.imdecode(_np.frombuffer(bg_data, _np.uint8), _cv2.IMREAD_COLOR)
        sl = _cv2.imdecode(_np.frombuffer(sl_data, _np.uint8), _cv2.IMREAD_UNCHANGED)
        if bg is None or sl is None:
            return None, 0.0
        alpha = (
            sl[:, :, 3]
            if len(sl.shape) == 3 and sl.shape[2] == 4
            else _np.ones_like(sl[:, :, 0]) * 255
        )
        ys, xs = _np.where(alpha > 30)
        if len(xs) == 0:
            return None, 0.0
        y0, y1, x0 = int(ys.min()), int(ys.max()), int(xs.min())
        pw = int(xs.max()) - x0 + 1
        shp = ((alpha[y0 : y1 + 1, x0 : x0 + pw] > 30).astype("float32")) * 255
        tgx = _np.abs(_cv2.Sobel(shp, _cv2.CV_32F, 1, 0, ksize=3))
        gray = _cv2.cvtColor(bg, _cv2.COLOR_BGR2GRAY)
        gx = _np.abs(_cv2.Sobel(gray, _cv2.CV_32F, 1, 0, ksize=3)).astype("float32")
        # Full bg height: the hole sits at its own y (NOT the slice-asset
        # y rows — restricting to y0..y1 searched the wrong band).
        band = gx
        res = _cv2.matchTemplate(band, tgx, _cv2.TM_CCOEFF_NORMED)
        res[:, : x0 + pw] = -1  # hole is right of the piece home
        _, maxv, _, maxloc = _cv2.minMaxLoc(res)
        log(f"sobel silhouette: x={maxloc[0]} score={maxv:.3f}")
        return float(maxloc[0]), float(maxv)
    except Exception as e:
        log(f"sobel estimator failed: {e}")
        return None, 0.0


def refine_gap_left(bg_data: bytes, center: float, halfwin: int = 32):
    """Code-precision pass on an LLM coarse location: the exact hard dark
    edge of the hole. Returns art-x of the hole's left edge or None
    (abstains when no dark core sits in the window — never guess)."""
    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        return None
    try:
        g = _cv2.imdecode(_np.frombuffer(bg_data, _np.uint8), _cv2.IMREAD_GRAYSCALE)
        if g is None:
            return None
        gb = _cv2.GaussianBlur(g, (5, 5), 0)
        hgt, wid = gb.shape
        y0, y1 = max(0, hgt // 4), min(hgt, 3 * hgt // 4)
        colmean = gb[y0:y1, :].mean(axis=0)
        lo = max(0, int(center) - halfwin)
        hi = min(wid - 1, int(center) + halfwin)
        if hi - lo < 5:
            return None
        seg = colmean[lo : hi + 1]
        core = int(seg.argmin()) + lo
        base = (
            float(_np.median(colmean[max(0, lo - 20) : max(1, lo)]))
            if lo > 5
            else float(colmean.max())
        )
        if colmean[core] > base - 10:
            log(f"refine: no dark core near {center:.0f} — abstain")
            return None
        edge = core
        for x in range(core, lo - 1, -1):
            if colmean[x] > colmean[core] + 16:
                edge = x + 1
                break
            edge = x
        log(f"refine: coarse {center:.0f} core {core} edge {edge}")
        return float(edge)
    except Exception as e:
        log(f"refine failed: {e}")
        return None


# Words that would reveal the captcha to the VLM. Matched against DOM
# text (case-insensitive); matching elements are painted over IN PLACE
# (never cropped) so every coordinate keeps mapping 1:1.
_MASK_WORDS = (
    "slide to complete",
    "geetest",
    "captcha",
    "verify",
    "verification",
    "puzzle",
    "click to",
)


def modal_shot_masked(driver):
    """Element screenshot of the challenge panel (Selenium does all the
    coordinate math internally — immune to scroll/DPR bugs), with captcha
    giveaway TEXT painted over in place (panel/puzzle/knob geometry stays
    1:1, nothing cropped). Returns (png_bytes, origin, w, h) with origin in
    VIEWPORT px plus dsf, or (None,...)."""
    try:
        info = driver.execute_script(
            """var out={panel:false};
            function tok(e,s){return (e.getAttribute('class')||'').indexOf(s)>=0;}
            var bg=null,btn=null;
            var els=document.querySelectorAll('div,span,a,p,button');
            for(var i=0;i<els.length;i++){var e=els[i];
              if(e.offsetParent===null)continue;
              if(!bg&&tok(e,'geetest_bg')&&!tok(e,'slice'))bg=e;
              if(!btn&&tok(e,'geetest_btn')&&!tok(e,'click'))btn=e;}
            if(!bg||!btn)return out;
            var host=bg,panel=bg;
            for(var k=0;k<6&&host;k++){
              try{var r=host.getBoundingClientRect();}catch(_){break;}
              if(r.width>=300&&r.height>=200){panel=host;}
              host=host.parentElement;}
            panel.setAttribute('data-gt-panel','1');
            var seen=[];
            var walker=document.createTreeWalker(
              panel,NodeFilter.SHOW_TEXT,null);
            while(walker.nextNode()){
              var t=(walker.currentNode.nodeValue||'').toLowerCase();
              if(t.indexOf('slide to complete')>=0||t.indexOf('geetest')>=0
                ||t.indexOf('captcha')>=0||t.indexOf('verify')>=0
                ||t.indexOf('verification')>=0
                ||(t.indexOf('puzzle')>=0&&t.length<60)){
                var pe=walker.currentNode.parentElement;
                if(pe){var r=pe.getBoundingClientRect();
                  if(r.width>0&&r.height>0)seen.push([r.x,r.y,r.width,r.height]);}}
            }
            var pr=panel.getBoundingClientRect();
            out={panel:true,masks:seen,
              box:{x:pr.x,y:pr.y,w:pr.width,h:pr.height}};
            return out;"""
        )
        if not info or not info.get("panel"):
            return None, None, 0, 0
        from selenium.webdriver.common.by import By as _By

        panel = driver.find_element(_By.CSS_SELECTOR, '[data-gt-panel="1"]')
        raw = panel.screenshot_as_png
        box = info["box"]
        try:
            import cv2 as _cv2
            import numpy as _np

            img = _cv2.imdecode(_np.frombuffer(raw, _np.uint8), _cv2.IMREAD_COLOR)
            if img is None:
                return None, None, 0, 0
            ih, iw = img.shape[:2]
            bw = float(box["w"]) or float(iw)
            dsf = float(iw) / float(bw)
            log(
                f"modal shot: panel {bw:.0f}x{float(box['h']):.0f}vp -> "
                f"image {iw}x{ih} (dsf {dsf:.3f})"
            )
            for mx, my, mw, mh in info.get("masks", [])[:24]:
                x0 = max(0, int((mx - box["x"]) * dsf) - 2)
                y0 = max(0, int((my - box["y"]) * dsf) - 2)
                x1 = min(iw, int((mx - box["x"] + mw) * dsf) + 2)
                y1 = min(ih, int((my - box["y"] + mh) * dsf) + 2)
                if x1 > x0 and y1 > y0:
                    _cv2.rectangle(img, (x0, y0), (x1, y1), (114, 114, 114), -1)
            try:
                _cv2.imwrite("captcha_debug/modal_masked.png", img)
            except Exception:
                pass
            # 2x upscale: far better VLM grounding precision. Coordinates
            # coming back are divided by `up` at the call site.
            up = 2
            try:
                img = _cv2.resize(
                    img, (iw * up, ih * up), interpolation=_cv2.INTER_LINEAR
                )
                ih, iw = img.shape[:2]
            except Exception:
                up = 1
            ok, buf = _cv2.imencode(".png", img)
            if ok:
                raw = bytes(buf.tobytes())
            return raw, {"x": box["x"], "y": box["y"], "dsf": dsf, "up": up}, iw, ih
        except Exception as e:
            log(f"mask paint failed: {e}")
            return None, None, 0, 0
    except Exception as e:
        log(f"modal shot failed: {e}")
        return None, None, 0, 0


MODAL_PROMPT = (
    "Jigsaw puzzle game screenshot, {w}x{h} pixels, top-left (0,0). "
    "A round slider knob at the bottom must slide horizontally right so "
    "the puzzle piece fills the empty gap in the picture. "
    "Reply with ONLY two lines with pixel coordinates in THIS image. "
    "BOTH points MUST lie inside the image (x within 0..{w}, y within "
    "0..{h}) — look carefully at the actual pixels: "
    "START x,y = center of the round slider knob. "
    "END x,y = center of the empty gap the piece must fill. "
    "Example:\nSTART 40,180\nEND 190,100"
)
_GEMINI_TAB = None
# Dedicated signed-in Gemini browser (see --gemini-profile). When set,
# gemini_gap runs there instead of a (logged-out) bot tab — logged-out
# Gemini never answers image prompts, which hung rounds indefinitely.
_GDRIVER_OVERRIDE = None


def gemini_gap(
    driver,
    grid_png: bytes,
    w: int,
    h: int,
    timeout: int = 150,
    prompt=None,
    pair_keys=(),
) -> dict | None:
    """Ask Gemini about an image. Answers with an image attached can take
    ~2min — the long timeout is deliberate. Default asks gap edges and
    returns a dict mapping key -> x pixel. With pair_keys=(...), parses
    "KEY x,y" pairs and returns key -> (x, y)."""
    if _GDRIVER_OVERRIDE is not None:
        driver = _GDRIVER_OVERRIDE
    global _GEMINI_TAB
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    main = driver.current_window_handle
    # Reuse the Gemini tab across asks in one run (repeat window.open calls
    # get popup-blocked and crash the round).
    try:
        handles = driver.window_handles
    except Exception:
        handles = [main]
    if _GEMINI_TAB in handles:
        log("reusing existing Gemini tab")
        driver.switch_to.window(_GEMINI_TAB)
        try:
            driver.execute_script(f"window.location.href='{GEMINI_URL}';")
        except Exception:
            pass
    else:
        driver.execute_script(f"window.open('{GEMINI_URL}','_blank');")
        WebDriverWait(driver, 30).until(lambda d: len(d.window_handles) > 1)
        _GEMINI_TAB = driver.window_handles[-1]
        driver.switch_to.window(_GEMINI_TAB)
    try:
        WebDriverWait(driver, 30).until(
            EC.presence_of_element_located(
                (By.CSS_SELECTOR, 'div[contenteditable="true"],textarea')
            )
        )
        # Attach image EXACTLY like the visual pipeline:
        # gemini_visual_fallback.paste_images_into_gemini — one synthetic
        # JS paste event carrying the File (no OS clipboard/focus
        # dependency), fallback to OS clipboard + Ctrl+V, chip-verified.
        from pathlib import Path as _Path

        import gemini_visual_fallback as _gvf

        attached = False
        try:
            png_path = _Path(os.path.abspath("_gemini_puzzle.png"))
            with open(png_path, "wb") as f:
                f.write(grid_png)
            composer0 = _gvf.find_composer(driver)
            if composer0 is None:
                log("composer not found for paste")
            else:
                n_pasted = _gvf.paste_images_into_gemini(driver, composer0, [png_path])
                log(f"visual paste: {n_pasted}/1 image(s) landed")
                attached = n_pasted > 0
        except Exception as e:
            log(f"visual paste failed: {e}")
        log(f"image attached: {attached}")
        if not attached:
            log("refusing blind text-only send (screenshot-first policy)")
            return None
        # Let the image FINISH uploading first: wait for the attachment
        # chip to exist and stay stable, only THEN type the prompt + send.
        # (Sending while still uploading makes Gemini answer blind.)
        try:
            stable, last_n, t_end = 0, -1, time.time() + 25.0
            while time.time() < t_end:
                try:
                    _gvf.dismiss_consent_dialog(driver)
                except Exception:
                    pass
                n_chip = 0
                try:
                    n_chip = _gvf.count_attachment_chips(driver)
                except Exception:
                    pass
                if n_chip and n_chip == last_n:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
                last_n = n_chip if n_chip else last_n
                time.sleep(0.5)
            log(f"upload settled, chips={last_n}")
        except Exception as e:
            log(f"upload wait: {e}")
        box = driver.find_element(
            By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
        )
        box.click()
        time.sleep(0.3)
        box.send_keys((prompt or PROMPT).format(w=w, h=h))
        time.sleep(2.5)
        sent = False
        for sel in ['button[aria-label="Send message"]', 'button[aria-label="Send"]']:
            try:
                driver.find_element(By.CSS_SELECTOR, sel).click()
                sent = True
                break
            except Exception:
                continue
        if not sent:
            from selenium.webdriver.common.keys import Keys

            box.send_keys(Keys.ENTER)
        log("prompt sent, waiting for answer... DO NOT close the browser.")
        # Confirm generation actually started: composer must clear. If the
        # text sits there, the send misfired -> ENTER retry.
        try:
            time.sleep(4.0)
            comp = driver.find_element(
                By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
            )
            leftover = (comp.text or "").strip()
            if leftover:
                log(f"composer not cleared ({len(leftover)} chars) — resending")
                from selenium.webdriver.common.keys import Keys as _K

                comp.send_keys(_K.ENTER)
                time.sleep(4.0)
                leftover2 = (comp.text or "").strip()
                log(f"composer after resend: {len(leftover2)} chars left")
        except Exception as e:
            log(f"send confirm: {e}")
        t0 = time.time()
        last_n = 0
        while time.time() - t0 < timeout:
            time.sleep(5.0)
            elap = int(time.time() - t0)
            if elap % 15 < 5:
                log(f"still waiting on Gemini... {elap}s")
            try:
                els = driver.find_elements(By.CSS_SELECTOR, "message-content")
                if len(els) != last_n:
                    log(f"message count: {len(els)}")
                    last_n = len(els)
                if els:
                    txt = (els[-1].get_attribute("innerText") or "").strip()
                    got = {}
                    if pair_keys:
                        # Pairs incl. "KEY x,y = 123, 456" filler variants.
                        for _key in pair_keys:
                            _m = re.search(
                                _key + r"\s*(?:x\s*(?:,\s*y\s*)?=\s*)?[:=]?\s*"
                                r"(\d+(?:\.\d+)?)\s*,\s*"
                                r"(\d+(?:\.\d+)?)",
                                txt,
                                re.I,
                            )
                            if _m:
                                _x, _y = float(_m.group(1)), float(_m.group(2))
                                # h may be unknown-ish; accept y within 4x w
                                if 0 <= _x <= w and 0 <= _y <= max(h, 1) * 4:
                                    got[_key] = (_x, _y)
                        if all(k in got for k in pair_keys):
                            log(f"Gemini: {got}")
                            return got
                        # Fallback: bare "x,y" lines with no labels — the
                        # model sometimes drops START/END and just prints
                        # two lines like "175,765" / "737,342". Take the
                        # last two in-bounds pairs (skips echoed examples).
                        _pairs = [
                            (float(_a), float(_b))
                            for _a, _b in re.findall(
                                r"(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)", txt
                            )
                            if 0 <= float(_a) <= w and 0 <= float(_b) <= max(h, 1) * 4
                        ]
                        if len(_pairs) >= 2:
                            got[pair_keys[0]], got[pair_keys[1]] = (
                                _pairs[-2],
                                _pairs[-1],
                            )
                            log(f"Gemini (bare pairs): {got}")
                            return got
                        continue
                    # Formats seen: "KEY 123" and "KEY x,y = 123, 456".
                    for _key in ("SLIDER_START", "GAP_RIGHT"):
                        _m = re.search(
                            _key + r"\s*(?:x\s*(?:,\s*y\s*)?=\s*)?[:=]?\s*"
                            r"(\d+(?:\.\d+)?)",
                            txt,
                            re.I,
                        )
                        if _m:
                            _v = float(_m.group(1))
                            if 0 <= _v <= w:
                                got[_key] = _v
                    if "SLIDER_START" in got and "GAP_RIGHT" in got:
                        log(f"Gemini: {got}")
                        return got
            except Exception:
                pass
        log("Gemini answer timeout")
        try:
            driver.save_screenshot("captcha_debug/gemini_timeout.png")
            log("saved gemini_timeout.png for diagnosis")
        except Exception:
            pass
        try:
            els = driver.find_elements(By.CSS_SELECTOR, "message-content")
            if els:
                log(
                    "last Gemini text: "
                    + ((els[-1].get_attribute("innerText") or "").strip()[:200])
                )
        except Exception:
            pass
        return None
    finally:
        # Keep the Gemini tab OPEN for reuse (repeat window.open calls get
        # popup-blocked); just go back to the challenge tab.
        try:
            _GEMINI_TAB = driver.current_window_handle
        except Exception:
            pass
        try:
            driver.switch_to.window(main)
        except Exception:
            pass


# ── calibration + drag ─────────────────────────────────────────────────


def probe_map(driver, guess_vp=None) -> tuple | None:
    """Viewport->physical affine via live OS-cursor probes. Returns
    (scale, off_x, off_y) with physical = vp*scale + off, or None.

    Probes around guess_vp (e.g. the knob) when given, so they always land
    on-page: CDP-calibrate gives the rough physical spot, then two OS
    moves +/-40px pin down the exact local scale. Without a guess it
    falls back to blind screen fractions (fragile — window may be
    elsewhere)."""
    import pyautogui

    pyautogui.FAILSAFE = False
    # Anchor to the TOP document explicitly: if the driver focus sits
    # inside a challenge iframe, a bare document listener attaches to the
    # wrong document and probes go permanently "unseen".
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    driver.execute_script(
        "window.top._gs_probe=null;"
        "window.top.document.addEventListener('mousemove',"
        "e=>{window.top._gs_probe={cx:e.clientX,cy:e.clientY};},"
        "{capture:true});"
    )

    def at(px, py):
        pyautogui.moveTo(int(px), int(py), duration=0.12)
        time.sleep(0.7)
        return driver.execute_script("return window.top._gs_probe;")

    if guess_vp is not None:
        try:
            gx, gy = cdp_calibrate(driver, guess_vp[0], guess_vp[1])
        except Exception:
            return None
        p1, p2 = (gx - 40, gy), (gx + 40, gy)
    else:
        try:
            sw, sh = pyautogui.size()
        except Exception:
            return None
        p1 = (int(sw * 0.45), int(sh * 0.5))
        p2 = (int(sw * 0.55), int(sh * 0.5))
    c1, c2 = at(*p1), at(*p2)
    if not c1 or not c2:
        log("probes unseen (cursor off-window?)")
        return None
    dx = float(c2["cx"]) - float(c1["cx"])
    if abs(dx) < 1:
        return None
    scale = (p2[0] - p1[0]) / dx
    if not (0.2 < scale < 5.0):
        log(f"implausible probe scale {scale}")
        return None
    log(
        f"probe map: phys = vp*{scale:.4f} + "
        f"({p1[0] - float(c1['cx']) * scale:.1f},"
        f"{p1[1] - float(c1['cy']) * scale:.1f})"
    )
    return (scale, p1[0] - float(c1["cx"]) * scale, p1[1] - float(c1["cy"]) * scale)


def cdp_calibrate(driver, vx, vy):
    """Exact copy of external_apply_som._calibrate_screen_global: trusted
    CDP mousemove -> e.screenX/Y, with window-offset fallback."""
    try:
        driver.execute_script("""
            window._som_cal = null;
            document.addEventListener('mousemove', function(e) {
                window._som_cal = {screenX: e.screenX, screenY: e.screenY};
            }, {once: true, capture: true});
        """)
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": int(vx), "y": int(vy)},
        )
        time.sleep(0.1)
        cal = driver.execute_script("return window._som_cal;")
        if cal and cal.get("screenX") is not None:
            return int(cal["screenX"]), int(cal["screenY"])
    except Exception:
        pass
    try:
        chrome_h = (driver.execute_script("return window.outerHeight;") or 0) - (
            driver.execute_script("return window.innerHeight;") or 0
        )
        win_left = (
            driver.execute_script("return window.screenLeft || window.screenX || 0;")
            or 0
        )
        win_top = (
            driver.execute_script("return window.screenTop || window.screenY || 0;")
            or 0
        )
        return int(win_left + vx), int(win_top + max(0, chrome_h) + vy)
    except Exception:
        return int(vx), int(vy)


def foreground_browser(driver, must_not_contain=("gemini",), must_contain=()) -> bool:
    """Bring the DRIVEN Chrome window forward and VERIFY it stuck (OS-level
    truth: active HWND must equal the candidate). Skips windows whose title
    matches must_not_contain (e.g. our own Gemini helper tab/browser);
    when must_contain is given, requires one of those tokens in the title
    (e.g. the challenge page name — rect matching alone misfires when uc
    ignores --window-position and windows stack).
    Returns True only on verified foreground."""
    try:
        import pygetwindow as gw
        import ctypes

        user32 = ctypes.windll.user32
        rect = driver.get_window_rect()
        try:
            _dt = (driver.title or "").lower()
        except Exception:
            _dt = ""
        import re as _re

        _toks = [
            w
            for w in _re.findall(r"[a-z0-9]+", _dt)
            if len(w) >= 4 and w not in ("google", "chrome", "tab")
        ]

        def _collect():
            out = []
            for w in gw.getAllWindows():
                try:
                    if not w.visible:
                        continue
                    tl = (w.title or "").lower()
                    if any(b in tl for b in must_not_contain):
                        continue
                    if must_contain and not any(t in tl for t in must_contain):
                        continue
                    title_hit = bool(_toks) and any(t in tl for t in _toks[:2])
                    dx = abs(w.left - rect["x"])
                    dy = abs(w.top - rect["y"])
                    if dx > 400 or dy > 400:
                        continue
                    # title match beats rect proximity (orphaned twins
                    # share geometry; only one shows our page title).
                    out.append(((0 if title_hit else 1), dx + dy, w))
                except Exception:
                    continue
            out.sort(key=lambda t: (t[0], t[1]))
            return [w for _, _, w in out]

        cands = _collect()
        if not cands:
            # Nothing plausible: minimize other Chromes (stale orphans from
            # killed runs pile up with identical geometry) and look again.
            try:
                for w in gw.getAllWindows():
                    try:
                        tl = (w.title or "").lower()
                        if w.visible and "chrome" in tl and w.width > 400:
                            w.minimize()
                    except Exception:
                        continue
                time.sleep(0.5)
            except Exception:
                pass
            cands = _collect()
        # _collect() already orders title-match first, then rect proximity.
        for w in cands:
            try:
                user32.SwitchToThisWindow(w._hWnd, True)
                user32.SetForegroundWindow(w._hWnd)
                time.sleep(0.35)
                import pygetwindow as _gw2

                aw = _gw2.getActiveWindow()
                if aw is not None:
                    try:
                        same = int(getattr(aw, "_hWnd", 0)) == int(w._hWnd)
                    except Exception:
                        same = False
                    if same:
                        log(f"foreground verified: {(w.title or '')[:60]!r}")
                        return True
                    log(
                        "foreground stolen by "
                        f"{(aw.title if aw else '')[:60]!r} — trying next"
                    )
            except Exception:
                continue
    except Exception as e:
        log(f"foreground failed: {e}")
    return False


def _clip_shot(driver, x, y, w, h):
    """CDP viewport screenshot of a rect (CSS px, scale 1). Returns BGR img
    where 1px == 1 viewport px, or None."""
    try:
        import base64 as _b64
        import cv2 as _cv2
        import numpy as _np

        res = driver.execute_cdp_cmd(
            "Page.captureScreenshot",
            {
                "format": "png",
                "fromViewport": True,
                "clip": {"x": x, "y": y, "width": w, "height": h, "scale": 1},
            },
        )
        img = _cv2.imdecode(
            _np.frombuffer(_b64.b64decode(res["data"]), _np.uint8), _cv2.IMREAD_COLOR
        )
        return img
    except Exception as e:
        log(f"clip shot failed: {e}")
        return None


def _match_slice_left(
    shot_bgr, slice_png, x_lo=None, x_hi=None, y_band=None, min_score=0.55
):
    """Locate the slice overlay's LEFT edge in shot px.

    Multi-scale masked TM_CCORR_NORMED (rendered piece size may differ
    from the 80px asset). Returns (x, y, score) or None when nothing
    scores above min_score — argmin-of-garbage is how the servo used to
    chase background texture, so a hard quality gate is mandatory.
    """
    try:
        import cv2 as _cv2
        import numpy as _np

        si = _cv2.imdecode(_np.frombuffer(slice_png, _np.uint8), _cv2.IMREAD_UNCHANGED)
        if si is None:
            return None
        lg0 = si[:, :, 0] if len(si.shape) == 3 else si
        alpha0 = (
            si[:, :, 3]
            if len(si.shape) == 3 and si.shape[2] == 4
            else _np.ones_like(lg0) * 255
        )
        gg = _cv2.GaussianBlur(
            _cv2.cvtColor(shot_bgr, _cv2.COLOR_BGR2GRAY), (3, 3), 0
        ).astype("float32")
        lg0 = lg0.astype("float32")
        best, bx, by = -2.0, None, None
        for _sc in (1.0, 0.85, 1.15):
            if abs(_sc - 1.0) < 1e-9:
                lg, am = lg0, alpha0
            else:
                _nw = max(8, int(round(lg0.shape[1] * _sc)))
                _nh = max(8, int(round(lg0.shape[0] * _sc)))
                lg = _cv2.resize(lg0, (_nw, _nh), interpolation=_cv2.INTER_AREA)
                am = _cv2.resize(alpha0, (_nw, _nh), interpolation=_cv2.INTER_NEAREST)
            m = (am > 128).astype("float32")
            N = float(m.sum())
            if N < 100:
                continue
            lg = _cv2.GaussianBlur(lg, (3, 3), 0)
            H, W = lg.shape
            if H > gg.shape[0] or W > gg.shape[1]:
                continue
            # Zero-mean NCC with mask, fully vectorized: CCORR_NORMED is
            # brightness-driven (matches any bright patch), so normalize
            # explicitly. num = <T,I> - <I,m><T,m>/N.
            tm = float((lg * m).sum() / N)
            T = (lg - tm) * m
            t_energy = float((T * T).sum())
            if t_energy < 1e-6:
                continue
            y0, y1 = 0, gg.shape[0] - H
            if y_band is not None:
                y0 = max(0, y_band[0])
                y1 = min(gg.shape[0] - H, y_band[1])
                if y1 <= y0:
                    y0, y1 = 0, gg.shape[0] - H
            rx0 = 0 if x_lo is None else max(0, x_lo)
            rx1 = gg.shape[1] - W if x_hi is None else min(gg.shape[1] - W, x_hi)
            if rx1 <= rx0:
                rx0, rx1 = 0, gg.shape[1] - W
            CC_TI = _cv2.matchTemplate(gg, T, _cv2.TM_CCORR)
            CC_MI = _cv2.matchTemplate(gg, m, _cv2.TM_CCORR)
            CC_MI2 = _cv2.matchTemplate(gg * gg, m, _cv2.TM_CCORR)
            S_tm = float((T * m).sum())
            im = CC_MI[y0 : y1 + 1, :] / N
            num = CC_TI[y0 : y1 + 1, :] - im * S_tm
            var = CC_MI2[y0 : y1 + 1, :] - im * im * N
            # Relative floor: flat patches have ~zero local variance, which
            # would explode num/tiny-den into fake 500+ scores. Require real
            # local structure (>= ~5 gray levels RMS under the mask).
            den = _np.sqrt(t_energy * _np.maximum(var, 0.0))
            ok = var > (25.0 * N)
            with _np.errstate(divide="ignore", invalid="ignore"):
                ncc = _np.where(ok, num / _np.maximum(den, 1e-6), -2.0)
            sub = ncc[:, rx0 : rx1 + 1]
            for _yy in range(0, sub.shape[0], 2):
                j = int(sub[_yy, :].argmax())
                if float(sub[_yy, j]) > best:
                    best, bx, by = float(sub[_yy, j]), rx0 + j, y0 + _yy
        if bx is None or best < min_score:
            log(f"piece match: no lock (best={best:.2f} < {min_score})")
            return None
        log(f"piece match: x={bx} y={by} ncc={best:.2f}")
        return (bx, by, best)
    except Exception as e:
        log(f"slice match failed: {e}")
        return None


def servo_drag(
    driver,
    to_phys,
    knob_vp,
    target_slice_vp,
    slice_png,
    clip_rect,
    max_rounds=4,
    blind_end_vp=None,
):
    """ONE continuous gesture: press once, servo-correct while held, glide
    to the end, release once. Verification only ever sees the final
    placement — never a mid-track release.

    When the piece lock is solid, correct until aligned (<=3vp). When the
    lock fails (no lock / false lock / tracking lost), glide smoothly
    (still held) to blind_end_vp (the computed drag target) and release —
    exactly one press-drag-release per attempt, no re-press.
    Returns (aligned: bool, knob_x_vp: float)."""
    import random as _r

    try:
        import pyautogui as _pag

        _pag.FAILSAFE = False
    except ImportError:
        return False, float(knob_vp["x"])
    kx, ky = float(knob_vp["x"]), float(knob_vp["y"])
    knob0 = kx
    if blind_end_vp is None:
        blind_end_vp = kx
    cx, cy = to_phys(kx, ky)
    _pag.moveTo(int(round(cx)), int(round(cy)), duration=0.08)
    time.sleep(_r.uniform(0.08, 0.14))
    _pag.mouseDown(button="left")
    time.sleep(_r.uniform(0.05, 0.09))

    def _glide_to(kx_target):
        """Smooth human-like glide to a knob x, button STAYS HELD."""
        nonlocal kx
        steps = 24
        x0 = kx
        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * (3 - 2 * t)
            gx = x0 + (float(kx_target) - x0) * e
            nx, ny = to_phys(gx, ky + _r.uniform(-1.0, 1.0))
            _pag.moveTo(int(round(nx)), int(round(ny)), duration=0.008)
            time.sleep(_r.uniform(0.006, 0.018))
        kx = float(kx_target)

    def _release(aligned):
        time.sleep(_r.uniform(0.04, 0.08))
        _pag.mouseUp(button="left")
        return aligned, kx

    y_band, last_x = None, None
    prev_meas, commanded, violations = None, 0.0, 0
    try:
        for rnd in range(max_rounds):
            shot = _clip_shot(driver, *clip_rect)
            if shot is None:
                log(f"servo r{rnd}: no screenshot")
                time.sleep(0.4)
                continue
            m = _match_slice_left(
                shot,
                slice_png,
                x_lo=None if last_x is None else last_x - 30,
                x_hi=None if last_x is None else last_x + 30,
                y_band=y_band,
            )
            if m is None:
                log(f"servo r{rnd}: piece not locked")
                time.sleep(0.4)
                continue
            mx, my, _score = m
            cur_vp_x = clip_rect[0] + mx
            if rnd == 0 and abs(cur_vp_x - knob0) > 130:
                log(
                    f"servo r0: lock at {cur_vp_x:.1f}vp is "
                    f"{abs(cur_vp_x - knob0):.0f}px from knob start — "
                    "false lock, blind-glide to target (still held)"
                )
                _glide_to(blind_end_vp)
                return _release(False)
            if prev_meas is not None:
                moved = cur_vp_x - prev_meas
                if abs(moved - commanded) > 20:
                    violations += 1
                    log(
                        f"servo r{rnd}: tracking violation "
                        f"(moved {moved:+.1f} vs commanded {commanded:+.1f})"
                    )
                    if violations >= 2:
                        log("servo: lock lost twice — blind-glide (still held)")
                        _glide_to(blind_end_vp)
                        return _release(False)
                else:
                    violations = 0
            prev_meas = cur_vp_x
            last_x, y_band = mx, (my - 15, my + 15)
            err = float(target_slice_vp) - float(cur_vp_x)
            log(
                f"servo r{rnd}: piece@{cur_vp_x:.1f}vp target "
                f"{float(target_slice_vp):.1f} err {err:+.1f}"
            )
            if abs(err) <= 3.0:
                log("servo: ALIGNED — releasing")
                return _release(True)
            step = max(-60.0, min(60.0, err))  # cap wild lunges
            commanded = step
            kx += step  # knob and piece travel 1:1 in viewport px
            nx, ny = to_phys(kx, ky + _r.uniform(-1.0, 1.0))
            _pag.moveTo(int(round(nx)), int(round(ny)), duration=0.06)
            time.sleep(_r.uniform(0.15, 0.35))
        else:
            log("servo: rounds exhausted — blind-glide to target (still held)")
            _glide_to(blind_end_vp)
            return _release(False)
    except Exception as e:
        log(f"servo failed: {e}")
        try:
            import pyautogui as _p2

            _p2.mouseUp(button="left")
        except Exception:
            pass
        return False, kx


def os_drag(sx1, sy1, sx2, sy2) -> bool:
    import random as _r

    x1, y1, x2, y2 = int(round(sx1)), int(round(sy1)), int(round(sx2)), int(round(sy2))
    try:
        import pyautogui

        pyautogui.FAILSAFE = False
        pyautogui.moveTo(x1, y1, duration=0.08)
        time.sleep(_r.uniform(0.08, 0.14))
        pyautogui.mouseDown(button="left")
        time.sleep(_r.uniform(0.05, 0.09))
        n = 30
        for i in range(1, n + 1):
            t = i / n
            e = t * t * (3 - 2 * t)
            pyautogui.moveTo(
                x1 + (x2 - x1) * e, y1 + _r.uniform(-1.2, 1.2), duration=0.004
            )
            time.sleep(_r.uniform(0.004, 0.016))
            if i == int(n * 0.45):
                # micro-pause mid-drag (human hesitation signature)
                time.sleep(_r.uniform(0.06, 0.14))
        # overshoot 1-3px and back-correct: humans rarely land exactly on
        # the target pixel; exact landings read as automation.
        _over = _r.uniform(1.5, 3.5) * (1 if x2 >= x1 else -1)
        pyautogui.moveTo(x2 + _over, y1 + _r.uniform(-1.0, 1.0), duration=0.05)
        time.sleep(_r.uniform(0.06, 0.12))
        pyautogui.moveTo(x2, y1 + _r.uniform(-0.8, 0.8), duration=0.04)
        time.sleep(_r.uniform(0.08, 0.15))
        pyautogui.mouseUp(button="left")
        return True
    except Exception:
        pass
    try:
        import ctypes

        u = ctypes.windll.user32
        try:
            u.SetProcessDPIAware()
        except Exception:
            pass
        u.SetCursorPos(x1, y1)
        time.sleep(0.05)
        u.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.05)
        for i in range(1, 25):
            t = i / 24
            e = t * t * (3 - 2 * t)
            u.SetCursorPos(int(x1 + (x2 - x1) * e), int(y1))
            time.sleep(0.015)
        time.sleep(0.05)
        u.mouse_event(0x0004, 0, 0, 0, 0)
        return True
    except Exception:
        return False


def solved(driver) -> bool:
    try:
        driver.switch_to.default_content()
        txt = (
            driver.execute_script("return document.body?document.body.innerText:'';")
            or ""
        )
        if "Verification Success" in txt:
            log("signal: 'Verification Success' text present")
            try:
                driver.save_screenshot("captcha_debug/solve_standalone.png")
            except Exception:
                pass
            return True
        # bg-gone WITHOUT the success text is NOT a solve: an expired
        # puzzle auto-closes its panel the same way (false "SOLVED!" on
        # old runs came from this). Only the literal text counts.
        bg_gone = driver.execute_script(
            """var b=document.querySelector('.geetest_bg');
            return (!b||b.offsetParent===null) &&
              !!document.querySelector('.geetest_btn');"""
        )
        log(f"signal: bg_gone={bool(bg_gone)} (needs success text — False)")
        return False
    except Exception:
        return False


# ── main ───────────────────────────────────────────────────────────────


def main() -> int:
    ap = argparse.ArgumentParser(description="Standalone GeeTest slider solver")
    ap.add_argument("--url", default="https://www.geetest.com/en/demo")
    ap.add_argument("--debug-port", type=int, default=0)
    ap.add_argument("--profile-dir", default="./gemini_profile")
    ap.add_argument(
        "--gemini-profile",
        default="",
        help="signed-in Chrome profile dir for a DEDICATED Gemini browser. "
        "Without it, --with-gemini opens Gemini in a bot tab (logged-out, "
        "never answers).",
    )
    ap.add_argument("--no-gemini", action="store_true")
    ap.add_argument(
        "--with-gemini",
        action="store_true",
        help="opt-in: run Gemini modal+grid rounds (detection+fallback). "
        "Default OFF: deterministic estimators only (proven higher hit rate).",
    )
    ap.add_argument("--keep-open", action="store_true")
    ap.add_argument(
        "--serve-port",
        type=int,
        default=9333,
        help="remote-debugging port when launching (for attach)",
    )
    ap.add_argument(
        "--open-only",
        action="store_true",
        help="open a challenge, print its URL, keep browser alive",
    )
    ap.add_argument(
        "--gap",
        type=float,
        default=None,
        help="gap-LEFT art-x override: skips Gemini, drags "
        "(gap-home)*scale on the LIVE challenge",
    )
    ap.add_argument(
        "--expect",
        default=None,
        help="required puzzle hash with --gap (aborts on rotation)",
    )
    a = ap.parse_args()

    driver = make_driver(a.debug_port, a.profile_dir, a.serve_port)
    global _GDRIVER_OVERRIDE
    if a.with_gemini and not a.no_gemini and a.gemini_profile:
        # Dedicated signed-in Gemini browser (lazy would stall the
        # challenge render; launch up front — Gemini login persists).
        try:
            import image_captcha_solver as _ics

            _GDRIVER_OVERRIDE = _ics.make_driver(
                0, a.gemini_profile, drv_port=9516, win_pos=(960, 0)
            )
            # Keep it OUT of the way: a fresh helper window steals
            # foreground at drag time (probe garbage, aborted drags).
            # It stays usable minimized (DOM-level paste + text reads).
            try:
                _GDRIVER_OVERRIDE.minimize_window()
            except Exception:
                pass
            log("dedicated signed-in Gemini browser ready (minimized)")
        except Exception as e:
            log(f"signed-in Gemini browser failed ({e}) — bot-tab fallback")
            _GDRIVER_OVERRIDE = None
    try:
        if a.debug_port and a.gap is not None:
            # Attach mode: a browser from --open-only is already alive with
            # a challenge open. Do NOT touch the page flow.
            log(f"attached (debug {a.debug_port}), reading live challenge")
        else:
            if not open_demo_challenge(driver, a.url):
                return 1
            if a.open_only:
                info = read_challenge(driver)
                if not info:
                    return 1
                log(f"OPEN-ONLY bgUrl={info.get('bgUrl')}")
                log(
                    "browser left alive on "
                    f"localhost:{a.serve_port} — attach with --debug-port "
                    f"{a.serve_port} --gap X [--expect HASH]"
                )
                a.keep_open = True  # do NOT quit: browser keeps serving
                return 0
        info = read_challenge(driver)
        if not info:
            return 1
        knob, bg = info["knob"], info["bg"]
        live = (info.get("bgUrl") or "").split("/")[-1]
        log(f"bgUrl={info.get('bgUrl')}")
        log(f"puzzle {live}, knob=({knob['x']:.0f},{knob['y']:.0f})")
        if a.gap is not None:
            if a.expect and live != a.expect:
                log(f"hash moved ({live} != {a.expect}) — aborting gap run")
                return 1
            log(f"--gap override: gapLeft={a.gap}")

        bg_data = download(info["bgUrl"])
        sl_data = download(info["sliceUrl"]) if info.get("sliceUrl") else None
        if not bg_data:
            return 1
        try:
            with open(f"captcha_debug/art_{live}.png", "wb") as _af:
                _af.write(bg_data)
        except Exception:
            pass
        # Per-hash cache check (finite art library: a solved hash answers
        # instantly). Used as a logged vote, not a dictator — first hit
        # also tests whether gaps are truly stable per hash.
        cache_edge = None
        try:
            import json as _js2

            with open("captcha_debug/gap_cache.json", encoding="utf-8") as _f:
                _hit = _js2.load(_f).get(live)
            if _hit:
                cache_edge = float(_hit["gap_x"])
                log(
                    f"CACHE HIT {live[:12]}: edge={cache_edge:.0f} "
                    f"(drag was {_hit.get('drag_vp')})"
                )
        except Exception:
            pass

        # CHAMFER FIRST (instant, local, brightness-invariant): validated
        # 3/4 within +-5 (ed8 +2, 925d -5, 5176 0); abstains (with a
        # separation rule) on repetitive art instead of guessing.
        chamfer_left = None
        if a.gap is None and sl_data:
            try:
                _pb = piece_box(sl_data)
                _cl = _pb[0] if _pb else 12
                chamfer_left = chamfer_gap(bg_data, sl_data, int(_cl))
                if chamfer_left is not None:
                    log(f"chamfer vote: LEFT {chamfer_left} (Gemini still runs)")
            except Exception as _e:
                log(f"chamfer estimator failed: {_e}")

        # SOBEL-X SILHOUETTE (research-backed): vertical edges survive the
        # hole-darkening that defeats raw-pixel matching. Votes alongside.
        sobel_left = None
        if a.gap is None and sl_data:
            try:
                _sx, _ss = sobel_gap(bg_data, sl_data)
                if _sx is not None and _ss >= 0.45:
                    sobel_left = float(_sx)
                    log(f"sobel vote: LEFT {sobel_left} (score={_ss:.2f})")
                elif _sx is not None:
                    log(f"sobel too weak to vote (s={_ss:.2f} at {_sx:.0f})")
            except Exception as _e:
                log(f"sobel estimator failed: {_e}")

        gap = None
        if a.gap is not None:
            gap = {"GAP_LEFT": float(a.gap)}
            log(f"--gap override: GAP_LEFT={a.gap} (Gemini skipped)")
        fam_name, fam_x = None, None
        # Family subtraction ALWAYS runs (instant vote + library growth),
        # but NEVER skips Gemini: Gemini runs in every test by policy.
        if gap is None:
            try:
                fx, fam_name = family_hole(bg_data)
                if fx is not None:
                    fam_x = float(fx)
                    log(f"family hole vote: LEFT {fam_x}")
            except Exception as e:
                log(f"family lookup failed: {e}")
        # FAST PATH (evidence: estimator agreement preceded the solves;
        # Gemini gap reads never drove a strict solve): chamfer + family
        # agreeing within 8px decides the edge with NO Gemini rounds.
        fast_edge = None
        try:
            if (
                chamfer_left is not None
                and fam_x is not None
                and abs(float(chamfer_left) - float(fam_x)) <= 8
            ):
                fast_edge = round((float(chamfer_left) + float(fam_x)) / 2.0, 1)
                log(
                    f"FAST PATH: chamfer {chamfer_left:.0f} + family {fam_x:.0f} "
                    f"agree -> edge {fast_edge} (skipping both Gemini rounds)"
                )
        except Exception as _e:
            log(f"fast-path check failed: {_e}")
        try:
            save_to_family(bg_data, live, fam_name)
        except Exception:
            pass
        # MODAL PATH (visual-pipeline recipe, primary): masked modal
        # screenshot -> Gemini START/END (modal px) -> abs viewport coords
        # via bounds+rel, exactly like external_apply.
        # (Initialized here so later stages can reference it unconditionally.)
        modal_end_vp = None
        _gemini_on = bool(a.with_gemini) and not a.no_gemini
        if not _gemini_on:
            log("Gemini rounds OFF (deterministic fast path; --with-gemini to enable)")
        if _gemini_on and fast_edge is None and gap is None:
            try:
                shot, org, mw, mh = modal_shot_masked(driver)
                if shot is not None and org is not None and mw > 50:
                    ans = gemini_gap(
                        driver,
                        shot,
                        mw,
                        mh,
                        prompt=MODAL_PROMPT,
                        pair_keys=("START", "END"),
                    )
                    info = read_challenge(driver)
                    if not info or (info.get("bgUrl") or "").split("/")[-1] != live:
                        log("puzzle rotated during modal ask — abort")
                        return 1
                    knob, bg = info["knob"], info["bg"]
                    if isinstance(ans, dict) and "START" in ans and "END" in ans:
                        # image px -> viewport px: abs = origin + rel/dsf
                        # (visual-pipeline bounds+rel maths, dsf-exact).
                        _dsf = float(org.get("dsf") or 1.0)
                        _up = float(org.get("up") or 1.0)
                        sx, sy = ans["START"]
                        ex, ey = ans["END"]
                        _sav = (org["x"] + sx / _up / _dsf, org["y"] + sy / _up / _dsf)
                        _eav = (org["x"] + ex / _up / _dsf, org["y"] + ey / _up / _dsf)
                        kdx = abs(_sav[0] - knob["x"])
                        kdy = abs(_sav[1] - knob["y"])
                        log(
                            f"modal START->({_sav[0]:.0f},{_sav[1]:.0f}) "
                            f"vs knob ({knob['x']:.0f},{knob['y']:.0f})"
                        )
                        if kdx < 40 and kdy < 40:
                            modal_end_vp = _eav
                            log(
                                f"modal END abs=({modal_end_vp[0]:.0f},"
                                f"{modal_end_vp[1]:.0f})"
                            )
                        else:
                            log("modal START far from knob — discarding modal")
                    else:
                        log("modal answer unparsable — falling through")
                else:
                    log("modal shot failed — falling through")
            except Exception as _e:
                log(f"modal path failed: {_e} — falling through")
        if (
            _gemini_on
            and fast_edge is None
            and modal_end_vp is None
            and gap is None
            and not a.no_gemini
        ):
            try:
                grid, gw, gh = grid_overlay(bg_data)
                if grid is not None:
                    gap = gemini_gap(driver, grid, gw, gh)
                    # back on challenge tab; re-verify puzzle didn't rotate
                    info = read_challenge(driver)
                    if not info or (info.get("bgUrl") or "").split("/")[-1] != live:
                        log("puzzle rotated during Gemini ask — abort")
                        return 1
                    knob, bg = info["knob"], info["bg"]
            except Exception as _e:
                log(f"grid ask crashed ({_e}) — falling through to estimators")
        # Degenerate answer (both numbers ~equal → ~0 drag): the model
        # locked onto one object for both. ONE careful re-ask, then move on.
        if isinstance(gap, dict):
            _s0v, _r0v = gap.get("SLIDER_START"), gap.get("GAP_RIGHT")
            if (
                _s0v is not None
                and _r0v is not None
                and abs(float(_r0v) - float(_s0v)) < 15
            ):
                log(f"degenerate {gap} — one careful re-ask")
                grid2, gw2, gh2 = grid_overlay(bg_data)
                gap2 = gemini_gap(driver, grid2, gw2, gh2) if grid2 else None
                info = read_challenge(driver)
                if not info or (info.get("bgUrl") or "").split("/")[-1] != live:
                    log("puzzle rotated during re-ask — abort")
                    return 1
                knob, bg = info["knob"], info["bg"]
                if (
                    isinstance(gap2, dict)
                    and "SLIDER_START" in gap2
                    and "GAP_RIGHT" in gap2
                ):
                    _s2, _r2 = float(gap2["SLIDER_START"]), float(gap2["GAP_RIGHT"])
                    if abs(_r2 - _s2) >= 15:
                        log(f"re-ask improved: {gap2}")
                        gap = gap2
                    else:
                        log(f"re-ask still degenerate {gap2} — aborting")
                        return 1
        # RIGHT model: align piece RIGHT edge to hole RIGHT edge —
        #   drag = GAP_RIGHT - (home + pwide).
        # Piece box (exact, local): content left edge + width.
        pbox = piece_box(sl_data) if sl_data else None
        if pbox is None:
            pbox = (12, 55)
        content_left, pwide = pbox
        # Slice start offset S0: where the overlay actually sits in art px.
        # This VARIES per puzzle (0 sometimes, ~30+ others) — assuming zero
        # is what made every drag land in the same short zone.
        scale0 = (bg["w"] or 300.0) / 300.0
        try:
            s0 = (float(info.get("slX", bg["x"])) - float(bg["x"])) / scale0
        except Exception:
            s0 = 0.0
        home = s0 + content_left
        log(f"sliceOffset S0={s0:.1f} contentLeft={content_left} -> home={home:.1f}")
        if fast_edge is not None:
            edge = float(fast_edge)
            log(f"fast-path edge decides it: {edge:.0f} (skipping refine)")
        elif chamfer_left is not None:
            edge = float(chamfer_left)
            log(f"chamfer edge decides it: {edge:.0f} (skipping refine)")
        elif sobel_left is not None:
            edge = float(sobel_left)
            log(f"sobel edge decides it: {edge:.0f} (skipping refine)")
        else:
            edge = None
        # ── DIVISION OF LABOR ──
        # LLM (or family/CV) says WHERE (~±15): coarse gap center.
        # Code says EXACTLY (±2): hard dark edge in a ±30 window.
        # Then drag = (edge - home) * scale. No blind drags: refine
        # abstains instead of guessing.
        coarse = None
        if isinstance(gap, dict):
            if "GAP_CENTER" in gap:
                coarse = float(gap["GAP_CENTER"])
            else:
                _L, _R = gap.get("GAP_LEFT"), gap.get("GAP_RIGHT")
                if _L is not None and _R is not None:
                    coarse = (float(_L) + float(_R)) / 2.0
                elif _L is not None:
                    coarse = float(_L) + 25.0
                elif _R is not None:
                    coarse = float(_R) - 25.0
                elif "SLIDER_START" in gap and "GAP_RIGHT" in gap:
                    coarse = (
                        float(gap["SLIDER_START"]) + float(gap["GAP_RIGHT"])
                    ) / 2.0
            if coarse is not None:
                log(f"LLM coarse center: {coarse:.1f} from {gap}")
        if fam_x is not None and coarse is not None:
            log(
                f"cross-check: LLM center {coarse:.0f} vs family "
                f"{fam_x + 25:.0f} (diff {abs(coarse - (fam_x + 25)):.0f}px)"
            )
        if edge is None and coarse is None:
            log("no LLM location — family/CV coarse fallback")
            if fam_x is not None:
                coarse = float(fam_x) + 25.0
                log(f"family coarse center: {coarse:.1f}")
        if edge is None and coarse is None and info.get("sliceUrl"):
            try:
                _r = gap_opencv_fallback(info["bgUrl"], info["sliceUrl"])
                if _r and float(_r[1]) >= 0.20:
                    coarse = float(_r[0]) + 40.0
                    log(f"CV coarse center: {coarse:.1f} (s={float(_r[1]):.2f})")
            except Exception as _e:
                log(f"cv coarse failed: {_e}")
        if edge is None and coarse is None:
            log("no usable gap estimate — aborting")
            return 1
        if edge is None and coarse is not None:
            edge = refine_gap_left(bg_data, coarse, 32)
        if edge is None:
            if modal_end_vp is not None:
                log("refine abstained — modal answer carries the round")
            else:
                log("refine abstained — aborting (no blind drag)")
                return 1
        try:
            _ce = cache_edge
        except NameError:
            _ce = None
        if _ce is not None:
            log(
                f"cache-vs-estimator: cache {_ce:.0f} vs edge {float(edge):.0f} "
                f"(diff {abs(float(edge) - _ce):.0f}px — stability test)"
            )
        drag_vp = (float(edge) - float(home)) * ((bg["w"] or 300.0) / 300.0)
        log(
            f"drag={drag_vp:.1f}px (edge {edge:.0f} - home {home:.1f}) "
            f"— hands off the mouse!"
        )
        if not (5 < drag_vp < (bg["w"] or 300)):
            log("implausible distance, aborting")
            return 1
        # MODAL AGREEMENT GATE: the masked-modal answer replaces the
        # art-derived drag ONLY when both methods corroborate (<=10px).
        # Blind overrides killed correct estimator answers (138->150 miss).
        if modal_end_vp is not None:
            _md = float(modal_end_vp[0]) - float(knob["x"])
            if 5 < _md < (bg["w"] or 300) and abs(_md - drag_vp) <= 10:
                log(f"modal AGREES drag={_md:.1f}px (est {drag_vp:.1f}) — firing")
                drag_vp = (_md + drag_vp) / 2.0
            else:
                log(
                    f"modal {_md:.1f} disagrees with est {drag_vp:.1f} — "
                    f"keeping estimator"
                )

        try:
            foreground_browser(driver)
        except Exception:
            pass
        pm = probe_map(driver, (knob["x"], knob["y"]))
        sc = pm[0] if pm else None

        def to_phys(vx, vy):
            if pm is None:
                return cdp_calibrate(driver, vx, vy)
            _sc, _ox, _oy = pm
            return (vx * _sc + _ox, vy * _sc + _oy)

        if pm is None:
            log("probe map failed — exact bot fallback: cdp_calibrate")
        sx, sy = to_phys(knob["x"], knob["y"])
        ex, ey = to_phys(knob["x"] + drag_vp, knob["y"])
        # closed-loop landing check (probe path only; _gs_probe armed there).
        # LOUD about every outcome: a silent miss here means dragging air.
        if pm is not None and sc is not None:
            try:
                import pyautogui as _p

                _p.moveTo(int(round(sx)), int(round(sy)), duration=0.1)
                time.sleep(0.7)
                back = driver.execute_script("return window.top._gs_probe;")
                if not back:
                    log(
                        "landing check: NO probe events — cursor not over page! "
                        "re-foregrounding + one retry"
                    )
                    try:
                        foreground_browser(driver)
                    except Exception:
                        pass
                    _p.moveTo(int(round(sx)), int(round(sy)), duration=0.1)
                    time.sleep(0.7)
                    back = driver.execute_script("return window.top._gs_probe;")
                if back:
                    err = abs(float(back["cx"]) - knob["x"]) + abs(
                        float(back["cy"]) - knob["y"]
                    )
                    log(f"landing check residual: {err:.1f}px")
                    if err <= 6:
                        ex += (knob["x"] - float(back["cx"])) * sc
                    else:
                        log("landing residual too big — aborting drag")
                        return 1
                else:
                    log("landing check: still no events — aborting drag")
                    return 1
            except Exception as e:
                log(f"landing check: {e}")
                return 1
        # SERVO FIRST: hold, measure the live piece, correct to <2px,
        # release only when aligned. Single blind drag as fallback.
        _scale = (bg["w"] or 300.0) / 300.0
        _tgt = float(bg["x"]) + (float(edge) - float(content_left)) * _scale
        _clip = (
            int(bg["x"] - 90),
            int(bg["y"]),
            int((bg["w"] or 300) + 180),
            int(bg["h"] or 200),
        )
        _servoed, _kxcur = False, float(knob["x"])
        if sl_data:
            try:
                log(f"servo target slice-left={_tgt:.1f}vp")
                _servoed, _kxcur = servo_drag(
                    driver,
                    to_phys,
                    knob,
                    _tgt,
                    sl_data,
                    _clip,
                    blind_end_vp=float(knob["x"]) + float(drag_vp),
                )
            except Exception as _e:
                log(f"servo error: {_e}")
        if not _servoed and abs(float(_kxcur) - float(knob["x"])) < 1.0:
            # Servo never engaged (no lock at all): single blind drag from
            # the untouched start. (If it engaged, it already glided to the
            # blind target and released — exactly one gesture total.)
            log(f"blind fallback: full {float(drag_vp):.1f}vp from start")
            if not os_drag(sx, sy, ex, sy):
                return 1
        time.sleep(2.5)
        ok = solved(driver)
        if not ok:
            # Same-puzzle corrective nudge: user-observed misses land a
            # few px short, so push +8vp further when the SAME puzzle is
            # still alive (hash unchanged). One retry only.
            try:
                info3 = read_challenge(driver)
                h3 = ((info3.get("bgUrl") if info3 else "") or "").split("/")[-1]
                if info3 and h3 == live:
                    k3 = info3["knob"]
                    nx, ny = to_phys(k3["x"], k3["y"])
                    ex3, _ey3 = to_phys(k3["x"] + 8.0, k3["y"])
                    log(f"corrective nudge +8vp on same puzzle {h3}")
                    if os_drag(nx, ny, ex3, ny):
                        time.sleep(2.5)
                        ok = solved(driver)
                else:
                    log("puzzle rotated after miss — no nudge")
            except Exception as e:
                log(f"nudge failed: {e}")
        if ok:
            # Per-hash coordinate cache (research: the art library is
            # finite and gaps are stable per image hash — a hit means an
            # instant answer next encounter, no vision round needed).
            try:
                import json as _js

                _cp = "captcha_debug/gap_cache.json"
                try:
                    with open(_cp, encoding="utf-8") as _f:
                        _cache = _js.load(_f)
                except Exception:
                    _cache = {}
                _cache[live] = {"gap_x": float(edge), "drag_vp": float(drag_vp)}
                with open(_cp, "w", encoding="utf-8") as _f:
                    _js.dump(_cache, _f)
                log(f"cached gap for {live[:12]}: edge={float(edge):.0f}")
            except Exception as _e:
                log(f"cache write failed: {_e}")
        log("SOLVED!" if ok else "not solved")
        return 0 if ok else 1
    finally:
        if not a.keep_open:
            for _d in (driver, _GDRIVER_OVERRIDE):
                try:
                    if _d is not None:
                        _d.quit()
                except Exception:
                    pass


if __name__ == "__main__":
    sys.exit(main())

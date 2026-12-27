#!/usr/bin/env python3
"""Standalone hCaptcha DRAG-puzzle solver (spiral piece -> matching gap).

Proven GeeTest-slider recipe, adapted: screenshot challenge -> Gemini
START/END (neutral jigsaw prompt, no captcha words) -> probe-calibrated
OS drag from the PIECE (no knob here) -> verify via P1_ token.
Free, local-first, Selenium only. No Playwright MCP needed.

Usage:
  python hcaptcha_drag_solver.py [--url URL] [--profile-dir DIR]
                                 [--gemini-profile DIR] [--rounds N]
                                 [--keep-open]
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
import time

DRAG_PROMPT = (
    "Jigsaw puzzle game screenshot, {w}x{h} pixels, top-left (0,0). "
    "White grid lines every 20 pixels with number labels. "
    "A loose puzzle piece must be dragged to fill the empty gap. "
    "Reply with ONLY two lines, reading exact numbers off the grid: "
    "START x,y = center of the LOOSE piece to drag. "
    "END x,y = center of the EMPTY gap it must fill. "
    "Example:\nSTART 60,100\nEND 200,100"
)


def log(msg: str) -> None:
    # Windows consoles (cp1252) crash on unicode (e.g. hCaptcha text) —
    # degrade to ascii instead of killing the round.
    try:
        print(f"[hcapdrag] {msg}", flush=True)
    except UnicodeEncodeError:
        try:
            print(str(msg).encode("ascii", "replace").decode(), flush=True)
        except Exception:
            pass


def _shot_bframe_panel(driver):
    """Screenshot the visible challenge iframe; return (png, rect{x,y,w,h})
    with rect in viewport px, or (None, None)."""
    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        return None, None
    try:
        driver.switch_to.default_content()
        best, best_area = None, 0
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                src = (fr.get_attribute("src") or "").lower()
                if "hcaptcha" not in src:
                    continue
                rect = driver.execute_script(
                    "var r=arguments[0].getBoundingClientRect();"
                    "return {x:r.x,y:r.y,w:r.width,h:r.height};",
                    fr,
                )
                area = (rect.get("w") or 0) * (rect.get("h") or 0)
                vis = driver.execute_script(
                    "var r=arguments[0].getBoundingClientRect();"
                    "return r.width>200 && r.height>200 && "
                    "arguments[0].offsetParent!==null && "
                    "r.x<window.innerWidth && r.y<window.innerHeight && "
                    "r.x+r.width>0 && r.y+r.height>0;",
                    fr,
                )
                if vis and area > best_area:
                    best, best_area = fr, area
            except Exception:
                continue
        if best is None:
            try:
                _nifr = len(driver.find_elements("tag name", "iframe"))
            except Exception:
                _nifr = -1
            log(f"panel shot: no visible hcaptcha iframe ({_nifr} iframes total)")
            return None, None
        rect = driver.execute_script(
            "var r=arguments[0].getBoundingClientRect();"
            "return {x:r.x,y:r.y,w:r.width,h:r.height};",
            best,
        )
        raw = best.screenshot_as_png
        try:
            import time as _t

            with open(f"captcha_debug/hcap_panel_{int(_t.time())}.png", "wb") as _f:
                _f.write(raw)
        except Exception:
            pass
        img = _cv2.imdecode(_np.frombuffer(raw, _np.uint8), _cv2.IMREAD_COLOR)
        if img is None:
            return None, None
        ih, iw = img.shape[:2]
        try:
            _cv2.imwrite("captcha_debug/hcap_panel.png", img)
        except Exception:
            pass
        return raw, {
            "x": rect["x"],
            "y": rect["y"],
            "w": rect["w"],
            "h": rect["h"],
            "iw": iw,
            "ih": ih,
        }
    except Exception as e:
        log(f"panel shot failed: {e}")
        return None, None


def _panel_crop_shot(driver):
    """Mid-hold-safe panel pixels: full-page screenshot cropped to the
    largest hcaptcha iframe rect (device px via DPR). Element screenshots
    go blind while the mouse button is held (probes 2+ got no frame);
    page shots keep working. Returns PNG bytes or None."""
    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        return None
    try:
        driver.switch_to.default_content()
        best, best_area = None, 0
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                rect = driver.execute_script(
                    "var r=arguments[0].getBoundingClientRect();"
                    "return {x:r.x,y:r.y,w:r.width,h:r.height};",
                    fr,
                )
                area = (rect.get("w") or 0) * (rect.get("h") or 0)
                if area > best_area:
                    best, best_area = rect, area
            except Exception as _e:
                _scan_err = str(_e)[:60]
                continue
        if not best:
            try:
                _nifr = len(driver.find_elements("tag name", "iframe"))
            except Exception:
                _nifr = -1
            log(
                f"crop shot: no hcaptcha iframe ({_nifr} total, err={locals().get('_scan_err', '')})"
            )
            return None
        try:
            dpr = float(driver.execute_script("return window.devicePixelRatio||1;"))
        except Exception:
            dpr = 1.0
        full = driver.get_screenshot_as_png()
        img = _cv2.imdecode(_np.frombuffer(full, _np.uint8), _cv2.IMREAD_COLOR)
        if img is None:
            log("crop shot: full-page decode failed")
            return None
        x0, y0 = int(best["x"] * dpr), int(best["y"] * dpr)
        x1, y1 = int((best["x"] + best["w"]) * dpr), int((best["y"] + best["h"]) * dpr)
        H, W = img.shape[:2]
        if x1 - x0 < 50 or y1 - y0 < 50:
            try:
                _sx = driver.execute_script("return window.scrollX;")
                _sy = driver.execute_script("return window.scrollY;")
            except Exception:
                _sx, _sy = "?", "?"
            log(
                f"crop shot: rect collapsed ({x1 - x0}x{y1 - y0}) "
                f"scroll=({_sx},{_sy}) — full-page fallback"
            )
            ok, buf = _cv2.imencode(".png", img)
            return bytes(buf.tobytes()) if ok else None
        x0c, y0c = max(x0, 0), max(y0, 0)
        x1c, y1c = min(x1, W), min(y1, H)
        if x1c - x0c < 50 or y1c - y0c < 50:
            log("crop shot: rect offscreen — full-page fallback")
            ok, buf = _cv2.imencode(".png", img)
            return bytes(buf.tobytes()) if ok else None
        crop = img[y0c:y1c, x0c:x1c]
        ok, buf = _cv2.imencode(".png", crop)
        return bytes(buf.tobytes()) if ok else None
    except Exception as e:
        log(f"crop shot failed: {e}")
        return None


_GEMINI_TAB = None
_LAST_Q = ""
# Last accepted Gemini drag answer + panel hash. A warm tab replays the
# PREVIOUS answer while the new one streams — accepting it drags the
# wrong puzzle. Same pairs on a DIFFERENT panel = stale, keep waiting.
_GEMINI_LAST_A: dict = {"pairs": None, "phash": None}


def _gemini_stale_repeat(s, e, png: bytes) -> bool:
    try:
        import hashlib as _hl

        _h = _hl.md5(png).hexdigest()[:12]
        _p = _GEMINI_LAST_A.get("pairs")
        return (
            _p is not None
            and abs(_p[0][0] - s[0]) < 1
            and abs(_p[0][1] - s[1]) < 1
            and abs(_p[1][0] - e[0]) < 1
            and abs(_p[1][1] - e[1]) < 1
            and _GEMINI_LAST_A.get("phash") != _h
        )
    except Exception:
        return False


def _gemini_note_answer(s, e, png: bytes) -> None:
    try:
        import hashlib as _hl

        _GEMINI_LAST_A["pairs"] = (s, e)
        _GEMINI_LAST_A["phash"] = _hl.md5(png).hexdigest()[:12]
    except Exception:
        pass


# Gemini health: consecutive-None counter (circuit-breaker) + hard
# local-only switch (set by --no-gemini). Checked in solve_round.
_GEMINI_DEAD = {"fails": 0}
_NO_GEMINI = False


def _hover_responsive_spots(driver, rect, raw_png, grid=(4, 3)):
    """Sweep the panel with CDP hover moves; return viewport centroids of
    regions whose pixels change (grab cursors, highlight rings). Empty
    list when nothing responds (wrong layer or static art)."""
    import time as _t

    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        return []
    try:
        base = _cv2.imdecode(_np.frombuffer(raw_png, _np.uint8), _cv2.IMREAD_GRAYSCALE)
    except Exception:
        return []
    if base is None:
        return []
    bh, bw = base.shape[:2]
    spots = []
    try:
        for gy in range(grid[1]):
            for gx in range(grid[0]):
                fx = (gx + 0.5) / grid[0]
                fy = (gy + 0.5) / grid[1]
                vx = rect["x"] + fx * rect["w"]
                vy = rect["y"] + fy * rect["h"]
                driver.execute_cdp_cmd(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": int(round(vx)), "y": int(round(vy))},
                )
                _t.sleep(0.35)
                cur, _ = _shot_bframe_panel(driver)
                if cur is None:
                    continue
                img = _cv2.imdecode(
                    _np.frombuffer(cur, _np.uint8), _cv2.IMREAD_GRAYSCALE
                )
                if img is None:
                    continue
                if img.shape != base.shape:
                    try:
                        img = _cv2.resize(img, (bw, bh), interpolation=_cv2.INTER_AREA)
                    except Exception:
                        continue
                d = (_cv2.absdiff(base, img) > 25).astype("uint8")
                changed = float(d.mean() * 100)
                if changed > 0.4:
                    ys, xs = (d > 0).nonzero()
                    spots.append(
                        (
                            float(xs.mean()) / bw * rect["w"] + rect["x"],
                            float(ys.mean()) / bh * rect["h"] + rect["y"],
                            round(changed, 2),
                        )
                    )
    except Exception as e:
        log(f"hover scan failed: {e}")
    # Deduplicate to ~40px clusters, keep strongest per cluster.
    spots.sort(key=lambda s: -s[2])
    kept = []
    for x, y, c in spots:
        if all(((x - kx) ** 2 + (y - ky) ** 2) ** 0.5 > 40 for kx, ky, _ in kept):
            kept.append((x, y, c))
    log(f"hover scan: {len(spots)} raw -> {len(kept)} spots")
    return [(x, y) for x, y, _ in kept]


# Sweep state: same Gemini answer twice in a row means the SAME puzzle
# survived (no refresh on miss) — step a correction ladder along the drag
# direction instead of repeating the identical miss.
_SWEEP = {"last": None, "n": 0}
_SWEEP_LADDER = [0, 20, -20, 40, -40, 60]


def canvas_readback(driver):
    """Raw canvas pixels via toDataURL (exact backing-store px, no scaling
    ambiguity). Returns (png_bytes, w, h) or (None, None, None). Proven to
    work on the hCaptcha challenge canvas (not tainted). Searches the top
    document AND inside hcaptcha iframes (the challenge canvas lives in
    the bframe — default-content-only search was the blind-servo cause)."""
    _js = (
        "var out={url:null,w:0,h:0};"
        "var cvs=document.querySelectorAll('canvas');"
        "for(var i=0;i<cvs.length;i++){"
        "  try{var r=cvs[i].getBoundingClientRect();"
        "    if(r.width<100)continue;"
        "    out.url=cvs[i].toDataURL('image/png');"
        "    out.w=cvs[i].width;out.h=cvs[i].height;"
        "    break;"
        "  }catch(e){out.err=String(e).slice(0,60);}"
        "}"
        "return out;"
    )
    try:
        import base64 as _b64

        # Top document first (cheap).
        try:
            driver.switch_to.default_content()
            r = driver.execute_script(_js)
            if r and r.get("url"):
                return (
                    _b64.b64decode(r["url"].split(",", 1)[1]),
                    int(r.get("w") or 0),
                    int(r.get("h") or 0),
                )
        except Exception:
            pass
        # Inside hcaptcha iframes (bframe holds the challenge canvas).
        try:
            driver.switch_to.default_content()
            for fr in driver.find_elements("tag name", "iframe"):
                try:
                    if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                        continue
                    driver.switch_to.frame(fr)
                    try:
                        r = driver.execute_script(_js)
                    finally:
                        driver.switch_to.default_content()
                    if r and r.get("url"):
                        log(f"canvas readback: {r.get('w')}x{r.get('h')} via bframe")
                        return (
                            _b64.b64decode(r["url"].split(",", 1)[1]),
                            int(r.get("w") or 0),
                            int(r.get("h") or 0),
                        )
                except Exception:
                    continue
        except Exception:
            pass
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        return None, None, None
    except Exception as e:
        log(f"canvas readback failed: {e}")
        return None, None, None


def gap_from_readback(png_bytes):
    """Dark-hole center in readback px via connected dark blobs.
    Returns (cx, cy, w, h) of best blob or None."""
    try:
        import cv2 as _cv2
        import numpy as _np

        img = _cv2.imdecode(_np.frombuffer(png_bytes, _np.uint8), _cv2.IMREAD_COLOR)
        if img is None:
            return None
        g = _cv2.cvtColor(img, _cv2.COLOR_BGR2GRAY)
        gb = _cv2.GaussianBlur(g, (5, 5), 0)
        dark = ((gb < 90).astype("uint8")) * 255
        n, _, stats, cents = _cv2.connectedComponentsWithStats(dark, 8)
        cands = []
        for i in range(1, n):
            x, y, w, h, a = (int(v) for v in stats[i])
            if 400 < a < 20000 and 15 < w < 200 and 15 < h < 200:
                cands.append((a, x + w / 2, y + h / 2, w, h))
        if not cands:
            return None
        cands.sort(reverse=True)
        _a, cx, cy, w, h = cands[0]
        log(f"readback dark blob: center=({cx:.0f},{cy:.0f}) size={w}x{h}")
        return (cx, cy, w, h)
    except Exception as e:
        log(f"gap-from-readback failed: {e}")
        return None


def ask_gemini_drag(gdriver, png: bytes, w: int, h: int, timeout: int = 150):
    """One Gemini round asking piece-center + gap-center. Returns
    ((sx,sy),(ex,ey)) in IMAGE px or None. Leaves gdriver tidy.
    The conversation tab is REUSED across rounds (fresh tab per round
    answers slowly or never — warm context responds in ~20-30s)."""
    import gemini_visual_fallback as gvf
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import WebDriverWait

    global _GEMINI_TAB
    if gdriver is None:
        log("ask_gemini_drag: no vision driver (local-only) — skipping")
        return None
    main = gdriver.current_window_handle
    path = os.path.abspath("captcha_debug/hcap_grid.png")
    try:
        with open(path, "wb") as f:
            f.write(png)
    except Exception as e:
        log(f"image staging failed: {e}")
        return None
    try:
        try:
            _handles = gdriver.window_handles
        except Exception:
            _handles = []
        if _GEMINI_TAB in _handles:
            log("reusing warm Gemini conversation tab")
            gdriver.switch_to.window(_GEMINI_TAB)
        else:
            gdriver.switch_to.new_window("tab")
            gdriver.get("https://gemini.google.com/app")
            _GEMINI_TAB = gdriver.current_window_handle
        WebDriverWait(gdriver, 30).until(
            lambda d: d.find_elements(
                By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
            )
        )
        try:
            composer = gvf.find_composer(gdriver)
            if composer is None:
                log("gemini composer not found")
                return None
            landed = gvf.paste_images_into_gemini(
                gdriver, composer, [__import__("pathlib").Path(path)]
            )
            log(f"drag image paste: {landed}/1 landed")
            if not landed:
                return None
        except Exception as e:
            log(f"drag paste failed: {e}")
            return None
        try:
            t_end = time.time() + 25.0
            stable, last_n = 0, -1
            while time.time() < t_end:
                try:
                    gvf.dismiss_consent_dialog(gdriver)
                except Exception:
                    pass
                try:
                    n_chip = gvf.count_attachment_chips(gdriver)
                except Exception:
                    n_chip = 0
                if n_chip and n_chip == last_n:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
                last_n = n_chip if n_chip else last_n
                time.sleep(0.5)
        except Exception:
            pass
        try:
            box = gdriver.find_element(
                By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
            )
            try:
                _n_before = len(
                    gdriver.find_elements(By.CSS_SELECTOR, "message-content")
                )
            except Exception:
                _n_before = 0
            box.click()
            time.sleep(0.4)
            box.send_keys(DRAG_PROMPT.format(w=w, h=h))
            time.sleep(2.5)
            try:
                gdriver.find_element(
                    By.CSS_SELECTOR, 'button[aria-label="Send message"]'
                ).click()
            except Exception:
                box.send_keys(Keys.ENTER)
            # SEND VERIFICATION: warm-tab pastes sometimes land without
            # posting — the poll then replays the PREVIOUS answer forever
            # (the identical (830,520) x30 loop). A real send grows the
            # message count; no growth = re-press ENTER, then give up.
            _sent_ok = False
            for _s in range(6):
                time.sleep(5.0)
                try:
                    _n_now = len(
                        gdriver.find_elements(By.CSS_SELECTOR, "message-content")
                    )
                except Exception:
                    _n_now = _n_before
                if _n_now > _n_before:
                    _sent_ok = True
                    break
                if _s == 2:
                    try:
                        box.send_keys(Keys.ENTER)
                        log("send re-pressed (no new message yet)")
                    except Exception:
                        pass
            if not _sent_ok:
                log("send never registered (message count static) — aborting ask")
                return None
            log("drag prompt sent, waiting...")
        except Exception as e:
            log(f"drag prompt send failed: {e}")
            return None
        num_re = r"(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)"
        t0 = time.time()
        _iter = 0
        while time.time() - t0 < timeout:
            time.sleep(5.0)
            _iter += 1
            try:
                els = gdriver.find_elements(By.CSS_SELECTOR, "message-content")
                if not els:
                    log(f"drag wait {_iter}: no message-content yet")
                    continue
                # textContent via JS: fast, no layout/reflow. innerText
                # forces layout on Gemini's huge DOM and wedges for minutes.
                try:
                    txt = (
                        gdriver.execute_script(
                            "return arguments[0].textContent || '';", els[-1]
                        )
                        or ""
                    ).strip()
                except Exception:
                    txt = (els[-1].text or "").strip()
                log(f"drag wait {_iter}: answer len={len(txt)}")
                pairs = []
                for key in ("START", "END"):
                    m = re.search(
                        key + r"\s*(?:x\s*(?:,\s*y\s*)?=\s*)?[:=]?\s*" + num_re,
                        txt,
                        re.I,
                    )
                    if m:
                        x, y = float(m.group(1)), float(m.group(2))
                        if 0 <= x <= w and 0 <= y <= h * 4:
                            pairs.append((key, (x, y)))
                        else:
                            # RESCALE RESCUE: Gemini reports in its resized
                            # space (~1.55x: 845->549 vs truth 550, twice
                            # confirmed). Downscale and re-validate instead
                            # of dropping — the range gate stays strict.
                            rx, ry = x / 1.55, y / 1.55
                            if 0 <= rx <= w and 0 <= ry <= h * 4:
                                log(
                                    f"drag wait {_iter}: {key} ({x:.0f},{y:.0f}) "
                                    f"rescaled -> ({rx:.0f},{ry:.0f})"
                                )
                                pairs.append((key + "~", (rx, ry)))
                            else:
                                log(
                                    f"drag wait {_iter}: {key} ({x:.0f},{y:.0f}) "
                                    f"out of range {w}x{h} — ignored"
                                )
                if len(pairs) == 2:
                    (sx, sy), (ex, ey) = pairs[0][1], pairs[1][1]
                    if abs(ex - sx) + abs(ey - sy) < 30:
                        log(
                            f"Gemini points coincide ({pairs}) — not a drag, "
                            "keep waiting"
                        )
                    elif _gemini_stale_repeat(pairs[0][1], pairs[1][1], png):
                        log(
                            f"drag wait {_iter}: identical to previous round's "
                            "answer on a DIFFERENT panel — stale replay, "
                            "keep waiting for fresh"
                        )
                    else:
                        _gemini_note_answer(pairs[0][1], pairs[1][1], png)
                        log(f"Gemini drag: {pairs}")
                        return pairs[0][1], pairs[1][1]
                bare = [(float(a), float(b)) for a, b in re.findall(num_re, txt)]
                bare_in = [(x, y) for x, y in bare if 0 <= x <= w]
                if bare and not bare_in:
                    log(
                        f"drag wait {_iter}: {len(bare)} pairs all out of "
                        f"range (e.g. {bare[-1]}) — keep waiting"
                    )
                if len(bare_in) >= 2:
                    (sx, sy), (ex, ey) = bare_in[-2], bare_in[-1]
                    if abs(ex - sx) + abs(ey - sy) < 30:
                        log(
                            f"Gemini bare points coincide ({bare_in[-2:]}) — keep waiting"
                        )
                    elif _gemini_stale_repeat((sx, sy), (ex, ey), png):
                        log(
                            f"drag wait {_iter}: bare repeat of previous "
                            "round on a different panel — stale, waiting"
                        )
                    else:
                        _gemini_note_answer((sx, sy), (ex, ey), png)
                        log(f"Gemini drag (bare): {bare_in[-2:]}")
                        return bare_in[-2], bare_in[-1]
            except Exception as e:
                log(f"drag wait {_iter} poll error: {e}")
        log("Gemini drag timeout")
        return None
    finally:
        # Keep the conversation tab alive for reuse (closing forces a cold
        # tab next round — the slow/no-answer failure mode). Only switch back.
        try:
            gdriver.switch_to.window(_GEMINI_TAB or main)
        except Exception:
            pass
        try:
            gdriver.switch_to.default_content()
        except Exception:
            pass


def token_present(driver) -> bool:
    try:
        driver.switch_to.default_content()
        tok = driver.execute_script(
            """var t=document.querySelector('textarea[name="h-captcha-response"]');
            return t?(t.value||''):'';"""
        )
        if tok and tok.startswith("P1_"):
            return True
    except Exception:
        pass
    return False


def _panel_present(driver) -> bool:
    """Lightweight poll: any large visible hcaptcha iframe intersecting
    the viewport (no screenshot)."""
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                ok = driver.execute_script(
                    "var r=arguments[0].getBoundingClientRect();"
                    "return r.width>200 && r.height>200 && "
                    "arguments[0].offsetParent!==null && "
                    "r.x<window.innerWidth && r.y<window.innerHeight && "
                    "r.x+r.width>0 && r.y+r.height>0;",
                    fr,
                )
                if ok:
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def ask_gemini_text(gdriver, png: bytes, prompt: str, timeout: int = 120):
    """One Gemini round returning RAW answer text (for counting/choice
    tasks where coordinates don't apply). Staged image + upload settle +
    send + poll shared with the drag asker. Returns stripped text or None.
    Leaves gdriver tidy."""
    import gemini_visual_fallback as gvf
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import WebDriverWait

    global _GEMINI_TAB
    main = gdriver.current_window_handle
    path = os.path.abspath("captcha_debug/hcap_text.png")
    try:
        with open(path, "wb") as f:
            f.write(png)
    except Exception as e:
        log(f"text image staging failed: {e}")
        return None
    try:
        try:
            _handles = gdriver.window_handles
        except Exception:
            _handles = []
        if _GEMINI_TAB in _handles:
            log("reusing warm Gemini conversation tab")
            gdriver.switch_to.window(_GEMINI_TAB)
        else:
            gdriver.switch_to.new_window("tab")
            gdriver.get("https://gemini.google.com/app")
            _GEMINI_TAB = gdriver.current_window_handle
        WebDriverWait(gdriver, 30).until(
            lambda d: d.find_elements(
                By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
            )
        )
        try:
            composer = gvf.find_composer(gdriver)
            if composer is None:
                log("gemini composer not found")
                return None
            landed = gvf.paste_images_into_gemini(
                gdriver, composer, [__import__("pathlib").Path(path)]
            )
            log(f"text image paste: {landed}/1 landed")
            if not landed:
                return None
        except Exception as e:
            log(f"text paste failed: {e}")
            return None
        try:
            t_end = time.time() + 25.0
            stable, last_n = 0, -1
            while time.time() < t_end:
                try:
                    gvf.dismiss_consent_dialog(gdriver)
                except Exception:
                    pass
                try:
                    n_chip = gvf.count_attachment_chips(gdriver)
                except Exception:
                    n_chip = 0
                if n_chip and n_chip == last_n:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
                last_n = n_chip if n_chip else last_n
                time.sleep(0.5)
        except Exception:
            pass
        try:
            box = gdriver.find_element(
                By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
            )
            box.click()
            time.sleep(0.4)
            box.send_keys(prompt)
            time.sleep(2.5)
            try:
                gdriver.find_element(
                    By.CSS_SELECTOR, 'button[aria-label="Send message"]'
                ).click()
            except Exception:
                box.send_keys(Keys.ENTER)
            log("text prompt sent, waiting...")
        except Exception as e:
            log(f"text prompt send failed: {e}")
            return None
        t0 = time.time()
        _iter = 0
        while time.time() - t0 < timeout:
            time.sleep(5.0)
            _iter += 1
            try:
                els = gdriver.find_elements(By.CSS_SELECTOR, "message-content")
                if not els:
                    log(f"text wait {_iter}: no message-content yet")
                    continue
                try:
                    txt = (
                        gdriver.execute_script(
                            "return arguments[0].textContent || '';", els[-1]
                        )
                        or ""
                    ).strip()
                except Exception:
                    txt = (els[-1].text or "").strip()
                if len(txt) > 3:
                    log(f"Gemini text answer: {txt[:160]!r}")
                    return txt
                log(f"text wait {_iter}: answer too short ({len(txt)})")
            except Exception as e:
                log(f"text wait {_iter} poll error: {e}")
        log("Gemini text timeout")
        return None
    finally:
        try:
            gdriver.switch_to.window(_GEMINI_TAB or main)
        except Exception:
            pass
        try:
            gdriver.switch_to.default_content()
        except Exception:
            pass


def solve_counting_round(driver, gdriver, question: str) -> str:
    """Counting/choice family: screenshot panel -> ask Gemini for the bare
    answer -> click the matching option -> token check. Returns
    solved|retry|error."""
    import random as _r

    from selenium.webdriver.common.by import By

    png, rect = _shot_bframe_panel(driver)
    if png is None or not rect:
        log("no panel for counting round")
        return "error"
    prompt = (
        "Puzzle game screenshot. "
        f"The task says: {question[:200]} "
        "Reply with ONLY the required answer and nothing else: a single "
        "number if it asks how many, otherwise the exact visible choice "
        "text. No explanation."
    )
    ans = ask_gemini_text(gdriver, png, prompt)
    if not ans:
        log("counting ask failed — retry")
        return "retry"
    log(f"counting answer: {ans[:80]!r}")
    # Click the matching option inside the challenge frame: a digit button
    # for how-many tasks, else the button whose text matches the answer.
    import re as _re

    def _tap_el2(_el):
        try:
            _b = driver.execute_script(
                "var b=arguments[0].getBoundingClientRect();"
                "return {x:b.x+b.width/2,y:b.y+b.height/2};",
                _el,
            )
            return _cdp_tap(driver, _b["x"], _b["y"])
        except Exception:
            return False

    try:
        driver.switch_to.default_content()
        clicked = False
        # Largest iframe first (challenge/bframe) — the old first-frame
        # pick entered the checkbox iframe where el.click() dies
        # intercepted under the overlay.
        _frames = []
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                _r0 = driver.execute_script(
                    "var b=arguments[0].getBoundingClientRect();"
                    "return {w:b.width,h:b.height};",
                    fr,
                )
                _frames.append(((_r0.get("w") or 0) * (_r0.get("h") or 0), fr))
            except Exception:
                continue
        _frames.sort(key=lambda t: -t[0])
        for _, fr in _frames:
            try:
                driver.switch_to.frame(fr)
                try:
                    _btns = [
                        el
                        for el in driver.find_elements(
                            By.CSS_SELECTOR, "button, .button, [role=button]"
                        )
                        if el.is_displayed()
                    ]
                    _m = _re.search(r"\d+", ans)
                    if _m:
                        _want = _m.group(0)
                        for el in _btns:
                            try:
                                if (el.text or "").strip() == _want:
                                    if _tap_el2(el):
                                        clicked = True
                                        log(f"clicked option {_want}")
                                        break
                            except Exception:
                                continue
                    if not clicked:
                        _low = ans.strip().lower()
                        for el in _btns:
                            try:
                                _t = (el.text or "").strip().lower()
                                if _t == _low or (_low and _low in _t):
                                    if _tap_el2(el):
                                        clicked = True
                                        log(f"clicked option {ans[:30]!r}")
                                        break
                            except Exception:
                                continue
                finally:
                    driver.switch_to.default_content()
                if clicked:
                    break
            except Exception:
                continue
        if not clicked:
            log("no matching option button — retry")
            return "retry"
        _challenge_submit_tap(driver)
        time.sleep(_r.uniform(1.5, 2.5))
        if token_present(driver):
            log("SOLVED! (P1_ token present)")
            return "solved"
        time.sleep(4.0)
        if token_present(driver):
            log("SOLVED! (token after settle)")
            return "solved"
        return "retry"
    except Exception as e:
        log(f"counting click failed: {e}")
        return "retry"


def _cdp_tap(driver, x, y) -> bool:
    """Trusted-pipeline tap at viewport coords (tile el.click() dies
    intercepted under the overlay — CDP taps register, proven 24-29%)."""
    import random as _r

    try:
        driver.switch_to.default_content()
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": int(round(x)), "y": int(round(y))},
        )
        time.sleep(_r.uniform(0.1, 0.2))
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": int(round(x)),
                "y": int(round(y)),
                "button": "left",
                "clickCount": 1,
            },
        )
        time.sleep(_r.uniform(0.06, 0.12))
        driver.execute_cdp_cmd(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": int(round(x)),
                "y": int(round(y)),
                "button": "left",
                "clickCount": 1,
            },
        )
        return True
    except Exception as _e:
        log(f"cdp tap failed: {_e}")
        return False


def _challenge_submit_tap(driver) -> str:
    """Press Verify/Next/Skip/Submit (or icon-only/lone button) in the
    LARGEST hcaptcha iframe via CDP tap. Returns pattern pressed or ''."""
    from selenium.webdriver.common.by import By

    try:
        driver.switch_to.default_content()
        _frames = []
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                _r = driver.execute_script(
                    "var b=arguments[0].getBoundingClientRect();"
                    "return {w:b.width,h:b.height};",
                    fr,
                )
                _frames.append(((_r.get("w") or 0) * (_r.get("h") or 0), fr))
            except Exception:
                continue
        _frames.sort(key=lambda t: -t[0])
        for _, fr in _frames:
            try:
                driver.switch_to.frame(fr)
                try:
                    _btns = [
                        el
                        for el in driver.find_elements(
                            By.CSS_SELECTOR,
                            "button, .button, [role=button], .button-submit",
                        )
                        if el.is_displayed()
                    ]
                    log(f"submit buttons: {[(el.text or '')[:12] for el in _btns]}")
                    # Verify/Submit/Next BEFORE Skip: Skip abandons selections.
                    for pat in ("verify", "submit", "next", "skip"):
                        for el in _btns:
                            try:
                                txt = (
                                    (el.text or "")
                                    + " "
                                    + (el.get_attribute("aria-label") or "")
                                )
                                if pat in txt.strip().lower():
                                    _b = driver.execute_script(
                                        "var b=arguments[0].getBoundingClientRect();"
                                        "return {x:b.x+b.width/2,y:b.y+b.height/2};",
                                        el,
                                    )
                                    if _cdp_tap(driver, _b["x"], _b["y"]):
                                        log(f"pressed {pat} (cdp tap)")
                                        return pat
                            except Exception:
                                continue
                    for el in _btns:  # icon-only fallback
                        try:
                            if (el.text or "").strip():
                                continue
                            if el.find_elements(By.CSS_SELECTOR, "svg, img, i, span"):
                                _b = driver.execute_script(
                                    "var b=arguments[0].getBoundingClientRect();"
                                    "return {x:b.x+b.width/2,y:b.y+b.height/2};",
                                    el,
                                )
                                if _cdp_tap(driver, _b["x"], _b["y"]):
                                    log("pressed icon-only submit (cdp tap)")
                                    return "icon"
                        except Exception:
                            continue
                finally:
                    driver.switch_to.default_content()
                break
            except Exception:
                continue
    except Exception as _e:
        log(f"submit tap failed: {_e}")
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    return ""


def _solve_grid_canvas(driver, gdriver, question: str) -> str:
    """Grid tasks painted on canvas (no DOM tiles): 3x3 zone overlay on
    the canvas shot, Gemini picks zones, CDP-click zone centers mapped
    to viewport, challenge-frame submit tap, token check."""
    import random as _r
    import re as _re

    from selenium.webdriver.common.by import By

    shot, rect = None, None
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    for el in driver.find_elements(By.CSS_SELECTOR, "canvas"):
                        try:
                            if not el.is_displayed():
                                continue
                            r = driver.execute_script(
                                "var b=arguments[0].getBoundingClientRect();"
                                "return {x:b.x,y:b.y,w:b.width,h:b.height};",
                                el,
                            )
                            if (r.get("w") or 0) >= 100 and (r.get("h") or 0) >= 100:
                                shot = el.screenshot_as_png
                                rect = {
                                    "x": r["x"],
                                    "y": r["y"],
                                    "w": r["w"],
                                    "h": r["h"],
                                }
                                break
                        except Exception:
                            continue
                    if shot is not None:
                        break
                finally:
                    driver.switch_to.default_content()
            except Exception:
                continue
    except Exception as e:
        log(f"grid canvas scan failed: {e}")
        return "retry"
    if shot is None or not rect:
        return "retry"
    try:
        import cv2 as _cv2
        import numpy as _np
        from image_captcha_solver import ask_gemini_tiles as _ask_tiles

        img = _cv2.imdecode(_np.frombuffer(shot, _np.uint8), _cv2.IMREAD_COLOR)
        if img is None:
            return "retry"
        ih, iw = img.shape[:2]
        for zn in range(1, 10):
            cx = ((zn - 1) % 3) * iw // 3 + 30
            cy = ((zn - 1) // 3) * ih // 3 + 42
            _cv2.putText(
                img,
                str(zn),
                (cx, cy),
                _cv2.FONT_HERSHEY_SIMPLEX,
                1.4,
                (255, 255, 255),
                6,
            )
            _cv2.putText(
                img, str(zn), (cx, cy), _cv2.FONT_HERSHEY_SIMPLEX, 1.4, (20, 20, 20), 2
            )
        ok, buf = _cv2.imencode(".png", img)
        if not ok:
            return "retry"
        dsf = iw / max(rect["w"], 1)
        _raw = _ask_tiles(gdriver, bytes(buf.tobytes()), 3, question) or []
        # ask_gemini_tiles returns 0-BASED cell indices (canvas-point zone
        # math consumes them raw; its log line adds +1 for display). The
        # old filter (1..9) silently dropped cell 0 and shifted the rest —
        # every grid pick was off by one. Normalize to 1-based here.
        picks = [int(v) + 1 for v in _raw if 0 <= int(v) <= 8]
        log(f"grid canvas picks: {picks}")
        for num in picks:
            zx = rect["x"] + (((num - 1) % 3 + 0.5) / 3 * iw) / dsf
            zy = rect["y"] + (((num - 1) // 3 + 0.5) / 3 * ih) / dsf
            _cdp_tap(driver, zx, zy)
            time.sleep(_r.uniform(0.4, 0.8))
        _challenge_submit_tap(driver)
        time.sleep(_r.uniform(2.0, 3.0))
        if token_present(driver):
            log("SOLVED! (P1_ token present)")
            return "solved"
        return "retry"
    except Exception as e:
        log(f"grid canvas round failed: {e}")
        return "retry"


def solve_grid_round(driver, gdriver, question: str) -> str:
    """Grid family (3x3 select / similar-places / letters): collect tile
    elements from the DOM, number them on the panel screenshot, ask Gemini
    which numbers match, click those elements, submit, token check.
    Returns solved|retry|error."""
    import random as _r

    from selenium.webdriver.common.by import By

    tiles = []  # (element, cx, cy) viewport px
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    els = driver.find_elements(
                        By.CSS_SELECTOR,
                        ".task-image, img.task-image, [role=option], "
                        ".task-option, .choice, .answer-option, div.task",
                    )
                    for el in els:
                        try:
                            if not el.is_displayed():
                                continue
                            r = driver.execute_script(
                                "var b=arguments[0].getBoundingClientRect();"
                                "return {x:b.x,y:b.y,w:b.width,h:b.height};",
                                el,
                            )
                            if (r.get("w") or 0) < 20:
                                continue
                            tiles.append((el, r["x"] + r["w"] / 2, r["y"] + r["h"] / 2))
                        except Exception:
                            continue
                finally:
                    driver.switch_to.default_content()
                if tiles:
                    break
            except Exception:
                continue
    except Exception as e:
        log(f"grid tile scan failed: {e}")
        return "retry"
    log(f"grid tiles found: {len(tiles)}")
    if not tiles:
        # Canvas-painted grid (no DOM handles — the "objects that repeat"
        # live case): zone-split fallback on the canvas shot.
        log("no DOM tiles — canvas zone fallback")
        return _solve_grid_canvas(driver, gdriver, question)
    png, rect = _shot_bframe_panel(driver)
    if png is None or not rect:
        log("no panel for grid round")
        return "error"
    try:
        import cv2 as _cv2
        import numpy as _np

        img = _cv2.imdecode(_np.frombuffer(png, _np.uint8), _cv2.IMREAD_COLOR)
        if img is None:
            log("grid decode failed")
            return "retry"
        ih, iw = img.shape[:2]
        dsf = iw / max(rect["w"], 1)
        order = sorted(range(len(tiles)), key=lambda i: (tiles[i][2], tiles[i][1]))
        for num, idx in enumerate(order, 1):
            _, cx, cy = tiles[idx]
            px, py = int((cx - rect["x"]) * dsf), int((cy - rect["y"]) * dsf)
            _cv2.putText(
                img,
                str(num),
                (px - 14, py + 14),
                _cv2.FONT_HERSHEY_SIMPLEX,
                1.1,
                (255, 255, 255),
                5,
            )
            _cv2.putText(
                img,
                str(num),
                (px - 14, py + 14),
                _cv2.FONT_HERSHEY_SIMPLEX,
                1.1,
                (20, 20, 20),
                2,
            )
        ok, buf = _cv2.imencode(".png", img)
        labeled = bytes(buf.tobytes()) if ok else png
        try:
            with open("captcha_debug/hcap_grid.png", "wb") as _f:
                _f.write(labeled)
        except Exception:
            pass
    except Exception as e:
        log(f"grid labeling failed: {e}")
        return "retry"
    ans = ask_gemini_text(
        gdriver,
        labeled,
        "Image grid game. Tiles numbered 1-%d left-to-right, top-to-bottom. "
        "Task: %s Reply with ONLY the matching tile numbers, comma-separated "
        "(example: 2,5,7). If none match, reply NONE. No explanation."
        % (len(order), question[:200]),
    )
    if not ans:
        return "retry"
    import re as _re

    picks = [int(v) for v in _re.findall(r"\b(\d{1,2})\b", ans)]
    picks = [v for v in picks if 1 <= v <= len(order)]
    if re.search(r"\bnone\b", ans, re.I) and not picks:
        log("Gemini: NONE match — submitting empty")
    else:
        log(f"Gemini grid picks (1-based): {picks}")
    if not picks:
        picks = []
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    for num in picks:
                        try:
                            _, cx, cy = tiles[order[num - 1]]
                            _cdp_tap(driver, cx, cy)
                            time.sleep(_r.uniform(0.5, 1.0))
                        except Exception:
                            continue
                    # Submit in the challenge frame via CDP tap.
                    _challenge_submit_tap(driver)
                finally:
                    driver.switch_to.default_content()
                break
            except Exception:
                continue
        time.sleep(_r.uniform(2.0, 3.0))
        if token_present(driver):
            log("SOLVED! (P1_ token present)")
            return "solved"
        return "retry"
    except Exception as e:
        log(f"grid click failed: {e}")
        return "retry"


def solve_text_round(driver, gdriver, question: str) -> str:
    """Text family (distorted characters): OCR each candidate image in the
    challenge frame with RapidOCR, type the best read into the frame input,
    submit, token check. Returns solved|retry|error."""
    import random as _r

    from selenium.webdriver.common.by import By

    try:
        from captcha_solver import _ocr_with_rapidocr
    except Exception as e:
        log(f"rapidocr import failed: {e}")
        return "error"
    best_text, best_img = "", None
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    cands = driver.find_elements(By.CSS_SELECTOR, "img, canvas")
                    try:
                        _inv = []
                        for _el in cands:
                            try:
                                _rr = driver.execute_script(
                                    "var b=arguments[0].getBoundingClientRect();"
                                    "return {t:b.tagName,w:Math.round(b.width),"
                                    "h:Math.round(b.height)};",
                                    _el,
                                )
                                _inv.append(
                                    f"{_rr.get('t', '?')}{_rr.get('w')}x{_rr.get('h')}"
                                )
                            except Exception:
                                pass
                        log(f"text candidates ({len(cands)}): {_inv[:12]}")
                    except Exception:
                        pass
                    for el in cands:
                        try:
                            if not el.is_displayed():
                                continue
                            r = driver.execute_script(
                                "var b=arguments[0].getBoundingClientRect();"
                                "return {x:b.x,y:b.y,w:b.width,h:b.height};",
                                el,
                            )
                            if (r.get("w") or 0) < 40 or (r.get("h") or 0) < 20:
                                continue
                            if (r.get("w") or 0) > 600:
                                continue
                            raw = el.screenshot_as_png
                            import base64 as _b64

                            txt = (
                                _ocr_with_rapidocr(_b64.b64encode(raw).decode("ascii"))
                                or ""
                            )
                            import re as _re

                            alnum = _re.sub(r"[^A-Za-z0-9]", "", txt)
                            log(f"ocr candidate: {txt[:40]!r} -> {alnum!r}")
                            # Skip instruction/boilerplate text: the answer is
                            # a SHORT distorted string (2-12 chars), never a
                            # sentence containing these words.
                            _low = alnum.lower()
                            if any(
                                k in _low
                                for k in (
                                    "identify",
                                    "character",
                                    "behind",
                                    "line",
                                    "please",
                                    "select",
                                    "click",
                                    "verify",
                                    "skip",
                                    "captcha",
                                    "human",
                                    "terms",
                                    "privacy",
                                    "report",
                                )
                            ):
                                continue
                            if not (2 <= len(alnum) <= 12):
                                continue
                            if len(alnum) > len(best_text):
                                best_text, best_img = alnum, el
                        except Exception:
                            continue
                finally:
                    driver.switch_to.default_content()
                if best_text:
                    break
            except Exception:
                continue
    except Exception as e:
        log(f"text scan failed: {e}")
        return "error"
    if not best_text:
        # PANEL-LEVEL fallback: run RapidOCR over the whole panel with
        # positioned boxes. Character art sits mid-panel (instructions top,
        # buttons bottom); closest-to-center short string wins.
        try:
            from captcha_solver import _get_rapidocr

            _ppng, _prect = _shot_bframe_panel(driver)
            if _ppng is not None:
                import cv2 as _cv2
                import numpy as _np
                import re as _re3

                _eng = _get_rapidocr()
                if _eng is not None:
                    _parr = _np.frombuffer(_ppng, _np.uint8)
                    _pimg = _cv2.imdecode(_parr, _cv2.IMREAD_COLOR)
                    if _pimg is not None:
                        _res, _ = _eng(_pimg)
                        _ph, _pw = _pimg.shape[:2]
                        log(f"panel OCR rows: {len(_res or [])}")
                        for _ri, _rrow in enumerate(_res or []):
                            try:
                                _rb, _rt = _rrow[0], str(_rrow[1] or "")
                                _rcy = sum(p[1] for p in _rb) / 4.0
                                log(f"  row{_ri}: {ascii(_rt[:50])} y={_rcy:.0f}/{_ph}")
                            except Exception:
                                pass
                        _cands = []
                        _n_len, _n_ban, _n_pos = 0, 0, 0
                        for _row in _res or []:
                            try:
                                _box, _tx = _row[0], str(_row[1] or "")
                            except Exception:
                                continue
                            _al = _re3.sub(r"[^A-Za-z0-9]", "", _tx)
                            if not (2 <= len(_al) <= 12):
                                _n_len += 1
                                continue
                            _ll = _al.lower()
                            if any(
                                k in _ll
                                for k in (
                                    "identify",
                                    "character",
                                    "behind",
                                    "line",
                                    "please",
                                    "select",
                                    "click",
                                    "verify",
                                    "skip",
                                    "captcha",
                                    "human",
                                    "terms",
                                    "privacy",
                                    "report",
                                    "remember",
                                )
                            ):
                                _n_ban += 1
                                continue
                            try:
                                _cx = sum(p[0] for p in _box) / 4.0
                                _cy = sum(p[1] for p in _box) / 4.0
                            except Exception:
                                continue
                            if not (_ph * 0.25 <= _cy <= _ph * 0.80):
                                _n_pos += 1
                                continue
                            _dc = abs(_cx - _pw / 2.0) + abs(_cy - _ph / 2.0)
                            _cands.append((_dc, _al))
                        log(
                            f"panel OCR filter: len-reject={_n_len} "
                            f"banned={_n_ban} offband={_n_pos}"
                        )
                        if _cands:
                            _cands.sort()
                            best_text = _cands[0][1]
                            log(
                                f"panel OCR picks {best_text!r} from "
                                f"{len(_cands)} candidates"
                            )
                        else:
                            # Nothing survived: the occluding LINE likely
                            # merged the glyphs into undetectable blobs.
                            # Remove long near-horizontal lines, re-OCR.
                            try:
                                _gray = _cv2.cvtColor(_pimg, _cv2.COLOR_BGR2GRAY)
                                _edges = _cv2.Canny(_gray, 50, 150)
                                _lns = _cv2.HoughLinesP(
                                    _edges,
                                    1,
                                    3.14159265 / 180,
                                    120,
                                    minLineLength=100,
                                    maxLineGap=8,
                                )
                                _nln = 0
                                if _lns is not None:
                                    import numpy as _npl

                                    for _l in _np.reshape(_lns, (-1, 4)):
                                        _x1, _y1, _x2, _y2 = (int(v) for v in _l)
                                        import math as _m

                                        _ang = abs(
                                            _m.degrees(
                                                _m.atan2(_y2 - _y1, _x2 - _x1 + 1e-6)
                                            )
                                        )
                                        if min(_ang, 180 - _ang) < 12:
                                            _cv2.line(
                                                _pimg,
                                                (_x1 - 4, _y1),
                                                (_x2 + 4, _y2),
                                                (255, 255, 255),
                                                3,
                                            )
                                            _nln += 1
                                log(f"line removal: erased {_nln} line(s)")
                                if _nln:
                                    _res2, _ = _eng(_pimg)
                                    log(f"post-clean OCR rows: {len(_res2 or [])}")
                                    for _row in _res2 or []:
                                        try:
                                            _b2, _t2 = _row[0], str(_row[1] or "")
                                        except Exception:
                                            continue
                                        _a2 = _re3.sub(r"[^A-Za-z0-9]", "", _t2)
                                        if not (2 <= len(_a2) <= 12):
                                            continue
                                        _ll2 = _a2.lower()
                                        if any(
                                            k in _ll2
                                            for k in (
                                                "identify",
                                                "character",
                                                "behind",
                                                "line",
                                                "please",
                                                "select",
                                                "click",
                                                "verify",
                                                "skip",
                                                "captcha",
                                                "human",
                                                "terms",
                                                "privacy",
                                                "report",
                                                "remember",
                                            )
                                        ):
                                            continue
                                        try:
                                            _cx2 = sum(p[0] for p in _b2) / 4.0
                                            _cy2 = sum(p[1] for p in _b2) / 4.0
                                        except Exception:
                                            continue
                                        if not (_ph * 0.15 <= _cy2 <= _ph * 0.90):
                                            continue
                                        best_text = _a2
                                        log(f"post-clean OCR picks {best_text!r}")
                                        break
                            except Exception as _e2:
                                log(f"line-removal pass failed: {_e2}")
        except Exception as _e:
            log(f"panel OCR failed: {_e}")
    if (not best_text or len(best_text) < 2) and gdriver is not None:
        # Gemini vision fallback (research: distorted-text LLM OCR works):
        # show the panel, ask for the bare characters.
        try:
            _pp2, _ = _shot_bframe_panel(driver)
        except Exception:
            _pp2 = None
        if _ppng2 := _pp2:
            _gtxt = ask_gemini_text(
                gdriver,
                _ppng2,
                "Distorted-text image challenge. Look ONLY at the distorted "
                "glyph artwork (ignore instructions, buttons, logos). Reply "
                "with ONLY the characters shown, no spaces, no explanation. "
                "Example: K7p2",
            )
            if _gtxt:
                import re as _re4

                _al4 = _re4.sub(r"\s+", "", _gtxt.strip())
                _al4 = _re4.sub(r"[^A-Za-z0-9]", "", _al4)
                if 1 <= len(_al4) <= 12:
                    best_text = _al4
                    log(f"Gemini text answer: {best_text!r}")
    if not best_text or len(best_text) < 2:
        log("OCR found nothing usable — retry")
        return "retry"
    log(f"text answer: {best_text!r}")
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    inp = None
                    for el in driver.find_elements(
                        By.CSS_SELECTOR, "input[type=text], input:not([type])"
                    ):
                        try:
                            if el.is_displayed():
                                inp = el
                                break
                        except Exception:
                            continue
                    if inp is None:
                        continue
                    inp.click()
                    time.sleep(0.2)
                    try:
                        inp.clear()
                    except Exception:
                        pass
                    for ch in best_text:
                        inp.send_keys(ch)
                        time.sleep(_r.uniform(0.06, 0.16))
                    time.sleep(0.5)
                finally:
                    driver.switch_to.default_content()
                break
            except Exception:
                continue
        # Submit in the challenge frame via CDP tap (el.click dies
        # intercepted under the overlay — same lesson as grid/click).
        _challenge_submit_tap(driver)
        time.sleep(_r.uniform(2.0, 3.0))
        if token_present(driver):
            log("SOLVED! (P1_ token present)")
            return "solved"
        time.sleep(4.0)
        if token_present(driver):
            log("SOLVED! (token after settle)")
            return "solved"
        return "retry"
    except Exception as e:
        log(f"text submit failed: {e}")
        return "retry"


# Submitted click-sets per panel hash. The same puzzle survives a miss —
# resubmitting the identical set burns the round for nothing. On a repeat,
# perturb with the CLIP runner-up instead.
_CLICK_STATE: dict = {}


class _SkipZones(Exception):
    """Control flow: repeat panel skips the zone ask (already failed
    here) and goes straight to exact figure coordinates."""


def _clip_zone_scores(shot_png: bytes, question: str):
    """CLIP 0-8 zone ranking for the canvas shot. Returns [(score, idx0)]
    sorted best-first, or []. Local second opinion on Gemini's picks."""
    try:
        import torch
        from image_captcha_solver import (
            clip_singleton,
            split_cells,
        )
    except Exception as e:
        log(f"CLIP import failed: {e}")
        return []
    try:
        model, processor = clip_singleton()
        cells = split_cells(shot_png, 3)
        q = (question or "")[:160]
        texts = [
            "a character jumping high in the air",
            "a person leaping upward",
            f"a photo of {q}",
            "a photo of something else",
            "empty background",
            "random unrelated objects",
        ]
        out = []
        with torch.no_grad():
            for i, cell in enumerate(cells):
                inp = processor(
                    text=texts, images=cell, return_tensors="pt", padding=True
                )
                probs = model(**inp).logits_per_image.softmax(dim=1)[0].tolist()
                tv = max(probs[0], probs[1])
                out.append((tv, i))
        out.sort(reverse=True)
        log("CLIP zones: " + ", ".join(f"{i + 1}:{s:.2f}" for s, i in out))
        return out
    except Exception as e:
        log(f"CLIP scoring failed: {e}")
        return []


def solve_canvas_point_round(driver, gdriver, question: str) -> str:
    """Canvas tasks (figures painted, no DOM handles): screenshot canvas,
    ask Gemini for click points in image px, CDP-click each (trusted input,
    no foreground needed), submit, token check. Returns solved|retry|error.
    """
    import random as _r

    from selenium.webdriver.common.by import By

    shot, rect = None, None
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    cv = None
                    for el in driver.find_elements(By.CSS_SELECTOR, "canvas"):
                        try:
                            if not el.is_displayed():
                                continue
                            r = driver.execute_script(
                                "var b=arguments[0].getBoundingClientRect();"
                                "return {x:b.x,y:b.y,w:b.width,h:b.height};",
                                el,
                            )
                            if (r.get("w") or 0) >= 100 and (r.get("h") or 0) >= 100:
                                cv = el
                                break
                        except Exception:
                            continue
                    if cv is None:
                        continue
                    raw = cv.screenshot_as_png
                    r = driver.execute_script(
                        "var b=arguments[0].getBoundingClientRect();"
                        "return {x:b.x,y:b.y,w:b.width,h:b.height};",
                        cv,
                    )
                    rect = {"x": r["x"], "y": r["y"], "w": r["w"], "h": r["h"]}
                    import cv2 as _cv2
                    import numpy as _np

                    img = _cv2.imdecode(
                        _np.frombuffer(raw, _np.uint8), _cv2.IMREAD_COLOR
                    )
                    if img is None:
                        continue
                    ih, iw = img.shape[:2]
                    rect["iw"], rect["ih"] = iw, ih
                    shot = raw
                    try:
                        with open("captcha_debug/hcap_canvas.png", "wb") as _f:
                            _f.write(raw)
                    except Exception:
                        pass
                    break
                finally:
                    driver.switch_to.default_content()
            except Exception:
                continue
    except Exception as e:
        log(f"canvas scan failed: {e}")
        return "error"
    if shot is None or not rect:
        log("no canvas found")
        return "retry"
    # Repeat panels skip zones (they already failed here): go straight
    # to exact figure coordinates instead of resubmitting zone guesses.
    # Identity is a 32x32 FUZZY hash — exact bytes never repeat across
    # live re-renders (animations, anti-aliasing), which is why repeat
    # detection never fired before.
    import hashlib as _hlp

    def _ahash(shot_png: bytes):
        """Average-hash: 8x8 luminance vs mean -> 64-bit int. Hamming
        distance absorbs re-render noise that avalanches md5."""
        try:
            import cv2 as _cv2h
            import numpy as _nph

            _im = _cv2h.imdecode(
                _nph.frombuffer(shot_png, _nph.uint8), _cv2h.IMREAD_GRAYSCALE
            )
            if _im is None:
                return None
            _sm = _cv2h.resize(_im, (8, 8), interpolation=_cv2h.INTER_AREA)
            _m = float(_sm.mean())
            _bits = 0
            for _i, _v in enumerate(_sm.flatten().tolist()):
                if _v > _m:
                    _bits |= 1 << _i
            return _bits
        except Exception:
            return None

    def _seen_key(shot_png: bytes):
        _h = _ahash(shot_png)
        if _h is None:
            return _hlp.md5(shot_png).hexdigest()[:12]
        for _k in _CLICK_STATE:
            if isinstance(_k, int):
                _d = bin(_k ^ _h).count("1")
                if _d <= 10:
                    return _k
        return _h

    _seen_before = _seen_key(shot) in _CLICK_STATE
    if _seen_before:
        log("panel seen before — exact-coords path (zones failed here)")
    # Numbered-zone ask FIRST (proven pattern from grid solving): overlay
    # 1-9 on the canvas, ask which zones hold the target figures.
    zone_pts = None
    _do_zones = not _seen_before
    if not _do_zones:
        log("zones skipped (repeat panel)")
    try:
        if not _do_zones:
            raise _SkipZones()
        from image_captcha_solver import ask_gemini_tiles as _ask_tiles
        import cv2 as _cv2b
        import numpy as _npb

        _zim = _cv2b.imdecode(_npb.frombuffer(shot, _npb.uint8), _cv2b.IMREAD_COLOR)
        if _zim is not None:
            _zh, _zw = _zim.shape[:2]
            for _zn in range(1, 10):
                _cx = ((_zn - 1) % 3) * _zw // 3 + 30
                _cy = ((_zn - 1) // 3) * _zh // 3 + 42
                _cv2b.putText(
                    _zim,
                    str(_zn),
                    (_cx, _cy),
                    _cv2b.FONT_HERSHEY_SIMPLEX,
                    1.4,
                    (255, 255, 255),
                    6,
                )
                _cv2b.putText(
                    _zim,
                    str(_zn),
                    (_cx, _cy),
                    _cv2b.FONT_HERSHEY_SIMPLEX,
                    1.4,
                    (20, 20, 20),
                    2,
                )
            _okz, _bufz = _cv2b.imencode(".png", _zim)
            if _okz:
                _zl = _ask_tiles(gdriver, bytes(_bufz.tobytes()), 3, question)
                if _zl:
                    _gem = sorted({int(v) for v in _zl if 0 <= int(v) <= 8})
                    # CLIP corroboration + no-resubmit: intersect Gemini
                    # with CLIP's top zones; if this exact set already
                    # failed on THIS panel, perturb with CLIP's best
                    # untried zone instead of burning another round.
                    _rank = _clip_zone_scores(shot, question)
                    _clip_top = [i for _, i in _rank[:4]] if _rank else []
                    _agreed = [i for i in _gem if i in _clip_top]
                    _final = _agreed or _gem
                    log(
                        f"zone agree: gemini={_gem} clip_top={_clip_top} "
                        f"final={[v + 1 for v in _final]}"
                    )
                    try:
                        _ph = _seen_key(shot)
                        _tried = _CLICK_STATE.setdefault(_ph, [])
                        if [v + 1 for v in _final] in _tried and _rank:
                            for _s, _i in _rank:
                                if _i not in _final:
                                    _final = sorted(_final + [_i])
                                    log(f"repeat set — perturbing +zone {_i + 1}")
                                    break
                        _tried.append([v + 1 for v in _final])
                    except Exception as _e:
                        log(f"click-state failed: {_e}")
                    zone_pts = [
                        (
                            (i % 3 + 0.5) / 3 * rect["iw"],
                            (i // 3 + 0.5) / 3 * rect["ih"],
                        )
                        for i in _final
                    ]
                    log(f"zone picks -> {len(zone_pts)} click points")
    except _SkipZones:
        pass  # intentional: repeat panel goes exact-coords below
    except Exception as _e:
        log(f"zone ask failed: {_e}")
    ans = None
    if zone_pts is None:
        ans = ask_gemini_text(
            gdriver,
            shot,
            "Puzzle game screenshot, "
            f"{rect['iw']}x{rect['ih']} pixels, top-left (0,0). Task: {question[:220]} "
            "Locate each requested figure and reply with NOTHING but its pixel "
            "coordinates in THIS image's own pixels "
            f"(x 0-{rect['iw']}, y 0-{rect['ih']}), one per line, format exactly "
            "like this with no other words: 120,200. Then conclude with one "
            "line ZONE n, where n (1-9) is the 3x3 zone holding the answer "
            "(1-3 top row, 4-6 middle, 7-9 bottom).",
        )
    pts = zone_pts
    if pts is None:
        if not ans:
            return "retry"
        import re as _re

        # Prose-aware extraction: Gemini narrates ("First Character...",
        # dimensions, asides) with MANY number-pairs — soup-clicking all
        # of them burns the round. Prefer pairs on action lines
        # (click/target/point/coordinates/at), else fall back to all.
        _num_re = r"(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)"
        _action_lines = [
            ln
            for ln in (ans or "").splitlines()
            if _re.search(r"click|target|point|coordinate|\bat\b|tap", ln, _re.I)
        ]
        _src = "\n".join(_action_lines) if _action_lines else (ans or "")
        if _action_lines:
            log(
                f"coords from {len(_action_lines)} action lines "
                f"(of {len((ans or '').splitlines())})"
            )
        _raw_pairs = [(float(a), float(b)) for a, b in _re.findall(_num_re, _src)][:3]
        # Rescale rescue (proven on drag STARTs): Gemini reports in its
        # ~1.55x resized space. Downscale out-of-range pairs instead of
        # leaking them into wrong-but-plausible viewport points.
        pts = []
        for _px, _py in _raw_pairs:
            if 0 <= _px <= rect["iw"] and 0 <= _py <= rect["ih"]:
                pts.append((_px, _py))
            else:
                _rx, _ry = _px / 1.55, _py / 1.55
                if 0 <= _rx <= rect["iw"] and 0 <= _ry <= rect["ih"]:
                    log(f"coords rescaled -> ({_rx:.0f},{_ry:.0f})")
                    pts.append((_rx, _ry))
                else:
                    log(f"coords ({_px:.0f},{_py:.0f}) out of range — dropped")
        if not pts:
            # ZONE conclusion (Gemini reasons first, then "ZONE n"): map
            # 3x3 zones to centers, same geometry as the numbered overlay.
            _zm = _re.search(r"ZONE\s*(\d)", ans, _re.I)
            if _zm:
                _zn = int(_zm.group(1))
                if 1 <= _zn <= 9 and rect and rect.get("iw"):
                    pts = [
                        (
                            ((_zn - 1) % 3 + 0.5) / 3 * rect["iw"],
                            ((_zn - 1) // 3 + 0.5) / 3 * rect["ih"],
                        )
                    ]
                    log(f"ZONE conclusion -> zone {_zn}")
    if not pts:
        # Region-word fallback (numbers absent): Gemini often answers
        # "Red panda (bottom-left)" instead of coordinates. Map 3x3 zones.
        _zx = {"left": 0.17, "center": 0.5, "middle": 0.5, "right": 0.83}
        _zy = {
            "top": 0.17,
            "upper": 0.17,
            "middle": 0.5,
            "center": 0.5,
            "bottom": 0.83,
            "lower": 0.83,
        }
        for _line in (ans or "").splitlines():
            _l = _line.lower()
            _xs = [v for k, v in _zx.items() if k in _l]
            _ys = [v for k, v in _zy.items() if k in _l]
            if _xs and _ys:
                pts.append((_xs[0] * rect["iw"], _ys[0] * rect["ih"]))
                log(f"region-word point: {_line.strip()[:40]!r}")
    pts = [(float(a), float(b)) for a, b in pts]
    dsf = rect["iw"] / max(rect["w"], 1)
    pts = [(rect["x"] + x / dsf, rect["y"] + y / dsf) for x, y in pts]
    try:
        _vw = float(driver.execute_script("return window.innerWidth;") or 0)
        _vh = float(driver.execute_script("return window.innerHeight;") or 0)
    except Exception:
        _vw, _vh = 0, 0
    pts = [p for p in pts if -20 <= p[0] <= _vw + 20 and -20 <= p[1] <= _vh + 20][:6]
    if not pts:
        log("no usable click points — retry")
        return "retry"
    log(f"canvas clicks: {[(round(x), round(y)) for x, y in pts]}")
    try:
        import cv2 as _cv2c
        import numpy as _npc

        _before = _cv2c.imdecode(
            _npc.frombuffer(shot, _npc.uint8), _cv2c.IMREAD_GRAYSCALE
        )
    except Exception:
        _before = None
    try:
        for x, y in pts:
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": int(round(x)), "y": int(round(y))},
            )
            time.sleep(_r.uniform(0.15, 0.3))
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": int(round(x)),
                    "y": int(round(y)),
                    "button": "left",
                    "clickCount": 1,
                },
            )
            time.sleep(_r.uniform(0.05, 0.12))
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": int(round(x)),
                    "y": int(round(y)),
                    "button": "left",
                    "clickCount": 1,
                },
            )
            time.sleep(_r.uniform(0.4, 0.8))
        # Click-effect check: selection highlights change panel pixels.
        # NOTE: _before is already a decoded grayscale frame (not bytes).
        try:
            import cv2 as _cv2d
            import numpy as _npd

            _after, _ = _shot_bframe_panel(driver)
            _gb = None
            if _after is not None:
                _gb = _cv2d.imdecode(
                    _npd.frombuffer(_after, _npd.uint8), _cv2d.IMREAD_GRAYSCALE
                )
            if _before is not None and _gb is not None:
                if _gb.shape != _before.shape:
                    _gb = _cv2d.resize(
                        _gb,
                        (_before.shape[1], _before.shape[0]),
                        interpolation=_cv2d.INTER_AREA,
                    )
                    log("click-effect: resized post-shot to match")
                _d = float((_cv2d.absdiff(_before, _gb) > 25).mean() * 100)
                log(
                    f"panel pixels changed by clicks: {_d:.2f}% "
                    f"({'SELECTED' if _d > 0.3 else 'NO-EFFECT — clicks missed'})"
                )
            else:
                log("click-effect check skipped (shot missing)")
        except Exception as _e:
            log(f"click-effect check failed: {_e}")

        def _cdp_tap(_x, _y):
            try:
                driver.switch_to.default_content()
                driver.execute_cdp_cmd(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": int(round(_x)), "y": int(round(_y))},
                )
                time.sleep(_r.uniform(0.1, 0.2))
                driver.execute_cdp_cmd(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mousePressed",
                        "x": int(round(_x)),
                        "y": int(round(_y)),
                        "button": "left",
                        "clickCount": 1,
                    },
                )
                time.sleep(_r.uniform(0.06, 0.12))
                driver.execute_cdp_cmd(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": int(round(_x)),
                        "y": int(round(_y)),
                        "button": "left",
                        "clickCount": 1,
                    },
                )
                return True
            except Exception as _e:
                log(f"cdp tap failed: {_e}")
                return False

        driver.switch_to.default_content()
        _btns_seen = []
        # Target the CHALLENGE (bframe) iframe — the largest one. The old
        # code entered the FIRST hcaptcha iframe (the checkbox) and its
        # el.click() died intercepted under the challenge overlay.
        _frames = []
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                _r2 = driver.execute_script(
                    "var b=arguments[0].getBoundingClientRect();"
                    "return {w:b.width,h:b.height};",
                    fr,
                )
                _frames.append(((_r2.get("w") or 0) * (_r2.get("h") or 0), fr))
            except Exception:
                continue
        _frames.sort(key=lambda t: -t[0])
        for _, fr in _frames:
            try:
                driver.switch_to.frame(fr)
                try:
                    _vis_btns = []
                    for el in driver.find_elements(
                        By.CSS_SELECTOR,
                        "button, .button, [role=button], .button-submit",
                    ):
                        try:
                            if el.is_displayed():
                                _btns_seen.append((el.text or "").strip()[:20])
                                _vis_btns.append(el)
                        except Exception:
                            continue

                    def _tap_el(_el):
                        # Selenium el.click() dies intercepted under the
                        # overlay — CDP tap at the element's viewport
                        # center (tile clicks prove this pipeline works).
                        try:
                            _b = driver.execute_script(
                                "var b=arguments[0].getBoundingClientRect();"
                                "return {x:b.x+b.width/2,y:b.y+b.height/2};",
                                _el,
                            )
                            return _cdp_tap(_b["x"], _b["y"])
                        except Exception:
                            return False

                    _pressed = ""
                    for pat in ("verify", "submit", "next", "skip"):
                        for el in _vis_btns:
                            try:
                                txt = (
                                    (el.text or "")
                                    + " "
                                    + (el.get_attribute("aria-label") or "")
                                )
                                if pat in txt.strip().lower():
                                    if _tap_el(el):
                                        log(f"pressed {pat} (cdp tap)")
                                        _pressed = pat
                                        break
                            except Exception:
                                continue
                        if _pressed:
                            break
                    if not _pressed:
                        # Icon-only submit (empty text, has svg/img child):
                        # the only actionable control — tap it openly.
                        for el in _vis_btns:
                            try:
                                if (el.text or "").strip():
                                    continue
                                kids = el.find_elements(
                                    By.CSS_SELECTOR, "svg, img, i, span"
                                )
                                if kids and _tap_el(el):
                                    log("pressed icon-only submit button (cdp tap)")
                                    _pressed = "icon"
                                    break
                            except Exception:
                                continue
                    if not _pressed and len(_vis_btns) == 1:
                        # Exactly one button-like control and selections were
                        # just made: it can only be submit/next/skip.
                        if _tap_el(_vis_btns[0]):
                            log("pressed lone panel button (cdp tap)")
                            _pressed = "lone"
                        else:
                            log("lone button tap failed")
                    if not _pressed:
                        log("no submit button matched — skipped submit")
                finally:
                    driver.switch_to.default_content()
                break
            except Exception:
                continue
        log(f"visible submit buttons: {_btns_seen}")
        time.sleep(_r.uniform(2.0, 3.0))
        if token_present(driver):
            log("SOLVED! (P1_ token present)")
            return "solved"
        # SUBMIT-EFFECT check: did the tap actually do anything? Hash the
        # panel now vs the post-click frame — unchanged = dead tap (wrong
        # coords), changed = registered (new puzzle art or success path).
        # Distinguishes "wrong tiles" from "dead submit".
        try:
            import hashlib as _hl3

            _post, _ = _shot_bframe_panel(driver)
            _prev = locals().get("_after")
            if _post is not None and _prev is not None:
                _h0 = _hl3.md5(_prev).hexdigest()[:10]
                _h1 = _hl3.md5(_post).hexdigest()[:10]
                log(
                    f"submit-effect: panel hash {_h0} -> {_h1} "
                    f"({'CHANGED' if _h0 != _h1 else 'UNCHANGED — dead tap'})"
                )
            else:
                log("submit-effect check skipped (shot missing)")
        except Exception as _e:
            log(f"submit-effect check failed: {_e}")
        # Slow ACCEPT: verify can lag the tap by seconds — one last look.
        try:
            time.sleep(4.0)
            if token_present(driver):
                log("SOLVED! (P1_ token present after settle)")
                return "solved"
        except Exception:
            pass
        return "retry"
    except Exception as e:
        log(f"canvas click failed: {e}")
        return "retry"


_GDRIVER = None
_GEMINI_PROFILE = ""


def _click_skip(driver) -> bool:
    """Local-only lifeline: non-drag puzzle + no vision available -> press
    Skip so hCaptcha deals a fresh puzzle (which may be drag/CV-solvable).
    Returns True when a Skip control was clicked."""
    try:
        from selenium.webdriver.common.by import By

        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    for el in driver.find_elements(
                        By.CSS_SELECTOR, "button, .button, [role=button]"
                    ):
                        try:
                            if not el.is_displayed():
                                continue
                            if "skip" in (el.text or "").strip().lower():
                                el.click()
                                log("pressed Skip (local-only: cycling for drag)")
                                return True
                        except Exception:
                            continue
                finally:
                    driver.switch_to.default_content()
            except Exception:
                continue
    except Exception as _e:
        log(f"skip click failed: {_e}")
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    # Verify the deal actually changed: screenshot-hash before/after;
    # hCaptcha sometimes needs a second Skip press.
    try:
        import hashlib as _hl2

        _before, _ = _shot_bframe_panel(driver)
        _h0 = _hl2.md5(_before).hexdigest()[:10] if _before else ""
        import time as _t2

        _t2.sleep(3.0)
        _after, _ = _shot_bframe_panel(driver)
        _h1 = _hl2.md5(_after).hexdigest()[:10] if _after else ""
        if _h0 and _h0 == _h1:
            log("Skip: puzzle unchanged — pressing Skip again")
            try:
                from selenium.webdriver.common.by import By as _By2

                driver.switch_to.default_content()
                for _fr in driver.find_elements(_By2.TAG_NAME, "iframe"):
                    try:
                        if "hcaptcha" not in (_fr.get_attribute("src") or "").lower():
                            continue
                        driver.switch_to.frame(_fr)
                        try:
                            for _el in driver.find_elements(
                                _By2.CSS_SELECTOR, "button, .button, [role=button]"
                            ):
                                try:
                                    if not _el.is_displayed():
                                        continue
                                    if "skip" in (_el.text or "").strip().lower():
                                        _el.click()
                                        log("pressed Skip (2nd)")
                                        _t2.sleep(3.0)
                                        break
                                except Exception:
                                    continue
                        finally:
                            driver.switch_to.default_content()
                    except Exception:
                        continue
            except Exception as _e2:
                log(f"2nd skip failed: {_e2}")
        else:
            log("Skip: fresh puzzle dealt")
    except Exception as _e:
        log(f"skip verify failed: {_e}")
    return False


def _ensure_gdriver():
    """Launch the signed-in Gemini browser on first vision need (never up
    front: two simultaneous uc launches starve challenge rendering)."""
    global _GDRIVER
    if _GDRIVER is not None:
        return _GDRIVER
    if _NO_GEMINI or not _GEMINI_PROFILE:
        return None
    try:
        import image_captcha_solver as _ics2

        _GDRIVER = _ics2.make_driver(
            0, _GEMINI_PROFILE, drv_port=9516, win_pos=(960, 0)
        )
        # Park it minimized: the helper window steals foreground at
        # drag time (probe garbage, "cannot foreground browser").
        # DOM-level paste + text reads work fine minimized.
        try:
            _GDRIVER.minimize_window()
        except Exception:
            pass
        log("dedicated signed-in Gemini browser ready (lazy, minimized)")
    except Exception as e:
        log(f"gemini browser failed ({e}) — continuing without it")
        _GDRIVER = None
    return _GDRIVER


# CV candidate memory: same panel hash repeating across retries means
# the SAME puzzle survived a miss — cycle to the next ranked gap
# candidate instead of repeating the identical miss.
_CV_STATE = {"hash": None, "idx": 0}


def _cv_piece(gb, W, H, color_img=None):
    """Loose piece in the right drag panel. Returns (sx, sy, pw, ph)
    image px or None. v2: saturation mask first (colorful spiral arcs
    AND beige cones both separate from the gray panel), brightness-
    deviation as backup. Grayscale OTSU alone merges the piece into
    the panel background (the spiral live-miss)."""
    import cv2 as _cv2
    import numpy as _np

    xa, ya, yb = int(W * 0.70), int(H * 0.25), int(H * 0.85)
    cands = []  # (area, cx, cy, w, h)
    try:
        if color_img is not None:
            hsv = _cv2.cvtColor(color_img, _cv2.COLOR_BGR2HSV)
            smask = ((hsv[:, :, 1] > 60).astype("uint8")) * 255
            roi = smask[ya:yb, xa:]
            n, _l, stats, _c = _cv2.connectedComponentsWithStats(roi, 8)
            for i in range(1, n):
                x, y, w, h, a = (int(v) for v in stats[i])
                if 200 < a < 0.05 * W * H and 0.2 < w / max(h, 1) < 5.0:
                    cands.append((a, x + xa + w / 2, y + ya + h / 2, w, h))
            if cands:
                log(f"CV piece: {len(cands)} saturation candidates")
    except Exception as _e:
        log(f"CV piece sat scan failed: {_e}")
    if not cands:
        # Backup: brightness deviation from panel median.
        try:
            med = float(_np.median(gb[ya:yb, xa:]))
            roi = ((abs(gb[ya:yb, xa:].astype(int) - med) > 40).astype("uint8")) * 255
            n, _l, stats, _c = _cv2.connectedComponentsWithStats(roi, 8)
            for i in range(1, n):
                x, y, w, h, a = (int(v) for v in stats[i])
                if h > 0.5 * (yb - ya):
                    continue  # panel-background junk (full height)
                if 200 < a < 0.05 * W * H and 0.2 < w / max(h, 1) < 5.0:
                    cands.append((a, x + xa + w / 2, y + ya + h / 2, w, h))
            if cands:
                log(f"CV piece: {len(cands)} brightness candidates")
        except Exception as _e:
            log(f"CV piece brightness scan failed: {_e}")
    if not cands:
        return None
    cands.sort(reverse=True)
    _a, sx, sy, pw, ph = cands[0]
    _bx0, _by0 = int(sx - pw / 2), int(sy - ph / 2)
    # Hotspot refinement: thin arcs (16px tall) miss when pressing the
    # bbox center if the core sits off-center. Re-aim at the
    # saturation-weighted centroid inside the winning bbox.
    try:
        if color_img is not None:
            _hsv = _cv2.cvtColor(color_img, _cv2.COLOR_BGR2HSV)
            _x0, _y0 = max(_bx0, 0), max(_by0, 0)
            _x1, _y1 = min(int(sx + pw / 2), W), min(int(sy + ph / 2), H)
            _w = _hsv[_y0:_y1, _x0:_x1, 1].astype(float)
            if _w.sum() > 0:
                _ys, _xs = (_w > 0).nonzero()
                _ws = _w[_ys, _xs]
                sx = float(_x0 + (_xs * _ws).sum() / _ws.sum())
                sy = float(_y0 + (_ys * _ws).sum() / _ws.sum())
                log(f"CV piece hotspot: ({sx:.0f},{sy:.0f})")
    except Exception as _e:
        log(f"CV hotspot refine failed: {_e}")
    # Thin-arc correction: live probes win 12px ABOVE the centroid —
    # the arc's grabbable pixels sit at the TOP of the blob (pale box
    # fills the bottom). Aim top-third for thin pieces; keep centroid
    # for chunky blocks.
    try:
        if ph < 45:
            sy = float(_by0 + ph * 0.35)
            log(f"CV piece top-third: ({sx:.0f},{sy:.0f})")
    except Exception:
        pass
    return (float(sx), float(sy), int(pw), int(ph))


def cv_gap_candidates(raw_png: bytes, piece):
    """Ranked END candidates (image px) for tower/block family, no VLM.
    Votes: (a) notch-bay — deepest dark bay below the header bar with
    bright flanks; (b) lowest tower rim — block center above the
    shortest stack; (c) darkest compact box in the tower band."""
    import cv2 as _cv2
    import numpy as _np

    img = _cv2.imdecode(_np.frombuffer(raw_png, _np.uint8), _cv2.IMREAD_COLOR)
    if img is None:
        return []
    H, W = img.shape[:2]
    gray = _cv2.cvtColor(img, _cv2.COLOR_BGR2GRAY)
    gb = _cv2.GaussianBlur(gray, (5, 5), 0)
    sx, sy, pw, ph = piece
    x_lim = int(sx - pw / 2) - 6
    y0 = int(H * 0.26)  # below header bar
    cands = []  # (rank_score_lower_better, x, y, why)

    # (a) notch-bay: darkness-depth profile. Every deep bay with
    # bright flanks is a gap suspect; rank by lane width near the
    # piece width (the opening mouth ≈ block size; seams and
    # inter-group slots are much thinner/wider).
    try:
        xs = list(range(20, max(x_lim - 10, 30), 5))
        depth = []
        for bx in xs:
            col = gb[y0:, bx : bx + 5].mean(axis=1)
            d = len(col)
            for y in range(len(col) - 10):
                if (col[y : y + 10] > 95).all():
                    d = y + y0
                    break
            depth.append(d)
        _lane_y = min(y0 + 65, H - 5)
        _lane = gb[_lane_y, 20 : max(x_lim - 20, 40)] < 70
        bays = []
        for i in range(6, len(xs) - 6):
            d = depth[i]
            if d < y0 + 60:
                continue
            lb = max(depth[i - 6 : i])
            rb = max(depth[i + 1 : i + 7])
            if lb < d - 40 and rb < d - 40:
                # lane width at fixed height through this bay
                _bi = xs[i] - 20
                _l = _bi
                while _l > 0 and _lane[_l - 1]:
                    _l -= 1
                _r = _bi
                while _r < len(_lane) - 1 and _lane[_r + 1]:
                    _r += 1
                wpx = _r - _l + 1
                bays.append((abs(wpx - pw), xs[i]))
        bays.sort()
        for _rank, (_wscore, _bx) in enumerate(bays[:3]):
            cands.append((_rank * 0.1, float(_bx), float(y0 + ph * 0.25), "notch-bay"))
    except Exception as _e:
        log(f"CV notch scan failed: {_e}")

    # (b) lowest tower rim: bright blobs below band, shortest stack top.
    try:
        band = gb[y0 + 30 : y0 + 170, 20 : max(x_lim - 20, 40)]
        bright = ((band > 120).astype("uint8")) * 255
        n, _l, stats, cents = _cv2.connectedComponentsWithStats(bright, 8)
        rims = []
        for i in range(1, n):
            x, y, w, h, a = (int(v) for v in stats[i])
            if a < 400:
                continue
            rims.append((y, cents[i][0] + 20, w))
        if rims:
            rims.sort(reverse=True)  # lowest top first
            _top, rcx, _rw = rims[0]
            cands.append((1, float(rcx), float(y0 + 30 + _top - ph * 0.42), "low-rim"))
    except Exception as _e:
        log(f"CV rim scan failed: {_e}")

    # (c) darkest compact box in tower band.
    try:
        bx0, bx1 = int(W * 0.12), max(int(W * 0.12) + 10, x_lim)
        by0, by1 = y0, min(y0 + 130, H - 40)
        best_m, best_p = 1e9, None
        for y in range(by0, by1 - 40, 8):
            for x in range(bx0, bx1 - 40, 8):
                m = float(gb[y : y + 40, x : x + 40].mean())
                if m < best_m:
                    best_m, best_p = m, (x + 20, y + 20)
        if best_p is not None:
            cands.append((2, float(best_p[0]), float(best_p[1]), "dark-box"))
    except Exception as _e:
        log(f"CV dark scan failed: {_e}")

    # (d) twin-shape template: crop the piece, match it in the puzzle
    # region left of the panel. Correct for spiral/jigsaw families where
    # the gap is the piece's visual twin (and wrong for tower family
    # where the slot is a dark opening — hence lowest rank).
    try:
        px0 = max(int(sx - pw / 2), 0)
        py0 = max(int(sy - ph / 2), 0)
        tpl = gray[py0 : py0 + ph, px0 : px0 + pw]
        search = gray[:, : max(x_lim - 20, 40)]
        if tpl.size and search.size and tpl.shape[0] < search.shape[0]:
            # Top local maxima per scale (not just the global best): the
            # gap ring correlates strongly too, and retries cycle
            # candidates — an intact-twin hit burns one round, not the run.
            import numpy as _np2

            _hits = []
            for sc in (1.0, 0.85, 1.15):
                tw, th_ = max(int(pw * sc), 8), max(int(ph * sc), 8)
                t2 = _cv2.resize(tpl, (tw, th_))
                if t2.shape[0] >= search.shape[0] or t2.shape[1] >= search.shape[1]:
                    continue
                r = _cv2.matchTemplate(search, t2, _cv2.TM_CCOEFF_NORMED)
                _dil = _cv2.dilate(r, _np2.ones((41, 41), _np2.float32))
                _lm = (r == _dil) & (r > 0.50)
                _ys, _xs = _lm.nonzero()
                for _x, _y in zip(_xs.tolist(), _ys.tolist()):
                    _hx, _hy = _x + tw / 2, _y + th_ / 2
                    # Edge guard: corner/header matches are background
                    # texture (live twin-0.56 at (48,49) = panel corner,
                    # not the gap). Gap lives in the art region.
                    if _hx < 0.05 * W or _hy < 0.15 * H or _hy > 0.95 * H:
                        continue
                    _hits.append((float(r[_y, _x]), _hx, _hy))
            _hits.sort(reverse=True)
            _added = 0
            for _s, _hx, _hy in _hits:
                if all(
                    ((_hx - _ex) ** 2 + (_hy - _ey) ** 2) ** 0.5 > 45
                    for _, _ex, _ey, _ in cands
                ):
                    cands.append(
                        (3 + _added * 0.1, float(_hx), float(_hy), f"twin-{_s:.2f}")
                    )
                    log(f"CV twin-shape: score={_s:.2f} at ({_hx:.0f},{_hy:.0f})")
                    _added += 1
                    if _added >= 3:
                        break
    except Exception as _e:
        log(f"CV twin scan failed: {_e}")

    # Family-aware ranking: thin wide arcs (spiral) have twin-shape
    # gaps on the rings — tower votes (notch/rim) misfire there. Chunky
    # blocks (tower) have dark-opening slots — twin votes misfire there.
    # The piece geometry decides which vote family goes first.
    try:
        _spiral = ph < 45 and pw / max(ph, 1) > 2.0
        if _spiral:
            cands = [
                (r - 5.0 if w.startswith("twin") else r, x, y, w)
                for r, x, y, w in cands
            ]
            log("CV ranking: spiral piece — twin votes first")
        else:
            log("CV ranking: chunky piece — tower votes first")
    except Exception as _e:
        log(f"CV ranking failed: {_e}")
    # Deduplicate within 45px, keep best rank.
    cands.sort()
    kept = []
    for _r, x, y, why in cands:
        if all(((x - kx) ** 2 + (y - ky) ** 2) ** 0.5 > 45 for _, kx, ky in kept):
            kept.append((_r, x, y))
    log(f"CV gap candidates: {[(round(x), round(y), w) for _, x, y, w in cands]}")
    return [(x, y) for _, x, y in kept]


def cv_drag_estimate(raw_png: bytes):
    """No-VLM drag estimator. START from piece blob; END cycles ranked
    gap candidates across retries of the SAME panel (hash-tracked)."""
    import hashlib as _hl

    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        log("CV fallback needs cv2/numpy")
        return None
    img = _cv2.imdecode(_np.frombuffer(raw_png, _np.uint8), _cv2.IMREAD_COLOR)
    if img is None:
        log("CV fallback: undecodable panel")
        return None
    H, W = img.shape[:2]
    gray = _cv2.cvtColor(img, _cv2.COLOR_BGR2GRAY)
    gb = _cv2.GaussianBlur(gray, (5, 5), 0)
    piece = _cv_piece(gb, W, H, color_img=img)
    if piece is None:
        log("CV fallback: no piece blob in right strip")
        return None
    sx, sy, pw, ph = piece
    log(f"CV fallback: piece at ({sx:.0f},{sy:.0f}) size={pw}x{ph}")
    cands = cv_gap_candidates(raw_png, piece)
    if not cands:
        log("CV fallback: no gap candidates")
        return None
    h = _hl.md5(raw_png).hexdigest()[:12]
    if _CV_STATE["hash"] == h:
        _CV_STATE["idx"] += 1
        log(f"CV fallback: same panel again — candidate #{_CV_STATE['idx']}")
    else:
        _CV_STATE["hash"], _CV_STATE["idx"] = h, 0
    ex, ey = cands[_CV_STATE["idx"] % len(cands)]
    log(f"CV fallback: END ({ex:.0f},{ey:.0f}) [{_CV_STATE['idx'] + 1}/{len(cands)}]")
    if abs(ex - sx) + abs(ey - sy) < 30:
        log("CV fallback: points coincide — rejecting")
        return None
    return (float(sx), float(sy)), (float(ex), float(ey))


def os_verified_drag(driver, start_vp, end_vp) -> bool:
    """PRIMARY drag: OS-level cursor via the proven GeeTest recipe.
    Foreground + probe-map viewport->physical, press at START, +15px
    micro-move, panel diff with cluster gate; the winning probe continues
    a diagonal ease drag with jitter + overshoot along travel, single
    release. Real OS input — the pipeline Selenium chains could not
    deliver (presses landed, piece never moved)."""
    import random as _r

    try:
        import cv2 as _cv2
        import numpy as _np
        import pyautogui
    except ImportError as _e:
        log(f"os drag unavailable ({_e})")
        return False
    try:
        from geetest_solve import foreground_browser, probe_map
    except ImportError as _e:
        log(f"os drag helpers unavailable ({_e})")
        return False

    def _grab_ok(base, hold):
        _m = _cv2.imdecode(_np.frombuffer(hold, _np.uint8), _cv2.IMREAD_GRAYSCALE)
        if _m is None:
            return 0.0, 100.0
        if _m.shape != base.shape:
            try:
                _m = _cv2.resize(
                    _m,
                    (base.shape[1], base.shape[0]),
                    interpolation=_cv2.INTER_AREA,
                )
            except Exception:
                return 0.0, 100.0
        _dm = (_cv2.absdiff(base, _m) > 25).astype("uint8")
        _mv = float(_dm.mean() * 100)
        _ys, _xs = (_dm > 0).nonzero()
        if not len(_xs):
            return 0.0, 0.0
        _ba = (
            (int(_xs.max()) - int(_xs.min()))
            * (int(_ys.max()) - int(_ys.min()))
            / max(_dm.size, 1)
            * 100
        )
        return _mv, _ba

    try:
        pyautogui.FAILSAFE = False
        if not foreground_browser(driver):
            log("os drag: cannot foreground browser")
            return False
        pm = probe_map(driver, guess_vp=start_vp)
        if pm is None:
            log("os drag: probe map failed")
            return False
        scale, ox, oy = pm

        def _P(v):
            return (v[0] * scale + ox, v[1] * scale + oy)

        _b0raw = _panel_crop_shot(driver)
        if _b0raw is None:
            log("os drag: no baseline shot")
            return False
        b0 = _cv2.imdecode(_np.frombuffer(_b0raw, _np.uint8), _cv2.IMREAD_GRAYSCALE)
        if b0 is None:
            log("os drag: undecodable baseline")
            return False
        _win = None
        for _ox, _oy in (
            (0, 0),
            (0, -12),
            (0, 12),
            (-12, 0),
            (12, 0),
            (-12, -12),
            (12, -12),
            (-12, 12),
            (12, 12),
        ):
            try:
                _px, _py = _P((start_vp[0] + _ox, start_vp[1] + _oy))
                pyautogui.moveTo(_px, _py, duration=0.12)
                time.sleep(_r.uniform(0.08, 0.15))
                pyautogui.mouseDown(button="left")
                time.sleep(0.07)
                pyautogui.moveTo(_px + 15, _py, duration=0.08)
                time.sleep(0.35)
                _hold = _panel_crop_shot(driver)
                try:
                    pyautogui.mouseUp(button="left")
                except Exception:
                    pass
                if _hold is None:
                    log(f"os probe ({_ox:+d},{_oy:+d}): no frame")
                    continue
                _mv, _ba = _grab_ok(b0, _hold)
                log(f"os probe ({_ox:+d},{_oy:+d}): {_mv:.2f}% bbox={_ba:.1f}%")
                if _ba > 12.0:
                    log(f"os probe ({_ox:+d},{_oy:+d}): spread, ignored")
                    continue
                if _mv >= 0.3:
                    _win = (_px, _py)
                    break
            except Exception as _e:
                log(f"os probe ({_ox:+d},{_oy:+d}) failed: {_e}")
                try:
                    pyautogui.mouseUp(button="left")
                except Exception:
                    pass
        if _win is None:
            log("os drag: NO GRAB on any probe")
            return False
        log(f"os drag: grab at ({_win[0]:.0f},{_win[1]:.0f}) — dragging")
        _ex, _ey = _P(end_vp)
        pyautogui.moveTo(_win[0], _win[1], duration=0.1)
        time.sleep(_r.uniform(0.08, 0.14))
        pyautogui.mouseDown(button="left")
        time.sleep(_r.uniform(0.05, 0.09))
        _n = 30
        for _i in range(1, _n + 1):
            _t = _i / _n
            _e = _t * _t * (3 - 2 * _t)
            pyautogui.moveTo(
                _win[0] + (_ex - _win[0]) * _e,
                _win[1] + (_ey - _win[1]) * _e + _r.uniform(-1.2, 1.2),
                duration=0.004,
            )
            time.sleep(_r.uniform(0.004, 0.016))
            if _i == int(_n * 0.45):
                time.sleep(_r.uniform(0.06, 0.14))
        _dx, _dy = _ex - _win[0], _ey - _win[1]
        _dd = (_dx * _dx + _dy * _dy) ** 0.5 or 1.0
        _ov = _r.uniform(1.5, 3.5)
        pyautogui.moveTo(_ex + _dx / _dd * _ov, _ey + _dy / _dd * _ov, duration=0.05)
        time.sleep(_r.uniform(0.06, 0.12))
        pyautogui.moveTo(_ex, _ey, duration=0.04)
        time.sleep(_r.uniform(0.08, 0.15))
        pyautogui.mouseUp(button="left")
        log("os drag: released once at END")
        return True
    except Exception as _e:
        log(f"os drag failed: {_e}")
        try:
            import pyautogui as _pg

            _pg.mouseUp(button="left")
        except Exception:
            pass
        return False


def solve_round(driver, gdriver) -> str:
    """One drag round. Returns solved|retry|error."""
    if gdriver is None:
        gdriver = _ensure_gdriver()
    from geetest_solve import cdp_calibrate, foreground_browser, os_drag, probe_map

    # Fresh puzzles after a miss take 5-20s to render (15s was aborting
    # live rounds that just needed patience). Wait up to 45s.
    t0 = time.time()
    _dbg_n = 0
    while time.time() - t0 < 45.0:
        if token_present(driver):
            return "solved"
        if _panel_present(driver):
            break
        _dbg_n += 1
        if _dbg_n == 3 or (_dbg_n > 3 and _dbg_n % 15 == 0):
            # One-time DOM census while waiting: what iframes exist?
            try:
                driver.switch_to.default_content()
                _frs = []
                for _fr in driver.find_elements("tag name", "iframe"):
                    try:
                        _sr = (_fr.get_attribute("src") or "")[:50]
                        _r = driver.execute_script(
                            "var b=arguments[0].getBoundingClientRect();"
                            "var cs=getComputedStyle(arguments[0]);"
                            "return {x:Math.round(b.x),y:Math.round(b.y),"
                            "w:Math.round(b.width),h:Math.round(b.height),"
                            "op:arguments[0].offsetParent!==null,"
                            "d:cs.display,v:cs.visibility,o:cs.opacity};",
                            _fr,
                        )
                        _frs.append(
                            f"{_sr}|{_r['w']}x{_r['h']}@{_r['x']},{_r['y']}"
                            f"|op={_r['op']},{_r['d']},{_r['v']},{_r['o']}"
                        )
                    except Exception:
                        pass
                log(f"wait census: {len(_frs)} iframes: {_frs[:6]}")
            except Exception as _e:
                log(f"wait census failed: {_e}")
        time.sleep(1.0)
    if not _panel_present(driver) and not token_present(driver):
        log("no challenge panel after wait — aborting round")
        return "error"
    # FAMILY ROUTER: hCaptcha rotates grid/drag/count/point challenges.
    # Only drag-family prompts belong here; anything else goes back so
    # the caller can route it (e.g. to the image-grid solver).
    try:
        driver.switch_to.default_content()
        fam = ""
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    t = (
                        driver.execute_script(
                            "return document.body?document.body.innerText:'';"
                        )
                        or ""
                    ).lower()
                    global _LAST_Q
                    _LAST_Q = t
                    if any(
                        k in t
                        for k in (
                            "drag",
                            "slide",
                            "spiral",
                            "puzzle",
                            "piece",
                            "gap",
                            "block",
                            "tower",
                            "place",
                            "stack",
                            "complet",
                            "jigsaw",
                            "missing",
                        )
                    ):
                        fam = "drag"
                        break
                    if any(
                        k in t
                        for k in (
                            "select",
                            "click each",
                            "click all",
                            "contain",
                            "how many",
                            "click on",
                        )
                    ):
                        fam = "other:" + t[:80].replace("\n", " ")
                        break
                finally:
                    driver.switch_to.default_content()
            except Exception:
                continue
        log(f"challenge family: {fam or 'unknown'}")
        _q = globals().get("_LAST_Q", "")
        _routed_non_drag = False  # set before any solve_* call so the
        # except below returns retry instead of falling into drag-CV.
        if any(
            k in _q.lower() for k in ("how many", "counts shown", "based on the count")
        ):
            log("counting family — routing to counting solver")
            _routed_non_drag = True
            if gdriver is None:
                log("counting needs vision — local-only, skipping puzzle")
                _click_skip(driver)
                return "retry"
            return solve_counting_round(driver, gdriver, _q)
        # "Identify the TWO characters" with cartoon figures is a POINT/GRID
        # task (click the figures), NOT a text-typing task — Gemini itself
        # answered with figure NAMES (Lion, Redpanda), the panel has no
        # text input, and figures are canvas-painted (no DOM tiles).
        # Route to canvas-point solver (screenshot + Gemini points + CDP).
        # NOTE: checked BEFORE the text rules — "click on the character"
        # contains "character" but wants clicks, not typing.
        _ql = _q.lower()
        if (
            "identif" in _ql
            and any(k in _ql for k in ("character", "figure", "animal", "cartoon"))
        ) or ("click" in _ql and "character" in _ql):
            log("identify/click-figures family — routing to canvas-point solver")
            _routed_non_drag = True
            if gdriver is None:
                log("click-task needs vision — local-only, skipping puzzle")
                _click_skip(driver)
                return "retry"
            return solve_canvas_point_round(driver, gdriver, _q)
        if any(
            k in _q.lower()
            for k in (
                "character",
                "letters",
                "hidden behind",
                "type the",
                "enter the",
                "distorted",
            )
        ):
            log("text family — routing to text (RapidOCR) solver")
            return solve_text_round(driver, gdriver, _q)
        if fam.startswith("other:"):
            log("grid family — routing to grid solver")
            _routed_non_drag = True
            if gdriver is None:
                log("grid needs vision — local-only, skipping puzzle")
                _click_skip(driver)
                return "retry"
            return solve_grid_round(driver, gdriver, _q)
        # DOM fallback: task images present but no keyword matched (novel
        # phrasing like "find all things that can go inside..."). The grid
        # solver reads the question itself — route by structure, not words.
        from selenium.webdriver.common.by import By

        try:
            driver.switch_to.default_content()
            for fr in driver.find_elements("tag name", "iframe"):
                try:
                    if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                        continue
                    driver.switch_to.frame(fr)
                    try:
                        imgs = driver.find_elements(
                            By.CSS_SELECTOR,
                            ".task-image, img.task-image, "
                            "[role=option], .task-option, .choice, "
                            ".answer-option, div.task",
                        )
                        vis = [e for e in imgs if e.is_displayed()]
                        log(f"grid-structure candidates: {len(vis)}")
                        if len(vis) >= 4:
                            try:
                                _qt = (
                                    driver.execute_script(
                                        "return document.body?document.body."
                                        "innerText:'';"
                                    )
                                    or ""
                                )
                            except Exception:
                                _qt = ""
                            try:
                                driver.switch_to.default_content()
                            except Exception:
                                pass
                            log(f"grid by structure ({len(vis)} tiles) — routing")
                            _routed_non_drag = True
                            if gdriver is None:
                                log("grid needs vision — local-only, skipping")
                                _click_skip(driver)
                                return "retry"
                            return solve_grid_round(driver, gdriver, _qt)
                    finally:
                        try:
                            driver.switch_to.default_content()
                        except Exception:
                            pass
                except Exception:
                    continue
        except Exception as _e:
            log(f"grid-structure scan failed: {_e}")
        if not fam:
            # Diagnostic: what IS on screen? (ascii-safe for unicode art)
            try:
                driver.switch_to.default_content()
                for fr in driver.find_elements("tag name", "iframe"):
                    try:
                        if "hcaptcha" not in (fr.get_attribute("src") or "").lower():
                            continue
                        driver.switch_to.frame(fr)
                        try:
                            t = (
                                driver.execute_script(
                                    "return document.body?document.body.innerText:'';"
                                )
                                or ""
                            )
                            log(
                                "frame text: "
                                + t.encode("ascii", "replace").decode()[:220]
                            )
                        finally:
                            driver.switch_to.default_content()
                    except Exception:
                        continue
                driver.save_screenshot("captcha_debug/hcap_unknown.png")
            except Exception as _e:
                log(f"unknown-state dump failed: {_e}")
        if fam != "drag":
            return "not-drag"
    except Exception as e:
        log(f"family router failed: {e}")
        if locals().get("_routed_non_drag"):
            # A vision solver crashed mid-round (e.g. gdriver None in
            # local-only mode) — must NOT fall through to drag-CV on a
            # click/type puzzle. Burned round, fresh puzzle next.
            return "retry"
    # Pin scroll BEFORE geometry: ActionChains move_to_element auto-scrolls,
    # which warped viewport mapping mid-probe (collapsed crop rects).
    try:
        driver.switch_to.default_content()
        driver.execute_script("window.scrollTo(0,0);")
        time.sleep(0.4)
    except Exception:
        pass
    png, rect = _shot_bframe_panel(driver)
    if png is None or not rect:
        log("no challenge panel — aborting round")
        return "error"
    raw_panel_png = png  # pristine copy: movement diff MUST use this,
    # never the gridded variant below (grid lines alone read as ~6% moved!)
    # GRID OVERLAY (proven on sliders): numbered gridlines turn VLM
    # estimation (±15px) into grid READING (±3px).
    try:
        import cv2 as _cv2
        import numpy as _np

        _gi = _cv2.imdecode(_np.frombuffer(png, _np.uint8), _cv2.IMREAD_COLOR)
        if _gi is not None:
            _gh, _gw = _gi.shape[:2]
            for _x in range(0, _gw + 1, 20):
                _cv2.line(_gi, (_x, 0), (_x, _gh), (255, 255, 255), 1)
                _cv2.putText(
                    _gi,
                    str(_x),
                    (_x + 2, 14),
                    _cv2.FONT_HERSHEY_SIMPLEX,
                    0.4,
                    (255, 255, 255),
                    1,
                )
            for _y in range(0, _gh + 1, 20):
                _cv2.line(_gi, (0, _y), (_gw, _y), (255, 255, 255), 1)
                _cv2.putText(
                    _gi,
                    str(_y),
                    (2, _y + 12),
                    _cv2.FONT_HERSHEY_SIMPLEX,
                    0.4,
                    (255, 255, 255),
                    1,
                )
            _ok, _buf = _cv2.imencode(".png", _gi)
            if _ok:
                png = bytes(_buf.tobytes())
                log("grid overlay applied to panel shot")
    except Exception as _e:
        log(f"grid overlay failed (raw shot still usable): {_e}")
    iw, ih = rect["iw"], rect["ih"]
    log(f"panel shot: {iw}x{ih}")
    # GEMINI CIRCUIT-BREAKER: 2 consecutive failures (or --no-gemini)
    # skips the VLM entirely — local CV runs the round alone. A dead
    # Gemini must never stall the solver again.
    _skip_gem = _NO_GEMINI or _GEMINI_DEAD["fails"] >= 2
    if _skip_gem:
        log(
            "Gemini skipped ("
            + (
                "--no-gemini"
                if _NO_GEMINI
                else "circuit-breaker: fails=%d" % _GEMINI_DEAD["fails"]
            )
            + ") — local CV only"
        )
        ans = None
    else:
        ans = ask_gemini_drag(gdriver, png, iw, ih)
        if ans is not None:
            _GEMINI_DEAD["fails"] = 0
            # AGREEMENT GATE for rescaled answers: a rescaled START must
            # corroborate the independent CV piece (within 80px) — else
            # the 1/1.55 factor misfired and CV runs the round instead.
            try:
                import cv2 as _cv2g
                import numpy as _npg

                _gi = _cv2g.imdecode(
                    _npg.frombuffer(raw_panel_png, _npg.uint8),
                    _cv2g.IMREAD_COLOR,
                )
                if _gi is not None:
                    _gb = _cv2g.GaussianBlur(
                        _cv2g.cvtColor(_gi, _cv2g.COLOR_BGR2GRAY), (5, 5), 0
                    )
                    _pc = _cv_piece(_gb, _gi.shape[1], _gi.shape[0], color_img=_gi)
                    if _pc is not None:
                        _dd = (
                            (_pc[0] - ans[0][0]) ** 2 + (_pc[1] - ans[0][1]) ** 2
                        ) ** 0.5
                        log(f"START cross-check: Gemini vs CV piece = {_dd:.0f}px")
                        if _dd > 80:
                            log("START conflict — trusting CV, dropping Gemini ans")
                            ans = None
                            _GEMINI_DEAD["fails"] += 1
            except Exception as _e:
                log(f"START cross-check failed ({_e}) — keeping Gemini ans")
        else:
            _GEMINI_DEAD["fails"] += 1
            log(f"Gemini miss count: {_GEMINI_DEAD['fails']}/2")
    if ans is None:
        # LOCAL CV FALLBACK (no VLM needed). Tower/block family: loose
        # piece sits isolated on the right, gap is the notch-bay on the
        # left. Pure OpenCV, runs offline on the pristine shot.
        log("Trying local CV fallback (no VLM)")
        try:
            ans = cv_drag_estimate(raw_panel_png)
        except Exception as _e:
            log(f"CV fallback crashed: {_e}")
            ans = None
        if ans is not None:
            log(f"CV fallback drag: START {ans[0]} -> END {ans[1]}")
    if ans is None:
        return "retry"
    (sx, sy), (ex, ey) = ans
    # HOVER-SCAN: find what actually responds to the cursor. Sweep the
    # panel; regions whose pixels change on hover (grab cursor, highlight)
    # are alive. If Gemini's START sits far from every responsive spot,
    # override it with the nearest one.
    try:
        _spots = _hover_responsive_spots(driver, rect, raw_panel_png)
        if _spots:
            import math as _mm

            _sva = (
                rect["x"] + sx / (iw / max(rect["w"], 1)),
                rect["y"] + sy / (iw / max(rect["w"], 1)),
            )
            _best = min(
                _spots,
                key=lambda p: _mm.hypot(p[0] - _sva[0], p[1] - _sva[1]),
            )
            _bd = _mm.hypot(_best[0] - _sva[0], _best[1] - _sva[1])
            log(f"hover spots: {len(_spots)}, nearest to START: {_bd:.0f}px")
            if _bd > 60:
                # Re-express override back in image px for the mapping below.
                _dsf0 = iw / max(rect["w"], 1)
                sx = (_best[0] - rect["x"]) * _dsf0
                sy = (_best[1] - rect["y"]) * _dsf0
                log(f"START overridden by hover spot -> ({sx:.0f},{sy:.0f})")
    except Exception as _e:
        log(f"hover-scan failed: {_e}")
    _skey = (round(sx), round(sy), round(ex), round(ey))
    if _SWEEP["last"] == _skey:
        _SWEEP["n"] += 1
    else:
        _SWEEP["last"], _SWEEP["n"] = _skey, 0
    _off = _SWEEP_LADDER[_SWEEP["n"] % len(_SWEEP_LADDER)]
    if _off:
        _dx, _dy = ex - sx, ey - sy
        _dd = (_dx * _dx + _dy * _dy) ** 0.5 or 1.0
        ex = sx + _dx * (_dd + _off) / _dd
        ey = sy + _dy * (_dd + _off) / _dd
        log(f"sweep step {_SWEEP['n']}: offset {_off:+d}px along drag")
    dsf = iw / max(rect["w"], 1)
    try:
        _geo = driver.execute_script(
            "return {sx: window.screenX||window.screenLeft||0, "
            "sy: window.screenY||window.screenTop||0, "
            "ow: window.outerWidth||0, oh: window.outerHeight||0, "
            "iw: window.innerWidth||0, ih: window.innerHeight||0, "
            "dpr: window.devicePixelRatio||0};"
        )
        log(f"window geo: {_geo}")
    except Exception as _e:
        log(f"window geo failed: {_e}")
    start_vp = (rect["x"] + sx / dsf, rect["y"] + sy / dsf)
    end_vp = (rect["x"] + ex / dsf, rect["y"] + ey / dsf)
    dist = ((end_vp[0] - start_vp[0]) ** 2 + (end_vp[1] - start_vp[1]) ** 2) ** 0.5
    log(
        f"drag vp: ({start_vp[0]:.0f},{start_vp[1]:.0f}) -> "
        f"({end_vp[0]:.0f},{end_vp[1]:.0f}) = {dist:.0f}px"
    )
    if not (10 < dist < 600):
        log("implausible drag — aborting round")
        return "retry"
    # On-screen sanity: mapped points must sit inside the viewport
    # (catches stale/offscreen rects before any mouse moves).
    try:
        _vw = float(driver.execute_script("return window.innerWidth;") or 0)
        _vh = float(driver.execute_script("return window.innerHeight;") or 0)
    except Exception:
        _vw, _vh = 0, 0
    for _pt in (start_vp, end_vp):
        if not (-50 <= _pt[0] <= _vw + 50 and -50 <= _pt[1] <= _vh + 50):
            log(f"drag point {_pt} outside {_vw}x{_vh} viewport — aborting round")
            return "retry"

    # PRIMARY: OS-level drag (proven GeeTest recipe — real cursor, probe
    # calibrated). Selenium chains pressed without effect on this widget
    # (piece never moved); CDP dispatch is dead here too. Chains/CDP stay
    # as fallbacks only.
    class _SkipCDP(Exception):
        pass

    import random as _r2

    _os_ok = False
    try:
        _os_ok = bool(os_verified_drag(driver, start_vp, end_vp))
        if _os_ok:
            log("os drag delivered — skipping chains/CDP")
            raise _SkipCDP()
    except _SkipCDP:
        pass
    except Exception as _e:
        log(f"os drag path failed ({_e}) — chains next")
    _ac_ok = False
    try:
        if _os_ok:
            raise _SkipCDP()
        _ac_ok = bool(servo_action_drag(driver, start_vp, end_vp))
        if _ac_ok:
            log("servo drag delivered — skipping CDP block")
            raise _SkipCDP()
    except _SkipCDP:
        pass
    except Exception as _e:
        log(f"servo path failed ({_e}) — CDP fallback next")
    # CDP drag (browser-input pipeline fallback).
    try:
        if _ac_ok or _os_ok:
            raise _SkipCDP()
        _cdp = driver.execute_cdp_cmd
        _cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": int(round(start_vp[0])),
                "y": int(round(start_vp[1])),
            },
        )
        time.sleep(_r2.uniform(0.1, 0.2))
        _cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mousePressed",
                "x": int(round(start_vp[0])),
                "y": int(round(start_vp[1])),
                "button": "left",
                "clickCount": 1,
            },
        )
        time.sleep(_r2.uniform(0.05, 0.1))
        _n = 30
        for _i in range(1, _n + 1):
            _t = _i / _n
            _e = _t * _t * (3 - 2 * _t)
            _mx = start_vp[0] + (end_vp[0] - start_vp[0]) * _e
            _my = start_vp[1] + (end_vp[1] - start_vp[1]) * _e
            _cdp(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseMoved",
                    "x": int(round(_mx)),
                    "y": int(round(_my + _r2.uniform(-1.2, 1.2))),
                },
            )
            time.sleep(_r2.uniform(0.006, 0.018))
            if _i == int(_n * 0.45):
                time.sleep(_r2.uniform(0.06, 0.14))
        _over = _r2.uniform(1.5, 3.5) * (1 if end_vp[0] >= start_vp[0] else -1)
        _cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": int(round(end_vp[0] + _over)),
                "y": int(round(end_vp[1])),
            },
        )
        time.sleep(_r2.uniform(0.06, 0.12))
        _cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseMoved",
                "x": int(round(end_vp[0])),
                "y": int(round(end_vp[1])),
            },
        )
        time.sleep(_r2.uniform(0.05, 0.1))
        _cdp(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": int(round(end_vp[0])),
                "y": int(round(end_vp[1])),
                "button": "left",
                "clickCount": 1,
            },
        )
        log("cdp drag done (press-hold-release, overshoot corrected)")
    except _SkipCDP:
        pass
    except Exception as e:
        log(f"cdp drag failed: {e}")
        return "error"
    time.sleep(2.5)
    # Movement check: did ANYTHING actually move? Diff panel shots.
    # Static pixels after a drag = the grab missed (empty air).
    try:
        import cv2 as _cv2m
        import numpy as _npm

        _a = _cv2m.imdecode(
            _npm.frombuffer(raw_panel_png, _npm.uint8), _cv2m.IMREAD_GRAYSCALE
        )
        _now, _now_rect = _shot_bframe_panel(driver)
        if _now is None:
            log("post-drag: panel GONE (closed/changed after attempt)")
            try:
                driver.save_screenshot("captcha_debug/hcap_afterdrag.png")
            except Exception:
                pass
        if _a is not None and _now is not None:
            _b = _cv2m.imdecode(
                _npm.frombuffer(_now, _npm.uint8), _cv2m.IMREAD_GRAYSCALE
            )
            if _b is not None and _a.shape == _b.shape:
                _dm = (_cv2m.absdiff(_a, _b) > 25).astype("uint8")
                _d = float(_dm.mean() * 100)
                _ys, _xs = (_dm > 0).nonzero()
                if len(_xs):
                    log(
                        f"panel pixels changed by drag: {_d:.2f}% "
                        f"bbox x[{int(_xs.min())}-{int(_xs.max())}] "
                        f"y[{int(_ys.min())}-{int(_ys.max())}] "
                        f"({'MOVED' if _d > 0.5 else 'STATIC'})"
                    )
                else:
                    log("panel pixels changed by drag: 0.00% (STATIC)")
    except Exception as _e:
        log(f"movement check failed: {_e}")
    if token_present(driver):
        log("SOLVED! (P1_ token present)")
        return "solved"
    # Settle: hCaptcha verifies drops server-side (animation + round-trip
    # run 3-8s). An immediate check misses a slow ACCEPT — wait and look
    # again before burning the round as a retry.
    try:
        time.sleep(6.0)
        if token_present(driver):
            log("SOLVED! (P1_ token present after settle)")
            return "solved"
        _re, _ = _shot_bframe_panel(driver)
        log(f"post-settle: panel {'back' if _re is not None else 'still gone'}")
    except Exception as _e:
        log(f"settle check failed: {_e}")
    log("no token — will retry")
    return "retry"


def servo_action_drag(driver, start_vp, end_vp, gap_hint_vp=None) -> bool:
    """Closed-loop drag with canvas-readback verification (NO release until
    aligned). Stages, all in ONE press-hold-release gesture:
      1. Baseline readback (piece at home).
      2. Press at start, micro-move +15px x, HOLD (no release!).
      3. Readback + diff vs baseline -> piece mask/centroid. Empty diff =
         grab missed -> release immediately (cheap burn, loud log).
      4. Recompute END from the measured piece (travel = measured home to
         gap; optional gap_hint cross-check logged, not trusted blindly).
      5. Continue the SAME drag to END, settle, release once.
    Returns True when a verified grab completed a full drag."""
    import random as _r
    import time as _t

    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.by import By

    try:
        import cv2 as _cv2
        import numpy as _np
    except ImportError:
        log("servo needs cv2/numpy — blind fallback")
        return action_drag(driver, start_vp[0], start_vp[1], end_vp[0], end_vp[1])
    try:
        driver.switch_to.default_content()
        body = driver.find_element(By.TAG_NAME, "body")
        rb0, _, _ = canvas_readback(driver)
        if rb0 is None:
            log("servo: no baseline readback — blind fallback")
            return action_drag(driver, start_vp[0], start_vp[1], end_vp[0], end_vp[1])
        # NOTE: grab frames come from _shot_bframe_panel (DOM pixels), NOT
        # the canvas readback — this canvas only repaints on drop, so a
        # canvas diff can NEVER verify a hold (the permanent 0.00% miss).
        # Dual baselines: cropped panel AND full page. Probe frames must
        # be diffed like-for-like — a full-page-vs-crop diff reads 71%
        # (the false grab that masked the real miss).
        _panel0 = _panel_crop_shot(driver)
        if _panel0 is None:
            log("servo: no baseline crop shot — blind fallback")
            return action_drag(driver, start_vp[0], start_vp[1], end_vp[0], end_vp[1])
        b0 = _cv2.imdecode(_np.frombuffer(_panel0, _np.uint8), _cv2.IMREAD_GRAYSCALE)
        try:
            _full0 = driver.get_screenshot_as_png()
            _bfull = _cv2.imdecode(
                _np.frombuffer(_full0, _np.uint8), _cv2.IMREAD_GRAYSCALE
            )
        except Exception:
            _bfull = None
        if b0 is None:
            log("servo: undecodable baseline — blind fallback")
            return action_drag(driver, start_vp[0], start_vp[1], end_vp[0], end_vp[1])
        _ax, _ay = _vp_anchor(driver, body)
        log(f"servo anchor: body offset ({_ax:.0f},{_ay:.0f})")
        # MULTI-PROBE: thin arc hotspots miss single presses (0.08%).
        # Positioning via move_to_element_with_offset (trusted pipeline —
        # a bare click_and_hold fires at the chain's own pointer, i.e.
        # (0,0), which is why NOTHING ever grabbed). Scroll is pinned at
        # round start so geometry can't warp mid-probe. First offset that
        # moves panel pixels wins and becomes the drag origin.
        _winner, _best_move = None, 0.0
        for _ox, _oy in (
            (0, 0),
            (0, -12),
            (0, 12),
            (-12, 0),
            (12, 0),
            (-12, -12),
            (12, -12),
            (-12, 12),
            (12, 12),
        ):
            try:
                _px, _py = start_vp[0] + _ox, start_vp[1] + _oy
                _pa = ActionChains(driver, duration=200)
                _pa.move_to_element_with_offset(
                    body, int(round(_px - _ax)), int(round(_py - _ay))
                )
                _pa.pause(_r.uniform(0.08, 0.15))
                _pa.click_and_hold()
                _pa.pause(0.05)
                _pa.move_by_offset(15, 0)
                _pa.pause(0.12)
                _pa.perform()
                time.sleep(0.35)
                _ph = _panel_crop_shot(driver)
                try:
                    ActionChains(driver, duration=100).release().perform()
                except Exception:
                    pass
                if _ph is None:
                    log(f"servo probe ({_ox:+d},{_oy:+d}): no frame")
                    continue
                _m1 = _cv2.imdecode(
                    _np.frombuffer(_ph, _np.uint8), _cv2.IMREAD_GRAYSCALE
                )
                if _m1 is None:
                    log(f"servo probe ({_ox:+d},{_oy:+d}): undecodable")
                    continue
                # Like-for-like: crop-vs-crop when shapes allow,
                # else full-vs-full. NEVER cross-compare (false 71%).
                if _m1.shape == b0.shape:
                    _base = b0
                elif _bfull is not None:
                    try:
                        _full1 = driver.get_screenshot_as_png()
                        _m1 = _cv2.imdecode(
                            _np.frombuffer(_full1, _np.uint8),
                            _cv2.IMREAD_GRAYSCALE,
                        )
                        if _m1 is None or _m1.shape != _bfull.shape:
                            log(f"servo probe ({_ox:+d},{_oy:+d}): frame unstable")
                            continue
                    except Exception:
                        log(f"servo probe ({_ox:+d},{_oy:+d}): full shot failed")
                        continue
                    _base = _bfull
                else:
                    log(f"servo probe ({_ox:+d},{_oy:+d}): incomparable frames")
                    continue
                _dm = (_cv2.absdiff(_base, _m1) > 25).astype("uint8")
                _mv = float(_dm.mean() * 100)
                _cys, _cxs = (_dm > 0).nonzero()
                if len(_cxs):
                    _bx0, _bx1 = int(_cxs.min()), int(_cxs.max())
                    _by0, _by1 = int(_cys.min()), int(_cys.max())
                    _barea = (_bx1 - _bx0) * (_by1 - _by0) / max(_dm.size, 1) * 100
                else:
                    _bx0 = _bx1 = _by0 = _by1 = 0
                    _barea = 0.0
                log(
                    f"servo probe ({_ox:+d},{_oy:+d}): {_mv:.2f}% moved "
                    f"bbox={_barea:.1f}%"
                )
                # CLUSTER GATE: a real grab moves a COMPACT blob (the
                # piece). Whole-panel flicker (hover redraws) spreads —
                # the 16% false grabs had panel-wide bboxes. Reject them.
                if _barea > 12.0:
                    log(f"servo probe ({_ox:+d},{_oy:+d}): spread flicker, ignored")
                    continue
                if _mv > _best_move:
                    _best_move, _winner = _mv, (_px, _py)
                if _mv >= 0.3:
                    break
            except Exception as _e:
                log(f"servo probe ({_ox:+d},{_oy:+d}) failed: {_e}")
                try:
                    ActionChains(driver, duration=100).release().perform()
                except Exception:
                    pass
        if _winner is None or _best_move < 0.3:
            log("servo: NO GRAB on any probe — blind fallback drag")
            return action_drag(driver, start_vp[0], start_vp[1], end_vp[0], end_vp[1])
        log(
            f"servo: grab at ({_winner[0]:.0f},{_winner[1]:.0f}) "
            f"({_best_move:.2f}%) — dragging"
        )
        # Fresh press at the WINNING probe, then the full drag in one
        # gesture: press, stepped ease moves, overshoot, release once.
        acts2 = ActionChains(driver, duration=250)
        acts2.move_to_element_with_offset(
            body, int(round(_winner[0] - _ax)), int(round(_winner[1] - _ay))
        )
        acts2.pause(_r.uniform(0.1, 0.2))
        acts2.click_and_hold()
        acts2.pause(_r.uniform(0.05, 0.1))
        steps = 24
        kx, ky = 0.0, 0.0
        tx = end_vp[0] - _winner[0]
        ty = end_vp[1] - _winner[1]
        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * (3 - 2 * t)
            nx = kx + (tx - kx) * e + _r.uniform(-1.0, 1.0)
            ny = ky + (ty - ky) * e + _r.uniform(-1.0, 1.0)
            acts2.move_by_offset(int(round(nx - kx)), int(round(ny - ky)))
            kx, ky = nx, ny
            acts2.pause(_r.uniform(0.008, 0.02))
        _ov = _r.uniform(1.5, 3.5) * (1 if tx >= kx else -1)
        acts2.move_by_offset(int(round(_ov)), 0)
        acts2.pause(_r.uniform(0.06, 0.12))
        acts2.move_by_offset(int(round(-_ov)), 0)
        acts2.pause(_r.uniform(0.05, 0.1))
        acts2.release()
        acts2.perform()
        log("servo: full drag completed from VERIFIED grab — released once")
        return True
    except Exception as e:
        log(f"servo failed: {e}")
        try:
            import selenium.webdriver.common.action_chains as _acmod

            _acmod.ActionChains(driver, duration=100).release().perform()
        except Exception:
            pass
        return False


def _vp_anchor(driver, body):
    """Viewport offset of <body> top-left (0,0 when unscrolled; negative
    when the page is scrolled). ActionChains element offsets are
    element-relative, NOT viewport-relative — pressing at raw viewport
    coords on a scrolled page lands in the wrong place (the 0.00%-grab
    live miss). Returns (bx, by) to subtract from viewport targets."""
    try:
        r = driver.execute_script(
            "var b=arguments[0].getBoundingClientRect();return {x:b.x,y:b.y};",
            body,
        )
        return float(r.get("x") or 0), float(r.get("y") or 0)
    except Exception:
        return 0.0, 0.0


def action_drag(driver, x1, y1, x2, y2) -> bool:
    """Selenium Actions API drag (webdriver trusted-input pipeline —
    separate machinery from CDP dispatch; works where CDP is ignored).
    Coordinates are viewport px. One press, stepped moves, one release."""
    import random as _r

    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.by import By

    try:
        driver.switch_to.default_content()
        body = driver.find_element(By.TAG_NAME, "body")
        _ax, _ay = _vp_anchor(driver, body)
        log(f"drag anchor: body offset ({_ax:.0f},{_ay:.0f})")
        acts = ActionChains(driver, duration=250)
        acts.move_to_element_with_offset(
            body, int(round(x1 - _ax)), int(round(y1 - _ay))
        )
        acts.pause(_r.uniform(0.1, 0.2))
        acts.click_and_hold()
        acts.pause(_r.uniform(0.05, 0.1))
        steps, px, py = 28, float(x1), float(y1)
        for i in range(1, steps + 1):
            t = i / steps
            e = t * t * (3 - 2 * t)
            nx = x1 + (x2 - x1) * e + _r.uniform(-1.0, 1.0)
            ny = y1 + (y2 - y1) * e + _r.uniform(-1.0, 1.0)
            acts.move_by_offset(int(round(nx - px)), int(round(ny - py)))
            px, py = nx, ny
            acts.pause(_r.uniform(0.008, 0.02))
            if i == int(steps * 0.45):
                acts.pause(_r.uniform(0.06, 0.14))
        # overshoot + correct (human signature)
        _ov = int(round(_r.uniform(1.5, 3.5))) * (1 if x2 >= x1 else -1)
        acts.move_by_offset(_ov, 0)
        acts.pause(_r.uniform(0.06, 0.12))
        acts.move_by_offset(-_ov, 0)
        acts.pause(_r.uniform(0.05, 0.1))
        acts.release()
        acts.perform()
        log("actionchains drag done (single gesture)")
        return True
    except Exception as e:
        log(f"actionchains drag failed: {e}")
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Standalone hCaptcha drag solver")
    ap.add_argument("--url", default="https://accounts.hcaptcha.com/demo")
    ap.add_argument("--profile-dir", default="./hcaptcha_profile")
    ap.add_argument("--gemini-profile", default="")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--keep-open", action="store_true")
    ap.add_argument(
        "--no-gemini",
        action="store_true",
        help="local CV only: never launch or ask Gemini",
    )
    a = ap.parse_args()

    import image_captcha_solver as ics

    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    driver = ics.make_driver(0, a.profile_dir, drv_port=9515, win_pos=(0, 0))
    # STAGGERED launch: the Gemini browser opens LAZY on first vision ask
    # (see _ensure_gdriver), never up front — two simultaneous uc launches
    # starve challenge rendering.
    global _GEMINI_PROFILE, _NO_GEMINI
    _GEMINI_PROFILE = a.gemini_profile or ""
    _NO_GEMINI = bool(a.no_gemini)
    if _NO_GEMINI:
        log("local-only mode: Gemini disabled, CV fallback runs every round")
    gdriver = None
    try:
        driver.get(a.url)
        try:
            WebDriverWait(driver, 20).until(
                EC.presence_of_element_located((By.TAG_NAME, "iframe"))
            )
            log("demo loaded")
        except Exception:
            log("demo did not load — abort")
            return 1
        # click the hCaptcha checkbox
        driver.switch_to.default_content()
        clicked = False
        for fr in driver.find_elements(By.TAG_NAME, "iframe"):
            if "hcaptcha" not in (fr.get_attribute("src") or ""):
                continue
            try:
                driver.switch_to.frame(fr)
                cb = WebDriverWait(driver, 10).until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "#checkbox"))
                )
                cb.click()
                clicked = True
                log("checkbox clicked")
                break
            except Exception:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
        driver.switch_to.default_content()
        if not clicked:
            log("checkbox not clickable — abort")
            return 1
        time.sleep(4.0)
        if token_present(driver):
            log("SOLVED! (no challenge served)")
            return 0
        for rnd in range(1, a.rounds + 1):
            log(f"--- round {rnd}/{a.rounds} ---")
            res = solve_round(driver, gdriver)
            log(f"round {rnd}: {res}")
            if res == "solved":
                log("SOLVED!")
                return 0
            if res == "error":
                # Recovery, not abort: reload a fresh challenge (misses
                # can leave the widget panel-less for 45s+). Costs one
                # round, keeps the run alive.
                log("round errored — reloading fresh challenge")
                try:
                    driver.get(a.url)
                    try:
                        WebDriverWait(driver, 20).until(
                            EC.presence_of_element_located((By.TAG_NAME, "iframe"))
                        )
                    except Exception:
                        pass
                    driver.switch_to.default_content()
                    for fr in driver.find_elements(By.TAG_NAME, "iframe"):
                        if "hcaptcha" not in (fr.get_attribute("src") or ""):
                            continue
                        try:
                            driver.switch_to.frame(fr)
                            cb = WebDriverWait(driver, 10).until(
                                EC.element_to_be_clickable(
                                    (By.CSS_SELECTOR, "#checkbox")
                                )
                            )
                            cb.click()
                            log("checkbox re-clicked after reload")
                            break
                        except Exception:
                            try:
                                driver.switch_to.default_content()
                            except Exception:
                                pass
                    driver.switch_to.default_content()
                    time.sleep(4.0)
                    if token_present(driver):
                        log("SOLVED! (no challenge after reload)")
                        return 0
                except Exception as _e:
                    log(f"reload recovery failed: {_e}")
                    return 1
            time.sleep(2.0)
        log("rounds exhausted — not solved")
        return 1
    finally:
        if not a.keep_open:
            for _d in (driver, gdriver, _GDRIVER):
                try:
                    if _d is not None:
                        _d.quit()
                except Exception:
                    pass


if __name__ == "__main__":
    sys.exit(main())

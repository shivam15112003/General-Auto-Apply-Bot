#!/usr/bin/env python3
"""Standalone reCAPTCHA v2 IMAGE-challenge solver — free and local-first.

Flow (per public research + our proven patterns):
  checkbox -> challenge iframe -> instruction keyword -> screenshot grid ->
  split NxN tiles -> CLIP zero-shot classify each tile (transformers,
  openai/clip-vit-base-patch32, CPU) -> click matches (human delays) ->
  VERIFY -> dynamic-tile rounds loop -> strict verify (checkbox checked).

No paid APIs. No Playwright MCP needed. Selenium only.

Usage:
  python image_captcha_solver.py [--url URL] [--debug-port PORT]
                                 [--profile-dir DIR] [--rounds N] [--keep-open]
"""

from __future__ import annotations

import argparse
import base64
import io
import os
import re
import sys
import time

CLIP_ID = "openai/clip-vit-base-patch32"
_CLIP = {"model": None, "processor": None}
# Set from --vision in main(): "gemini" (labeled tiles + VLM), "clip"
# (local zero-shot), or "auto" (gemini first, CLIP fallback).
_VISION_MODE = "auto"


def log(msg: str) -> None:
    print(f"[imgcaptcha] {msg}", flush=True)


# ── browser setup ──────────────────────────────────────────────────────


def make_driver(
    debug_port: int, profile_dir: str, drv_port: int = 0, win_pos: tuple = (0, 0)
):
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    # Windows Application Control blocks freshly downloaded chromedriver
    # binaries (WinError 4551); pin a cached build that is still allowed.
    try:
        import chromedriver_pin

        _pinned = chromedriver_pin.resolve_working_chromedriver(log=log)
        _cd_service = chromedriver_pin.chrome_service(_pinned)
    except Exception:
        _pinned = None
        _cd_service = None

    if debug_port:
        try:
            opts = Options()
            opts.add_experimental_option("debuggerAddress", f"localhost:{debug_port}")
            d = webdriver.Chrome(options=opts, service=_cd_service)
            log(f"attached to Chrome on {debug_port}")
            return d
        except Exception as e:
            log(f"attach failed ({e}); launching fresh instead")
            debug_port = 0
    driver = None
    if not debug_port:
        os.makedirs(profile_dir, exist_ok=True)
        try:
            import undetected_chromedriver as uc

            o = uc.ChromeOptions()
            o.add_argument(f"--user-data-dir={os.path.abspath(profile_dir)}")
            o.add_argument("--no-first-run")
            # NOTE: no --window-size/position here on purpose. Forcing geometry
            # can leave the window minimized/offscreen, and hCaptcha only
            # expands its challenge panel when actually visible on screen
            # (IntersectionObserver-driven lazy render).
            if drv_port:
                driver = uc.Chrome(
                    options=o, port=drv_port, driver_executable_path=_pinned
                )
            else:
                driver = uc.Chrome(options=o, driver_executable_path=_pinned)
            log(f"uc.Chrome launched (undetected, drv_port={drv_port or 'auto'})")
        except Exception as e:
            log(f"uc launch failed ({e}), vanilla fallback")
            opts = Options()
            opts.add_argument(f"--user-data-dir={os.path.abspath(profile_dir)}")
            opts.add_argument("--no-first-run")
            driver = webdriver.Chrome(options=opts, service=_cd_service)
    if driver is None:
        raise RuntimeError("browser unavailable (attach + launch both failed)")
    try:
        driver.set_page_load_timeout(60)
    except Exception:
        pass
    try:
        # CRITICAL: bounds execute_script/find_element calls. Without this,
        # one wedged renderer hangs the whole run forever (page-load
        # timeout does NOT cover script execution) — the "hangs after
        # Gemini answers" failure mode.
        driver.set_script_timeout(20)
    except Exception:
        pass
    return driver


def switch_to_bframe(driver):
    """Return True after switching into the challenge (bframe) iframe."""
    driver.switch_to.default_content()
    for fr in driver.find_elements("tag name", "iframe"):
        try:
            src = (fr.get_attribute("src") or "").lower()
            ttl = (fr.get_attribute("title") or "").lower()
            if "recaptcha" in src and ("challenge" in ttl or "bframe" in src):
                if fr.is_displayed():
                    driver.switch_to.frame(fr)
                    return True
        except Exception:
            continue
    # fallback: any visible recaptcha iframe that is NOT the anchor
    for fr in driver.find_elements("tag name", "iframe"):
        try:
            src = (fr.get_attribute("src") or "").lower()
            if "recaptcha" in src and "anchor" not in src and fr.is_displayed():
                driver.switch_to.frame(fr)
                return True
        except Exception:
            continue
    driver.switch_to.default_content()
    return False


def anchor_checked(driver) -> bool:
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "recaptcha" in (fr.get_attribute("src") or "").lower():
                    driver.switch_to.frame(fr)
                    try:
                        el = driver.find_element("id", "recaptcha-anchor")
                        if (el.get_attribute("aria-checked") or "") == "true":
                            return True
                    finally:
                        driver.switch_to.default_content()
            except Exception:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
    except Exception:
        pass
    return False


# ── instruction keyword ────────────────────────────────────────────────


def keyword_variants(keyword: str) -> list:
    kw = keyword.strip().lower()
    kw = re.sub(r"^(a|an|the|all|any)\s+", "", kw)
    out = [kw]
    if kw.endswith("ies") and len(kw) > 4:
        out.append(kw[:-3] + "y")
    if kw.endswith("es") and len(kw) > 4:
        out.append(kw[:-2])
    if kw.endswith("s") and not kw.endswith("ss") and len(kw) > 3:
        out.append(kw[:-1])
    else:
        out.append(kw + "s")
    seen, uniq = set(), []
    for v in out:
        if v and v not in seen:
            seen.add(v)
            uniq.append(v)
    return uniq


def read_instruction(driver) -> tuple[str, str]:
    """Return (raw_text, keyword) from inside the bframe. Enters the frame
    itself (callers must not rely on ambient frame state)."""
    raw = ""
    try:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        entered = False
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                src = (fr.get_attribute("src") or "").lower()
                if "recaptcha" not in src or "anchor" in src:
                    continue
                driver.switch_to.frame(fr)
                entered = True
                break
            except Exception:
                continue
        if not entered:
            try:
                driver.switch_to.default_content()
            except Exception:
                pass
            return "", ""
        for sel in (
            ".rc-imageselect-desc-wrapper",
            ".rc-imageselect-desc-no-canonical",
            ".rc-imageselect-desc",
        ):
            try:
                el = driver.find_element("css selector", sel)
                raw = (el.text or "").strip()
                if raw:
                    break
            except Exception:
                continue
        raw = re.sub(r"\s+", " ", raw)
        m = re.search(r"(?:with|of|containing)\s+(.+?)\.?$", raw, re.I)
        kw = (m.group(1) if m else raw).strip().lower()
        kw = re.sub(r"^(the|a|an|all|any)\s+", "", kw).rstrip(".")
        log(f"instruction: {raw!r} -> keyword {kw!r}")
        return raw, kw
    except Exception as e:
        log(f"instruction read failed: {e}")
        return raw, ""


# ── CLIP zero-shot (local, free) ───────────────────────────────────────


def clip_singleton():
    if _CLIP["model"] is None:
        from transformers import CLIPModel, CLIPProcessor

        log(f"loading {CLIP_ID} (first run downloads ~350MB)...")
        _CLIP["model"] = CLIPModel.from_pretrained(CLIP_ID)
        _CLIP["processor"] = CLIPProcessor.from_pretrained(CLIP_ID)
        _CLIP["model"].eval()
        log("CLIP ready")
    return _CLIP["model"], _CLIP["processor"]


def classify_tiles(cells: list, keyword: str, thresh: float = 0.40) -> list:
    """Return indices (0-based) of cells matching keyword. Target must be
    argmax AND above threshold AND above best negative. Live data showed
    true positives scoring 0.48-0.55 while clear negatives sit <0.10, so
    the cut lives near 0.40 (was 0.55 — missed borderline positives and
    the challenge never advanced). Misses just cost another round."""
    import torch

    model, processor = clip_singleton()
    variants = keyword_variants(keyword)
    neg = ["a photo of something else", "empty background", "random unrelated objects"]
    texts = [f"a photo of {v}" for v in variants] + neg
    hits = []
    with torch.no_grad():
        for i, cell in enumerate(cells):
            inp = processor(text=texts, images=cell, return_tensors="pt", padding=True)
            probs = model(**inp).logits_per_image.softmax(dim=1)[0].tolist()
            tv = max(probs[: len(variants)])
            nv = max(probs[len(variants) :])
            is_top = int(max(range(len(probs)), key=lambda k: probs[k])) < len(variants)
            hit = is_top and tv > thresh and tv > nv
            log(
                f"tile {i}: target={tv:.2f} other={nv:.2f} -> "
                f"{'CLICK' if hit else 'skip'}"
            )
            if hit:
                hits.append(i)
    return hits


def split_cells(png: bytes, n: int, cols: int | None = None):
    from PIL import Image

    if cols is None:
        cols = n
    img = Image.open(io.BytesIO(png)).convert("RGB")
    w, h = img.size
    cells = []
    for r in range(n):
        for c_ in range(cols):
            cells.append(
                img.crop(
                    (
                        c_ * w // cols,
                        r * h // n,
                        (c_ + 1) * w // cols,
                        (r + 1) * h // n,
                    )
                )
            )
    return cells


def label_grid(png: bytes, n: int, cols: int | None = None) -> bytes:
    """Paint big tile numbers (1-based, row-major) onto the grid so a VLM
    can answer with numbers instead of coordinates."""
    import cv2
    import numpy as _np

    if cols is None:
        cols = n
    img = cv2.imdecode(_np.frombuffer(png, _np.uint8), cv2.IMREAD_COLOR)
    h, w = img.shape[:2]
    cw, chh = w // cols, h // n
    k = 1
    for r in range(n):
        for c_ in range(cols):
            x, y = c_ * cw + 6, r * chh + 30
            cv2.putText(
                img, str(k), (x, y), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (255, 255, 255), 4
            )
            cv2.putText(
                img, str(k), (x, y), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (20, 20, 20), 2
            )
            k += 1
    ok, buf = cv2.imencode(".png", img)
    out = bytes(buf.tobytes()) if ok else png
    try:
        with open("captcha_debug/grid_labeled.png", "wb") as f:
            f.write(out)
    except Exception:
        pass
    return out


GRID_PROMPT = (
    "Tile puzzle game. The image is a {rows}x{cols} grid, tiles numbered "
    "1-{m} left-to-right, top-to-bottom in big digits. First, confirm the "
    "grid with one line like SIZE 4x4 (rows x columns you actually see). "
    "Then reply with ONLY the numbers of tiles containing {kw}, "
    "comma-separated (example: 2,5,7). "
    "If no tile contains it, reply NONE."
)


def ask_gemini_tiles(
    driver,
    labeled_png: bytes,
    n: int,
    keyword: str,
    timeout: int = 150,
    gdriver=None,
    cols: int | None = None,
) -> list | None:
    """One Gemini-vision round over the labeled grid (proven paste machinery
    from gemini_visual_fallback). Returns 0-based tile indices, [] meaning
    none match, or None on failure. Leaves driver on the main window.
    Pass gdriver (a signed-in second browser) to run the vision round
    there while the challenge browser stays untouched."""
    import gemini_visual_fallback as gvf
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import WebDriverWait

    if gdriver is not None:
        # Dedicated signed-in vision browser: run the whole round there,
        # challenge browser stays exactly as it was.
        log("vision round on dedicated signed-in browser")
        driver = gdriver
    main = driver.current_window_handle
    path = os.path.abspath("captcha_debug/grid_labeled.png")
    try:
        with open(path, "wb") as f:
            f.write(labeled_png)
    except Exception as e:
        log(f"labeled grid staging failed: {e}")
        return None
    try:
        # WebDriver-level tab (no popup-blocker involvement, unlike JS
        # window.open which Chrome may silently block).
        driver.switch_to.new_window("tab")
        driver.get("https://gemini.google.com/app")
        WebDriverWait(driver, 30).until(
            lambda d: d.find_elements(
                By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
            )
        )
        try:
            composer = gvf.find_composer(driver)
            if composer is None:
                log("gemini composer not found")
                return None
            landed = gvf.paste_images_into_gemini(
                driver, composer, [__import__("pathlib").Path(path)]
            )
            log(f"grid paste: {landed}/1 landed")
            if not landed:
                return None
        except Exception as e:
            log(f"grid paste failed: {e}")
            return None
        # Upload-settle: wait for the attachment chip before typing.
        try:
            t_end = time.time() + 25.0
            stable, last_n = 0, -1
            while time.time() < t_end:
                try:
                    gvf.dismiss_consent_dialog(driver)
                except Exception:
                    pass
                try:
                    n_chip = gvf.count_attachment_chips(driver)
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
            box = driver.find_element(
                By.CSS_SELECTOR, 'div[contenteditable="true"],textarea'
            )
            box.click()
            time.sleep(0.4)
            _nc = cols if cols is not None else n
            box.send_keys(GRID_PROMPT.format(rows=n, cols=_nc, m=n * _nc, kw=keyword))
            time.sleep(2.5)
            try:
                driver.find_element(
                    By.CSS_SELECTOR, 'button[aria-label="Send message"]'
                ).click()
            except Exception:
                box.send_keys(Keys.ENTER)
            log("grid prompt sent, waiting...")
        except Exception as e:
            log(f"grid prompt send failed: {e}")
            return None
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(5.0)
            try:
                els = driver.find_elements(By.CSS_SELECTOR, "message-content")
                if not els:
                    continue
                txt = (els[-1].get_attribute("innerText") or "").strip()
                _nc = cols if cols is not None else n
                # Gemini self-reports grid size ("SIZE 4x4"): cross-check
                # with DOM measurement, and strip that line so its digits
                # never leak into the tile picks.
                _sm = re.search(r"SIZE\s*(\d)\s*x\s*(\d)", txt, re.I)
                if _sm:
                    _gr, _gc = int(_sm.group(1)), int(_sm.group(2))
                    if (_gr, _gc) == (n, _nc):
                        log(f"Gemini confirms grid size {_gr}x{_gc}")
                    else:
                        log(
                            f"SIZE MISMATCH: Gemini {_gr}x{_gc} vs DOM "
                            f"{n}x{_nc} — trusting DOM measurement"
                        )
                    txt = re.sub(r"SIZE\s*\d\s*x\s*\d", " ", txt, flags=re.I)
                nums = [int(v) for v in re.findall(r"\b(\d{1,2})\b", txt)]
                nums = [v for v in nums if 1 <= v <= n * _nc]
                if nums:
                    seen, uniq = set(), []
                    for v in nums:
                        if v not in seen:
                            seen.add(v)
                            uniq.append(v)
                    log(f"Gemini tiles (1-based): {uniq}")
                    return [v - 1 for v in uniq]
                if re.search(r"\bnone\b", txt, re.I):
                    log("Gemini: NONE match")
                    return []
            except Exception:
                pass
        log("Gemini tiles timeout")
        return None
    finally:
        try:
            driver.close()
        except Exception:
            pass
        try:
            driver.switch_to.window(main)
        except Exception:
            pass
        try:
            driver.switch_to.default_content()
        except Exception:
            pass


def grid_dims(driver) -> tuple:
    """Measure the true grid as (rows, cols) from the challenge table DOM.
    Falls back to tile-class sniffing, then (3, 3). Never assume square."""
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    try:
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "recaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    for tbl in driver.find_elements("css selector", "table"):
                        try:
                            rows = tbl.find_elements("css selector", "tr")
                            if not rows:
                                continue
                            counts = [
                                len(r.find_elements("css selector", "td, th"))
                                for r in rows
                            ]
                            counts = [c for c in counts if c > 0]
                            if counts and max(counts) > 1:
                                nr, nc = len(counts), max(counts)
                                log(f"grid measured from DOM table: {nr}x{nc}")
                                return (nr, nc)
                        except Exception:
                            continue
                finally:
                    try:
                        driver.switch_to.default_content()
                    except Exception:
                        pass
            except Exception:
                continue
    except Exception:
        pass
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    try:
        driver.find_element("css selector", "img.rc-image-tile-44")
        log("grid sniffed from tile class: 4x4")
        return (4, 4)
    except Exception:
        pass
    try:
        n33 = driver.find_elements("css selector", "img.rc-image-tile-33")
        if n33:
            log(f"grid sniffed from tile class: 3x3 ({len(n33)} imgs)")
            return (3, 3)
    except Exception:
        pass
    log("grid defaulting to 3x3")
    return (3, 3)


def grid_size(driver) -> int:
    return grid_dims(driver)[0]


# ── clicking ───────────────────────────────────────────────────────────


def click_cells(driver, n: int, idxs: list, cols: int | None = None) -> None:
    """Click tiles by COMPUTED centers (CDP trusted input), never by
    per-tile element rects — those lie (observed y=-9551 on valid tiles:
    stale layouts / scroll drift inside the widget). Grid rect + index
    math is stable; CDP needs no scrolling, no foreground."""
    import random as _r

    if cols is None:
        cols = n
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    gx, gy, gw, gh, ok = 0, 0, 0, 0, False
    try:
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "recaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    el = driver.find_element("css selector", ".rc-imageselect-target")
                    r = driver.execute_script(
                        "var b=arguments[0].getBoundingClientRect();"
                        "return {x:b.x,y:b.y,w:b.width,h:b.height};",
                        el,
                    )
                    gx, gy, gw, gh = (
                        float(r.get("x") or 0),
                        float(r.get("y") or 0),
                        float(r.get("w") or 0),
                        float(r.get("h") or 0),
                    )
                    if gw > 50 and gh > 50:
                        ok = True
                        break
                finally:
                    try:
                        driver.switch_to.default_content()
                    except Exception:
                        pass
            except Exception:
                continue
    except Exception as e:
        log(f"grid rect read failed: {e}")
    if not ok:
        log("no grid rect — cannot click by math, aborting clicks")
        return
    log(f"grid rect: ({gx:.0f},{gy:.0f}) {gw:.0f}x{gh:.0f}")
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    done = 0
    for i in sorted(set(idxs)):
        try:
            if not (0 <= i < n * cols):
                continue
            cx = gx + ((i % cols) + 0.5) * (gw / cols)
            cy = gy + ((i // cols) + 0.5) * (gh / n)
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": int(round(cx)), "y": int(round(cy))},
            )
            time.sleep(_r.uniform(0.2, 0.4))
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": int(round(cx)),
                    "y": int(round(cy)),
                    "button": "left",
                    "clickCount": 1,
                },
            )
            time.sleep(_r.uniform(0.05, 0.12))
            driver.execute_cdp_cmd(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": int(round(cx)),
                    "y": int(round(cy)),
                    "button": "left",
                    "clickCount": 1,
                },
            )
            # Human gap between tile taps (reads/compares, not machine-gun).
            time.sleep(_r.uniform(0.6, 1.1))
            done += 1
        except Exception as e:
            log(f"tile click {i} failed: {e}")
    log(f"clicked {done} tile(s)")
    # Post-click evidence shot (selected tiles show checkmarks) for review.
    try:
        _shot = driver.find_element(
            "css selector", ".rc-imageselect-target"
        ).screenshot_as_png
        import time as _t

        with open(f"captcha_debug/grid_clicked_{int(_t.time())}.png", "wb") as _f:
            _f.write(_shot)
    except Exception:
        pass


def press_verify_or_reload(driver, keyword: str) -> str:
    """Click VERIFY (or SKIP/RELOAD for unknown). Returns what was pressed.
    Enters the bframe itself (callers must not rely on ambient frames)."""
    import random as _r

    # Pause before verify like a person double-checking the selection.
    time.sleep(_r.uniform(1.0, 2.0))
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    for fr in driver.find_elements("tag name", "iframe"):
        try:
            if "recaptcha" not in (fr.get_attribute("src") or "").lower():
                continue
            driver.switch_to.frame(fr)
            try:
                for sel, name in (
                    ("#recaptcha-verify-button", "verify"),
                    ("#recaptcha-reload-button", "reload"),
                ):
                    try:
                        el = driver.find_element("css selector", sel)
                        if el.is_displayed():
                            if name == "reload":
                                continue  # prefer verify first
                            el.click()
                            log("pressed VERIFY")
                            return "verify"
                    except Exception:
                        continue
            finally:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
        except Exception:
            continue
    return "none"


def challenge_open(driver) -> bool:
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                src = (fr.get_attribute("src") or "").lower()
                ttl = (fr.get_attribute("title") or "").lower()
                if (
                    "recaptcha" in src
                    and ("challenge" in ttl or "bframe" in src)
                    and fr.is_displayed()
                ):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


# ── main flow ──────────────────────────────────────────────────────────


def _challenge_content_present(driver) -> bool:
    """Ground truth: the actual grid target rendered and visible inside a
    recaptcha frame (iframe displayed-ness alone lies — the bframe takes
    layout space even when no challenge is served)."""
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                if "recaptcha" not in (fr.get_attribute("src") or "").lower():
                    continue
                driver.switch_to.frame(fr)
                try:
                    el = driver.find_element("css selector", ".rc-imageselect-target")
                    if el.is_displayed():
                        return True
                except Exception:
                    pass
                finally:
                    driver.switch_to.default_content()
            except Exception:
                try:
                    driver.switch_to.default_content()
                except Exception:
                    pass
    except Exception:
        pass
    return False


def wait_for_challenge(driver, timeout: float = 45.0) -> str:
    """Poll until challenge content renders (or the anchor passes).
    Returns open|solved|timeout. Entering a round before the grid exists
    is the silent killer. Generous timeout: a second concurrent browser
    can starve rendering."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if anchor_checked(driver):
            return "solved"
        if _challenge_content_present(driver):
            return "open"
        time.sleep(1.0)
    # Timeout diagnostics: dump what the bframe actually holds so the
    # NEXT failure explains itself (empty? error text? still loading?).
    try:
        driver.switch_to.default_content()
        for fr in driver.find_elements("tag name", "iframe"):
            try:
                src = (fr.get_attribute("src") or "").lower()
                if "recaptcha" in src and "anchor" not in src:
                    driver.switch_to.frame(fr)
                    try:
                        txt = (
                            driver.execute_script(
                                "return document.body?document.body.innerText:'';"
                            )
                            or ""
                        )
                        log(f"bframe at timeout: {txt[:200]!r}")
                    finally:
                        driver.switch_to.default_content()
                    break
            except Exception:
                continue
    except Exception as e:
        log(f"timeout dump failed: {e}")
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    return "timeout"


def solve_round(driver, gdriver=None) -> str:
    """One classify-click-verify round. Returns solved|retry|error."""
    st = wait_for_challenge(driver, 20.0)
    if st == "solved":
        return "solved"
    if st != "open" or not switch_to_bframe(driver):
        # Missing panel ≠ broken: after a verify the widget may have
        # closed solved, be cooling down, or be reloading. Check anchor
        # first (solved!), then RE-CLICK the checkbox (a failed verify
        # often collapses back to checkbox state awaiting a fresh click),
        # then wait once more before giving up the round.
        try:
            if anchor_checked(driver):
                log("anchor checked with no panel — SOLVED")
                return "solved"
        except Exception:
            pass
        try:
            driver.switch_to.default_content()
            for fr in driver.find_elements("tag name", "iframe"):
                try:
                    if "anchor" not in (fr.get_attribute("src") or ""):
                        continue
                    driver.switch_to.frame(fr)
                    try:
                        cb = driver.find_element(
                            "css selector", ".recaptcha-checkbox-border"
                        )
                        if cb.is_displayed():
                            cb.click()
                            log("re-clicked checkbox for a fresh challenge")
                            break
                    finally:
                        try:
                            driver.switch_to.default_content()
                        except Exception:
                            pass
                except Exception:
                    continue
        except Exception as e:
            log(f"checkbox re-click failed: {e}")
        time.sleep(4.0)
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        if anchor_checked(driver):
            log("anchor checked after re-click — SOLVED")
            return "solved"
        if _challenge_content_present(driver):
            log("fresh challenge after re-click — continuing round")
            if switch_to_bframe(driver):
                pass
            else:
                return "retry"
        else:
            log("still no panel after re-click — will retry (not abort)")
            return "retry"
    rows, cols = grid_dims(driver)
    n = rows
    raw, keyword = "", ""
    for _try in range(5):
        raw, keyword = read_instruction(driver)
        if keyword:
            break
        time.sleep(2.0)
    if not keyword:
        log("no keyword after retries — aborting round")
        driver.switch_to.default_content()
        return "error"
    try:
        target = driver.find_element("css selector", ".rc-imageselect-target")
        png = target.screenshot_as_png
        with open("captcha_debug/grid.png", "wb") as f:
            f.write(png)
        try:
            import time as _t

            with open(f"captcha_debug/grid_{int(_t.time())}.png", "wb") as f:
                f.write(png)
        except Exception:
            pass
    except Exception as e:
        log(f"grid screenshot failed: {e}")
        driver.switch_to.default_content()
        return "error"

    def _decide(shot_png: bytes):
        """One classify pass over a fresh screenshot. Returns tile indices
        (may be empty). Gemini first (if enabled), else CLIP."""
        _cells = split_cells(shot_png, n, cols)
        _hits = None
        if _VISION_MODE in ("gemini", "auto"):
            try:
                _labeled = label_grid(shot_png, n, cols)
                driver.switch_to.default_content()
                _hits = ask_gemini_tiles(
                    driver, _labeled, n, keyword, gdriver=gdriver, cols=cols
                )
                if _hits is None and _VISION_MODE == "auto":
                    log("Gemini round failed — CLIP fallback")
                if not switch_to_bframe(driver):
                    driver.switch_to.default_content()
                    return None
            except Exception as e:
                log(f"gemini round crashed ({e})")
                _hits = None
                try:
                    driver.switch_to.default_content()
                    if not switch_to_bframe(driver):
                        return None
                except Exception:
                    return None
        if _hits is None:
            _hits = classify_tiles(_cells, keyword)
        return _hits

    log(f"{n}x{cols} grid, keyword={keyword!r}")
    # Human pacing: people STUDY the grid before touching anything.
    time.sleep(3.0)
    # CLEAR LOOP (dynamic grids replace clicked tiles with fresh ones):
    # keep solving fresh screenshots until a pass finds zero matches,
    # and only then press VERIFY. Static grids clear in one pass.
    _passes, _clicked_any = 0, False
    while _passes < 3:
        _passes += 1
        log(f"clear pass {_passes}: top, handle={driver.current_window_handle[:8]}")
        try:
            driver.switch_to.default_content()
            if not switch_to_bframe(driver):
                # Tile clicks can trigger a widget re-render (dynamic
                # replacement): the frame may vanish for a few seconds and
                # come back with fresh tiles. Poll briefly before verify.
                _found = False
                for _w in range(8):
                    time.sleep(1.0)
                    try:
                        driver.switch_to.default_content()
                    except Exception:
                        pass
                    if switch_to_bframe(driver):
                        _found = True
                        log(f"clear pass {_passes}: bframe back after {_w + 1}s")
                        break
                if not _found:
                    log(f"clear pass {_passes}: bframe gone — will verify as-is")
                    break
            _t = driver.find_element("css selector", ".rc-imageselect-target")
            _png = _t.screenshot_as_png
        except Exception as e:
            log(f"clear-loop screenshot failed: {e}")
            break
        try:
            _hits = _decide(_png)
            log(
                f"clear pass {_passes}: decide returned {type(_hits).__name__} "
                f"{_hits if isinstance(_hits, list) else ''}"
            )
        except Exception as e:
            log(f"clear pass {_passes} decide crashed: {e} — will verify as-is")
            break
        if _hits is None:
            log("clear-loop decide failed — will verify as-is")
            break
        if not _hits:
            log(f"clear pass {_passes}: grid clean")
            break
        log(f"clear pass {_passes}: clicking {len(_hits)} tile(s)")
        try:
            click_cells(driver, n, _hits, cols)
        except Exception as e:
            log(f"clear pass {_passes} click crashed: {e} — will verify as-is")
            break
        _clicked_any = True
        time.sleep(2.0)
    if not _clicked_any:
        log("no tiles matched in any pass — pressing verify anyway")
    pressed = press_verify_or_reload(driver, keyword)
    driver.switch_to.default_content()
    time.sleep(3.0)
    if anchor_checked(driver):
        return "solved"
    if not challenge_open(driver):
        # Challenge closed without explicit check — verify via anchor state.
        return "solved" if anchor_checked(driver) else "retry"
    # Still open: dynamic tiles replaced or error shown -> another round.
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    log(
        f"challenge still open after {pressed}; will re-solve"
        if pressed
        else "no verify pressed; will re-solve"
    )
    return "retry"


def main() -> int:
    ap = argparse.ArgumentParser(description="Standalone reCAPTCHA image solver")
    ap.add_argument("--url", default="https://www.google.com/recaptcha/api2/demo")
    ap.add_argument("--debug-port", type=int, default=0)
    ap.add_argument("--profile-dir", default="./image_captcha_profile")
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--keep-open", action="store_true")
    ap.add_argument(
        "--gemini-profile",
        default="",
        help="Chrome profile dir for a SECOND, signed-in browser used only "
        "for Gemini vision rounds (challenge browser stays untouched).",
    )
    ap.add_argument(
        "--vision",
        default="auto",
        choices=("auto", "gemini", "clip"),
        help="tile decision: gemini (labeled grid + VLM), clip (local "
        "zero-shot), auto (gemini first, CLIP fallback).",
    )
    a = ap.parse_args()
    global _VISION_MODE
    _VISION_MODE = a.vision
    log(f"vision mode: {_VISION_MODE}")

    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    driver = make_driver(a.debug_port, a.profile_dir, drv_port=9515)
    gdriver = None
    if a.gemini_profile:
        try:
            gdriver = make_driver(0, a.gemini_profile, drv_port=9516, win_pos=(960, 0))
            log("dedicated signed-in Gemini browser ready")
        except Exception as e:
            log(f"gemini browser failed ({e}) — same-driver fallback")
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
        if anchor_checked(driver):
            log("already verified (no challenge)")
            return 0
        # Click the checkbox INSIDE the anchor iframe (it lives there,
        # not in the main document).
        try:
            driver.switch_to.default_content()
            anchored = False
            for fr in driver.find_elements(By.TAG_NAME, "iframe"):
                try:
                    if "anchor" not in (fr.get_attribute("src") or ""):
                        continue
                    driver.switch_to.frame(fr)
                    cb = WebDriverWait(driver, 10).until(
                        EC.element_to_be_clickable(
                            (By.CSS_SELECTOR, ".recaptcha-checkbox-border")
                        )
                    )
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'});", cb
                    )
                    time.sleep(0.6)
                    cb.click()
                    anchored = True
                    log("checkbox clicked")
                    break
                except Exception:
                    try:
                        driver.switch_to.default_content()
                    except Exception:
                        pass
                    continue
            driver.switch_to.default_content()
            if not anchored:
                log("checkbox not clickable — abort")
                return 1
        except Exception as e:
            log(f"checkbox click failed: {e}")
            return 1
        time.sleep(4.0)
        if anchor_checked(driver):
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
                log("round errored — aborting")
                return 1
            time.sleep(2.0)
        log("rounds exhausted — not solved")
        return 1
    finally:
        if not a.keep_open:
            for _d in (driver, gdriver):
                try:
                    if _d is not None:
                        _d.quit()
                except Exception:
                    pass


if __name__ == "__main__":
    sys.exit(main())

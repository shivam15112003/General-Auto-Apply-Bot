#!/usr/bin/env python3
"""Monitored dry-run preflight: no browser, no network, no submission."""
import importlib.util, json, re, shutil, sys
from pathlib import Path
BASE = Path(__file__).resolve().parent
MAIN = Path.home() / "workspace/job-apply-kit/state"
if not (MAIN / "applied_history.json").exists():
    MAIN = BASE / "state"  # bundled snapshot in standalone ZIP
print(f"python {sys.version.split()[0]} platform={sys.platform}")
for b in ["google-chrome", "chromium", "chromium-browser", "chromedriver", "pdflatex"]:
    print(f"binary {b}: {shutil.which(b) or 'MISSING'}")
for m in ["selenium", "dotenv", "PyPDF2", "pypdf", "cv2", "fitz"]:
    print(f"module {m}: {'present' if importlib.util.find_spec(m) else 'MISSING'}")
maker = (BASE / "resume_and_cover_maker.py").read_text(errors="replace")
bad = re.findall(r"may invent|invention is allowed|invented [^\n]{0,40}allowed|plausible[^\n]{0,40}invent", maker, re.I)
print(f"invention-permission matches in resume_and_cover_maker.py: {len(bad)}")
visual = (BASE / "visual_apply_driver.py").read_text(errors="replace")
print("browser model pin present:", "Gemini web Auto mode" in visual,
      "| model_mode auto:", 'model_mode = "auto"' in visual)
zip_hist = json.loads((BASE / "applied_history.json").read_text())
print(f"bot-local applied_history entries: {len(zip_hist)}; "
      f"dedupe/cap history source: {MAIN}")
main = json.loads((MAIN / "applied_history.json").read_text())
print("main kit history:", {k: len(v) for k, v in main.items() if isinstance(v, list)})
shelf = json.loads((MAIN / "manual_shelf.json").read_text())
print("manual shelf:", {k: len(v) for k, v in shelf.items() if isinstance(v, list)})
print("gemini_api_key.txt bytes:", (BASE / "gemini_api_key.txt").stat().st_size)
print("RESULT: dry-run only; actual bot needs Chrome+chromedriver+selenium+pdflatex+"
      "signed-in persistent Gemini profile+credentials (all absent here). No submission made.")

#!/usr/bin/env python3
"""CDP/JS smoke test: headless Chrome for Testing via Selenium, no OS input."""
import base64
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By

BASE = Path(__file__).resolve().parent
CHROME = BASE / ".browser-runtime/chrome-linux64/chrome"
DRIVER = BASE / ".browser-runtime/chromedriver-linux64/chromedriver"

opts = Options()
opts.binary_location = str(CHROME)
for arg in ("--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-gpu", "--window-size=1280,900"):
    opts.add_argument(arg)
driver = webdriver.Chrome(service=Service(str(DRIVER)), options=opts)
try:
    driver.get("data:text/html,<title>cdp-smoke</title>"
               "<input id=name><button id=go onclick=\"document.title='clicked:'+document.getElementById('name').value\">Go</button>")
    print("title:", driver.title)
    print("execute_script 6*7:", driver.execute_script("return 6*7"))
    r = driver.execute_cdp_cmd("Runtime.evaluate",
                               {"expression": "document.getElementById('name').id",
                                "returnByValue": True})
    print("CDP Runtime.evaluate:", r["result"]["value"])
    el = driver.find_element(By.ID, "name")
    el.click()
    driver.execute_cdp_cmd("Input.insertText", {"text": "Shivam"})
    print("CDP Input.insertText value:",
          driver.execute_script("return document.getElementById('name').value"))
    # CDP mouse click on button centre
    rect = driver.execute_script(
        "const r=document.getElementById('go').getBoundingClientRect();"
        "return {x:r.x+r.width/2,y:r.y+r.height/2}")
    for typ in ("mousePressed", "mouseReleased"):
        driver.execute_cdp_cmd("Input.dispatchMouseEvent",
                               {"type": typ, "x": rect["x"], "y": rect["y"],
                                "button": "left", "clickCount": 1})
    print("CDP mouse click title:", driver.title)
    shot = driver.execute_cdp_cmd("Page.captureScreenshot", {"format": "png"})
    png = base64.b64decode(shot["data"])
    out = BASE / ".browser-runtime/cdp_smoke.png"
    out.write_bytes(png)
    print("CDP Page.captureScreenshot bytes:", len(png), "->", out)
    print("browserVersion:", driver.capabilities.get("browserVersion"))
    print("CDP_SMOKE_OK")
finally:
    driver.quit()

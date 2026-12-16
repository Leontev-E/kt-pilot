"""Screens of the embedded Facebook agent through the KT Pilot proxy (dev server with DEV_FB_AGENT, agent with API_DEV_TOKEN=devtok).

Usage: python tests/qa_fbagent.py <out dir>
"""
import os
import sys

from playwright.sync_api import sync_playwright

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "shots_fb")
os.makedirs(OUT, exist_ok=True)
HOME = "http://127.0.0.1:8765/?dev=100000001#home"
FB = "http://127.0.0.1:8765/fb/?dev=devtok"
PAGES = ["overview", "tasks", "launch", "chat", "more"]
MORE = ["accounts", "presets", "bundles", "settings", "tracker", "problems"]

with sync_playwright() as p:
    b = p.chromium.launch()
    for width in (390, 1100):
        pg = b.new_page(viewport={"width": width, "height": 844}, device_scale_factor=2 if width < 500 else 1)
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        pg.goto(HOME)
        pg.wait_for_timeout(1500)
        pg.screenshot(path=os.path.join(OUT, f"{width}_ktp_home.png"))
        pg.goto(FB)
        pg.wait_for_timeout(1500)
        for name in PAGES:
            pg.click(f"nav button[data-page='{name}']")
            pg.wait_for_timeout(900)
            pg.screenshot(path=os.path.join(OUT, f"{width}_{name}.png"), full_page=True)
            print(width, name, "overflow_x", pg.evaluate("document.documentElement.scrollWidth - window.innerWidth"))
        for k in MORE:
            pg.click("nav button[data-page='more']")
            pg.wait_for_timeout(400)
            pg.evaluate(f"openMore('{k}')")
            pg.wait_for_timeout(900)
            pg.screenshot(path=os.path.join(OUT, f"{width}_more_{k}.png"), full_page=True)
            print(width, "more", k, "overflow_x", pg.evaluate("document.documentElement.scrollWidth - window.innerWidth"))
        dashes = pg.evaluate("document.body.innerText.match(/[\\u2013\\u2014]/g)?.length || 0")
        print(width, "long dashes on the last screen:", dashes)
        print(width, "errors:", [e for e in errors if "telegram" not in e.lower()][:8])
        pg.close()
    b.close()

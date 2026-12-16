"""Screenshots of every screen at phone size (run with the global python that has playwright)."""
import os
import sys
import time

from playwright.sync_api import sync_playwright

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "shots")
os.makedirs(OUT, exist_ok=True)
BASE = "http://127.0.0.1:8765/?dev=100000001"
ROUTES = ["home", "bundles", "campaign/2", "reports", "builder", "ai", "actions", "fb", "quality", "team", "settings"]

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    for r in ROUTES:
        pg.goto(f"{BASE}#{r}")
        pg.wait_for_timeout(1300)
        if r == "builder":
            pg.goto(f"{BASE}#reports")
            pg.wait_for_timeout(900)
            pg.click("text=Плейсменты")
            pg.wait_for_timeout(1300)
        pg.screenshot(path=os.path.join(OUT, f"{r.replace('/', '_')}.png"), full_page=True)
        overflow = pg.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        print(r, "overflow_x", overflow)
    # AI chat with a scripted answer
    pg.goto(f"{BASE}#ai/new")
    pg.wait_for_timeout(700)
    pg.fill("#q", "какой плейсмент за 10 дней лучший по продажам?")
    pg.click("#send")
    for _ in range(40):
        time.sleep(0.5)
        if pg.query_selector(".bubble.ai .attach"):
            break
    pg.wait_for_timeout(500)
    pg.screenshot(path=os.path.join(OUT, "ai_chat.png"), full_page=True)
    # share editor sheet
    pg.goto(f"{BASE}#campaign/2")
    pg.wait_for_timeout(1300)
    pg.click("text=Изменить доли")
    pg.wait_for_timeout(600)
    pg.screenshot(path=os.path.join(OUT, "editor.png"), full_page=False)
    print("errors:", errors[:10])
    b.close()

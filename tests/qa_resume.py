"""UI check: an AI answer is not lost when the user leaves the chat (run against dev_server with DEV_LLM_DELAY=2)."""
import os
import sys

from playwright.sync_api import sync_playwright

OUT = sys.argv[1] if len(sys.argv) > 1 else "shots"
os.makedirs(OUT, exist_ok=True)
BASE = "http://127.0.0.1:8765/?dev=100000001"
with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(f"{BASE}#ai/new")
    pg.wait_for_timeout(800)
    pg.fill("#q", "почему вчера просел доход?")
    pg.click("#send")
    pg.wait_for_timeout(600)
    pg.screenshot(path=os.path.join(OUT, "1_thinking.png"))
    conv = pg.evaluate("location.hash")
    pg.goto(f"{BASE}#home")                      # leave the chat while the answer is prepared
    pg.wait_for_timeout(700)
    dot = pg.is_visible("#ai-dot")
    pg.goto(f"{BASE}{conv}")                      # come back: pending answer must be shown as thinking
    pg.wait_for_timeout(700)
    back_thinking = pg.is_visible("#th")
    pg.goto(f"{BASE}#bundles")
    toast = None
    for _ in range(80):
        pg.wait_for_timeout(250)
        if pg.is_visible("#toast.act"):
            toast = pg.inner_text("#toast")
            break
    pg.screenshot(path=os.path.join(OUT, "2_toast.png"))
    pg.click("#toast")
    pg.wait_for_timeout(1200)
    answered = pg.inner_text("#chat")
    pg.screenshot(path=os.path.join(OUT, "3_answer.png"), full_page=True)
    print("ai dot while pending:", dot)
    print("thinking after coming back:", back_thinking)
    print("toast:", toast)
    print("answer shown:", "IG Reels" in answered or "Предлагаю" in answered, "| user bubbles:", answered.count("почему вчера просел доход"))
    print("errors:", errors[:5])
    b.close()

"""UI check: composer stays compact and never covers the last answer (dev_server on :8765)."""
import os
import sys

from playwright.sync_api import sync_playwright

OUT = sys.argv[1] if len(sys.argv) > 1 else "shots"
os.makedirs(OUT, exist_ok=True)
BASE = "http://127.0.0.1:8765/?dev=100000001"
LONG = ("может меток нет в каком то определенном плейсменте? проверь по кампании 3954 за 30 дней, "
        "сравни клики с метками и без, и скажи, это одна кампания FB, одно объявление или один плейсмент")
with sync_playwright() as p:
    b = p.chromium.launch()
    for name, vp in (("desktop", {"width": 690, "height": 626}), ("phone", {"width": 390, "height": 760})):
        pg = b.new_page(viewport=vp, device_scale_factor=2)
        pg.goto(f"{BASE}#ai/new")
        pg.wait_for_timeout(700)
        h0 = pg.eval_on_selector("#q", "e => e.offsetHeight")
        pg.fill("#q", LONG)
        pg.dispatch_event("#q", "input")
        h_long = pg.eval_on_selector("#q", "e => e.offsetHeight")
        btn = pg.eval_on_selector("#send", "e => [e.offsetWidth, e.offsetHeight]")
        pg.click("#send")
        for _ in range(60):
            pg.wait_for_timeout(250)
            if pg.query_selector(".bubble.ai .attach"):
                break
        pg.wait_for_timeout(600)
        h_after = pg.eval_on_selector("#q", "e => e.offsetHeight")
        pg.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        pg.wait_for_timeout(300)
        last_bottom = pg.evaluate("(() => { const a = [...document.querySelectorAll('.bubble.ai')].pop(); return a.getBoundingClientRect().bottom; })()")
        comp_top = pg.eval_on_selector(".composer", "e => e.getBoundingClientRect().top")
        reps = pg.eval_on_selector_all(".attach .reps .btn", "els => els.map(e => e.textContent)")
        pg.screenshot(path=os.path.join(OUT, f"chat_{name}.png"))
        print(f"{name}: input {h0}px -> long {h_long}px -> after send {h_after}px | send button {btn} | "
              f"answer bottom {last_bottom:.0f} <= composer top {comp_top:.0f}: {last_bottom <= comp_top} | reports {reps}")
        pg.close()
    b.close()

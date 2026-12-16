"""Find layout and browser errors on the local long-name Mini App fixture."""
import re
import sys
from pathlib import Path

from playwright.sync_api import Error, expect, sync_playwright

ORIGIN = "http://127.0.0.1:8765"
BASE = f"{ORIGIN}/?dev=100000001"
WIDTHS = (390, 765, 1100)
FB_PROFILE = "9100"
JS = """() => {
  const bad = new Set();
  const width = document.documentElement.clientWidth;
  if (document.documentElement.scrollWidth > width + 1) {
    bad.add(`document scrollWidth ${document.documentElement.scrollWidth} > ${width}`);
  }
  const label = el => `${el.tagName}.${typeof el.className === 'string' ? el.className : ''} «${el.textContent.trim().slice(0, 48)}»`;
  const rect = r => `${Math.round(r.left)}..${Math.round(r.right)}`;
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const scroller = '.tbl-wrap, .chips';
  for (const el of document.querySelectorAll('#app *, #sheet-body, #sheet-body *')) {
    if (!visible(el) || el.parentElement?.closest(scroller)) continue;
    const r = el.getBoundingClientRect();
    const css = getComputedStyle(el);
    if (r.width <= 1 || css.clipPath !== 'none' || (css.position === 'absolute' && css.clip !== 'auto')) continue;
    const card = el.parentElement?.closest('.card, .kpi, .preset, .launch-cab, #sheet-body');
    const c = card?.getBoundingClientRect();
    if (r.right > width + 1 || r.left < -1 || (c && (r.right > c.right + 1 || r.left < c.left - 1))) {
      bad.add(`${label(el)} at ${rect(r)} outside ${c ? `${label(card)} at ${rect(c)}` : `viewport 0..${width}`}`);
    }
    if (el.clientWidth && el.scrollWidth > el.clientWidth + 1 && !el.children.length &&
        css.textOverflow !== 'ellipsis' && !['auto', 'scroll'].includes(css.overflowX)) {
      bad.add(`${label(el)} cut: scrollWidth ${el.scrollWidth} > ${el.clientWidth}`);
    }
  }
  return [...bad];
}"""


def route(page, name, ready):
    page.goto(f"{BASE}#{name}", wait_until="domcontentloaded")
    expect(page.locator(ready).first).to_be_visible()


def launch(page, check):
    route(page, "launch", "[data-cab-row]")
    rows = page.locator("[data-cab-row]")
    expect(rows).to_have_count(18)
    expect(rows.first).to_contain_text("КабинетСРекламнымИменемБезПробелов")
    first, second, third = (rows.nth(i).locator("input") for i in range(3))
    first.focus()
    first.press("Space")
    expect(first).to_be_checked()
    expect(first).to_be_focused()
    second.focus()
    second.press("Enter")
    # Keep checking the remaining states when a single keyboard interaction fails.
    check("Cabinet Enter", lambda: (expect(second).to_be_checked(timeout=900), expect(second).to_be_focused()))
    expect(third).not_to_be_checked()
    expect(rows.last.locator("input")).to_be_disabled()
    expect(rows.nth(0).locator("[data-cab-limit] .pill")).to_have_text("Лимит: $250, ост. $180")
    expect(rows.nth(1).locator("[data-cab-limit] .pill")).to_have_text("Устарело: $250")
    expect(rows.nth(2).locator("[data-cab-limit] .pill")).to_have_text("Лимит неизвестен")
    automatic = page.locator("#l-limit-auto")
    expect(automatic).to_be_enabled()
    original = automatic.is_checked()
    with page.expect_response(lambda r: r.url.endswith("/daily-limits/settings") and r.request.method == "POST") as saved:
        automatic.click()
    assert saved.value.ok and saved.value.request.post_data_json == {"auto_from_fbtool": not original}
    assert saved.value.json()["auto_from_fbtool"] is not original
    expect(automatic).to_be_enabled()
    if original:
        expect(automatic).not_to_be_checked()
    else:
        expect(automatic).to_be_checked()
    with page.expect_response(lambda r: r.url.endswith("/daily-limits/refresh") and r.request.method == "POST") as refreshed:
        page.locator("#l-limit-refresh").click()
    assert refreshed.value.ok and refreshed.value.request.post_data_json == {"account": FB_PROFILE}
    expect(rows.nth(2).locator("[data-cab-limit] .pill")).to_have_text("Лимит неизвестен")
    page.locator("#l-ad-query").fill("8100")
    expect(rows.filter(visible=True)).to_have_count(1)
    page.locator("#l-ad-query").fill("")
    page.locator("#l-ad-all").click()
    expect(page.locator("#l-ad-count")).to_have_text("Выбрано: 17. Показано: 18 из 18")
    expect(page.locator('#view a[href="#launchplan/qa-plan"]')).to_have_count(1)


def open_launch_preview(page):
    page.locator('[data-act="camppick"][data-id="2"]').click()
    page.locator("#l-files").set_input_files({
        "name": "QA_Demo_FitTrack_Band_VersionWithLongUnbrokenProductionFileName_001.mp4",
        "mimeType": "video/mp4", "buffer": b"local fixture"})
    opener = page.locator("#l-go")
    expect(opener).to_be_enabled()
    opener.focus()
    with page.expect_response(lambda r: r.url.endswith("/api/fb/launch") and r.request.method == "POST") as preview:
        opener.press("Enter")
    assert preview.value.ok and preview.value.request.post_data_json["preview"] is True
    assert len(preview.value.request.post_data_json["ad_accounts"]) == 17
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    expect(dialog.locator(".preview-pairs > li")).to_have_count(17)
    numbered = dialog.locator(".preview-pairs > li").evaluate_all("""items => items.every(el => {
      const css = getComputedStyle(el);
      return css.display === 'list-item' && css.listStyleType === 'decimal';
    })""")
    assert numbered, "Launch preview must preserve native 1–17 numbering"
    expect(dialog).to_contain_text("Порций: 2, до 12 в каждой")
    close = dialog.get_by_role("button", name="Закрыть диалог")
    expect(close).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(dialog.locator("#cb-yes")).to_be_focused()
    page.keyboard.press("Tab")
    expect(close).to_be_focused()


def check_launch_close(page):
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(page.locator("#l-go")).to_be_focused()


def autorules(page):
    route(page, "autorules", ".autorule-intro")
    expect(page.locator(".autorule-intro")).to_contain_text("Только чтение и предпросмотр")
    expect(page.get_by_role("region", name="Ошибки профилей")).to_contain_text("Beta OAuth: сеанс истёк")
    expect(page.locator(".autorule-cabinet").nth(1)).to_contain_text("Внешние правила неизвестны")
    expect(page.locator(".autorule-cabinet")).to_have_count(18)
    assert_rule_controls(page)


def assert_rule_controls(page):
    controls = page.locator("#view button").evaluate_all("els => [...new Set(els.map(el => el.dataset.act))].sort()")
    assert controls == ["arcabinet", "arpreview", "arrefresh", "artemplate"], controls
    expect(page.locator("#view form, #view button[type=submit]")).to_have_count(0)


def rule_detail(page, action, needle, index=0):
    page.locator(f'[data-act="{action}"]').nth(index).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text(needle)
    expect(dialog.get_by_role("button")).to_have_count(1)


def rule_preview(page):
    page.locator("#ar-selector").select_option("rule:101")
    page.locator('[data-change="artarget"]').first.check()
    page.locator('[data-change="artarget"]').nth(1).check()
    with page.expect_response(lambda r: r.url.endswith("/autorules/preview") and r.request.method == "POST") as preview:
        page.locator("#ar-preview").click()
    assert preview.value.ok
    assert preview.value.request.post_data_json == {"action": "attach", "type": "rule", "rule": "101", "targets": [
        {"account": FB_PROFILE, "ad_accounts": ["8100", "8101"]}]}
    result = page.locator("#ar-result")
    expect(result).to_contain_text("Правила не изменены")
    expect(result).to_contain_text("Проверьте локальные правила")
    assert_rule_controls(page)


LEGACY = {
    "home": "#view .card", "bundles": "#view .bundle", "campaign/2": "#view .card", "reports": "#view .preset",
    "ai": "#view .card", "actions": "#view .card", "fb": "#view .card", "quality": "#view .card",
    "team": "#view .card", "settings": "#view .card",
}


def builder(page):
    route(page, "reports", "#view .preset")
    page.get_by_text("Плейсменты", exact=True).click()
    expect(page).to_have_url(re.compile(r"#builder"))
    expect(page.locator("#view .card").first).to_be_visible()


def progress(page):
    route(page, "launchplan/qa-plan", "#progress-view")
    expect(page.locator('#progress-view [aria-label^="Порция "]')).to_have_count(2)
    expect(page.locator("#progress-status")).to_have_text("Привязано: 15. Требуют проверки: 2.")
    expect(page.locator("#progress-view")).to_contain_text("Требуется ручная проверка: 2")


def batch(page):
    route(page, "batch/qa-batch-1", "#progress-view .job")
    expect(page.locator("#progress-view .job")).to_have_count(12)


def campaigns(page):
    route(page, "autopilot", "#view [aria-label=Автопилот]")
    expect(page.locator("#view")).to_contain_text("Кампании (1)")
    expect(page.locator("#view")).to_contain_text("Выполнение действий")
    expect(page.locator("#view")).to_contain_text("QA Mexico")


def run_width(browser, width, output):
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.set_default_timeout(3500)
    expect.set_options(timeout=3500)
    issues, runtime, checked = [], [], []
    page.on("pageerror", lambda error: runtime.append(f"pageerror: {error}"))
    page.on("console", lambda msg: runtime.append(f"console error: {msg.text} ({msg.location})") if msg.type == "error" else None)
    fb_posts = []
    page.on("request", lambda req: fb_posts.append(req.url.split("/api/fb", 1)[1])
            if req.method == "POST" and "/api/fb/" in req.url else None)

    def check(name, perform):
        mark = len(issues)
        try:
            perform()
        except (AssertionError, Error) as error:
            issues.append((name, str(error) or "assertion failed"))
        if len(issues) == mark:
            checked.append(name)

    def screen(name, visit, *, screenshot=False):
        check(name, visit)
        page.evaluate("() => document.fonts.ready")
        issues.extend((name, issue) for issue in page.evaluate(JS))
        issues.extend((name, issue) for issue in runtime)
        runtime.clear()
        if screenshot and output:
            page.screenshot(path=output / f"{name}_{width}.png")

    for name, ready in LEGACY.items():
        screen(name, lambda: route(page, name, ready), screenshot=name == "bundles")
    screen("builder", lambda: builder(page))
    screen("launch-15plus", lambda: launch(page, check), screenshot=True)
    screen("launch-preview", lambda: open_launch_preview(page), screenshot=True)
    check("launch Escape and focus restore", lambda: check_launch_close(page))
    screen("launch-progress", lambda: progress(page), screenshot=True)
    screen("batch-progress", lambda: batch(page))
    screen("autopilot-campaigns", lambda: campaigns(page))
    screen("rules", lambda: route(page, "rulepresets", ".rp-preset .rp-card-title"))
    screen("winner-list", lambda: route(page, "winnerlaunch", 'a[href="#winnerlaunch/qa-winner"]'))
    screen("winner-detail", lambda: route(page, "winnerlaunch/qa-winner", '[data-act="winnerrefresh"]'))
    screen("copy-list", lambda: route(page, "campaigncopy", 'a[href="#campaigncopy/qa-copy"]'))
    screen("copy-detail", lambda: route(page, "campaigncopy/qa-copy", '[data-act="copyrefresh"]'))
    screen("autorules-read-only", lambda: autorules(page), screenshot=True)
    screen("autorules-template", lambda: rule_detail(page, "artemplate", "spent GREATER_THAN 20"))
    page.keyboard.press("Escape")
    screen("autorules-cabinet", lambda: rule_detail(page, "arcabinet", "Внешние правила неизвестны", 1))
    page.keyboard.press("Escape")
    screen("autorules-preview", lambda: rule_preview(page), screenshot=True)

    expected_posts = ["/daily-limits/settings", "/daily-limits/refresh", "/media", "/launch", "/autorules/preview"]
    if fb_posts != expected_posts:
        issues.append(("POST allowlist", f"expected {expected_posts}, observed {fb_posts}"))
    issues.extend(("teardown", issue) for issue in runtime)
    for name, issue in issues:
        print(f"[{width}] {name}: {issue}")
    print(f"[{width}] passed checks: {len(checked)}; issues: {len(issues)}", flush=True)
    page.close()
    return len(issues)


def main():
    output = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if output:
        output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        api = playwright.request.new_context(base_url=ORIGIN)
        try:
            fixture = api.get("/__qa__/wave2", timeout=3500)
            if not fixture.ok or fixture.json() != {"fixture_only": True, "long_names": True}:
                print("QA requires the local fixture with DEV_LONG_NAMES=1 and no external bridge or agent.", file=sys.stderr)
                return 1
        finally:
            api.dispose()
        browser = playwright.chromium.launch()
        total = sum(run_width(browser, width, output) for width in WIDTHS)
        browser.close()
    print("TOTAL issues:", total)
    return 1 if total else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Offer landing pages from the tracker: what is on the page, similar offers that convert better, and AI edits for a copy.

The original offer is only read here. Writing happens in actions.py (a copy of the offer, after a human confirms).
"""
from __future__ import annotations

import hashlib
import html as htmllib
import json
import re

from . import analytics, keitaro, llm, mechanics, playbook
from . import semantics as sem
from .access import Scope

MAIN_FILES = ("index.php", "index.html", "index.htm")
MAX_SOURCE = 150_000          # characters of HTML sent to the model for edits (editor_view)
MAX_EDITS = 12
VSL_RE = re.compile(r"vsl|видео|video|вид[её]о", re.I)
# things an edit must never break: tracking, forms, macros, scripts
PROTECTED = ("<form", "api.php", "indexPxl", "{subid}", "{domonetka}", "_update_tokens", "<script", "<?php", "name=\"phone\"",
             "name=\"name\"")


class LandingError(Exception):
    pass


def sha(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


async def main_file(offer_id: int) -> tuple[dict, str, list[dict]]:
    """(offer, path of the main page, all files). Only local offers have files in the tracker."""
    o = await keitaro.offer(offer_id)
    if not o:
        raise LandingError(f"Оффер #{offer_id} не найден")
    if o.get("offer_type") != "local":
        raise LandingError("Оффер подключён ссылкой, а не файлами в трекере: страницу из Keitaro не прочитать")
    files = await keitaro.offer_files(offer_id)
    paths = {f["path"] for f in files}
    lp = str(o.get("local_path") or "").rsplit("/", 1)[-1]
    path = lp if lp in paths else next((p for p in MAIN_FILES if p in paths), None)
    if not path:
        raise LandingError("У оффера нет index.php или index.html")
    return o, path, files


def visible_text(source: str) -> str:
    s = re.sub(r"<\?php.*?(\?>|$)", " ", source, flags=re.S)
    s = re.sub(r"<(script|style|noscript|svg)\b.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(r"<br\s*/?>|</(p|div|li|h\d|section|tr)>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmllib.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def features(source: str, files: list[dict]) -> dict:
    low = source.lower()
    names = " ".join(f["path"].lower() for f in files)

    def n(pattern: str) -> int:
        return len(re.findall(pattern, low))
    # one review = one card; a card has several inner elements with "comment" in the class, so count cards first
    reviews = n(r'class="(?:[^"]*\s)?(?:comment-card|comment-item|review-card|review-item|testimonial(?:-item|-card)?|otzyv)(?:\s[^"]*)?"')
    if not reviews:
        reviews = n(r'class="(?:[^"]*\s)?(?:comment|review|отзыв)(?:\s[^"]*)?"')
    return {
        "title": htmllib.unescape(re.sub(r"\s+", " ", (re.search(r"<title>(.*?)</title>", source, re.S | re.I) or [None, ""])[1])).strip()[:200],
        "headings": [re.sub(r"\s+", " ", htmllib.unescape(re.sub(r"<[^>]+>", " ", h))).strip()[:140]
                     for h in re.findall(r"<h[1-3][^>]*>(.*?)</h[1-3]>", source, re.S | re.I)][:12],
        "images": n(r"<img\b"),
        "video": bool(re.search(r"<video|\.m3u8|youtube\.com|vimeo\.com", low)),
        "review_blocks": reviews,
        "dynamic_comments_script": "comment" in names and ".js" in names and bool(re.search(r"comment[^/\s]*\.js", names)),
        "forms": n(r"<form\b"),
        "form_fields": sorted(set(re.findall(r'<input[^>]*name="([a-z_0-9]+)"', low)))[:10],
        "timer": bool(re.search(r"timer|countdown|таймер", low)),
        "stock_counter": bool(re.search(r"stock|pakets|остал|quedan|restam|last \{?n\}? pieces", low)),
        "discount": bool(re.search(r"-\d{2}\s*%|discount|скидк|descuento|desconto|rabatt", low)),
        "guarantee": bool(re.search(r"гарант|guarante|garant", low)),
        "expert": bool(re.search(r"doctor|врач|médic|medic|dr\.|professor|профессор|эксперт", low)),
        "before_after": bool(re.search(r"before|antes|до и после|vorher", low)),
        "domonetka": "{domonetka}" in source,
        "pixel": "indexPxl" in source,
        "size_kb": round(len(source.encode("utf-8", "replace")) / 1024),
        "files": {"total": len(files), "images": sum(1 for f in files if f["ext"] in ("jpg", "jpeg", "png", "webp", "gif", "svg")),
                  "video_segments": sum(1 for f in files if f["ext"] in ("ts", "mp4", "webm"))},
    }


async def video_seconds(offer_id: int, files: list[dict]) -> int | None:
    m3 = next((f["path"] for f in files if f["path"].endswith(".m3u8")), None)
    if not m3:
        return None
    try:
        return round(sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", await keitaro.offer_file(offer_id, m3)))) or None
    except keitaro.KeitaroError:
        return None


async def vsl_facts(offer_id: int, src: str, files: list[dict]) -> dict:
    cfg = playbook.vsl_config(src)
    vid = await video_seconds(offer_id, files)
    reveal = cfg.get("popup3Start") if isinstance(cfg.get("popup3Start"), int) else None
    return {"reveal_sec": reveal, "reveal_popup_sec": cfg.get("popup3Duration"), "video_sec": vid,
            "reveal_at_pct_of_video": round(100 * reveal / vid, 1) if reveal and vid else None,
            "discount_pct": cfg.get("sale"), "stock_left": cfg.get("ostatok"), "hidden_until_reveal": playbook.hidden_ids(src)}


async def page_type(offer_id: int) -> str:
    o, path, _ = await main_file(offer_id)
    return playbook.detect(o.get("name") or "", await keitaro.offer_file(offer_id, path))


async def page(offer_id: int, text_limit: int = 6000) -> dict:
    o, path, files = await main_file(offer_id)
    src = await keitaro.offer_file(offer_id, path)
    text = visible_text(src)
    kind = playbook.detect(o.get("name") or "", src)
    out = {"offer_id": int(offer_id), "name": o.get("name"), "type": kind, "playbook": playbook.text(kind),
           "is_vsl": kind == "vsl" or bool(VSL_RE.search(o.get("name") or "")),
           "file": path, "features": features(src, files), "text": text[:text_limit], "text_truncated": len(text) > text_limit}
    if kind == "vsl":
        out["vsl"] = await vsl_facts(offer_id, src, files)
    if kind in ("vsl", "video_prelander", "chat", "quiz") or out["features"]["video"]:
        # every player is different: how THIS page works, read from its own scripts (cached per page version)
        out["mechanics"] = await mechanics.of_quick(offer_id, src, files)
    notes = mechanics.team_notes(offer_id)
    if notes:
        out["team_notes"] = notes          # checked by people: wins over the automatic reading
    return out


# ---------------------------------------------------------------- similar offers

GEO_RE = re.compile(r"^[A-Z]{2}$")


def product_token(name: str) -> str:
    parts = re.split(r"[\s/|\-]+", name or "")
    parts = [p for p in parts if p]
    if parts and GEO_RE.match(parts[0]):
        parts = parts[1:]
    return re.sub(r"\(.*", "", parts[0]).strip().lower() if parts else ""


def geo_token(name: str) -> str:
    first = (name or "").split(" ", 1)[0]
    return first if GEO_RE.match(first) else ""


async def similar(scope: Scope, offer_id: int, period="30d", limit: int = 6) -> dict:
    """Offers with the same product (or the same GEO) and their CR, best first, next to the target offer."""
    omap = await keitaro.offer_map()
    target = omap.get(int(offer_id))
    if not target:
        raise LandingError(f"Оффер #{offer_id} не найден")
    f, to, label = sem.period_range(period)
    res = await keitaro.report(["offer_id"], f, to, scope.report_filters(), limit=5000)
    stats = {int(r["offer_id"]): analytics.derive(r) for r in res.get("rows", []) if r.get("offer_id")}
    mc = max(100, analytics.min_clicks())
    prod, geo = product_token(target.get("name")), geo_token(target.get("name"))

    def row(oid: int) -> dict:
        s = stats.get(oid) or {}
        o = omap.get(oid) or {}
        return {"offer_id": oid, "name": o.get("name"), "is_vsl": bool(VSL_RE.search(o.get("name") or "")),
                "local": o.get("offer_type") == "local", "clicks": int(s.get("clicks") or 0),
                "conversions": int(s.get("conversions") or 0), "cr": s.get("cr"), "sales": int(s.get("sales") or 0),
                "approve": s.get("approve"), "epc": s.get("epc")}
    same_product = [oid for oid in stats if oid != int(offer_id) and prod and product_token(omap.get(oid, {}).get("name")) == prod]
    same_geo = [oid for oid in stats if oid != int(offer_id) and geo and geo_token(omap.get(oid, {}).get("name")) == geo
                and oid not in same_product]
    pick = [row(o) for o in same_product if int((stats[o].get("clicks") or 0)) >= mc]
    basis = "тот же товар"
    if len(pick) < 3:
        pick += [row(o) for o in same_geo if int((stats[o].get("clicks") or 0)) >= mc]
        basis = "тот же товар и то же гео" if same_product else "то же гео"
    pick.sort(key=lambda x: -(x["cr"] or 0))
    return {"period": label, "target": row(int(offer_id)), "basis": basis, "min_clicks": mc,
            "better": [x for x in pick if (x["cr"] or 0) > (row(int(offer_id))["cr"] or 0)][:limit],
            "others": [x for x in pick if (x["cr"] or 0) <= (row(int(offer_id))["cr"] or 0)][:3]}


async def offer_streams(scope: Scope, offer_id: int, period="14d") -> list[dict]:
    """Campaign streams where the offer received traffic (candidates for adding a copy as a split)."""
    f, to, _ = sem.period_range(period)
    flt = scope.report_filters() + [{"name": "offer_id", "operator": "EQUALS", "expression": int(offer_id)}]
    res = await keitaro.report(["campaign_id", "stream_id"], f, to, flt, limit=50)
    cmap = await keitaro.campaign_map()
    out = []
    for r in res.get("rows", []):
        cid, sid = int(r.get("campaign_id") or 0), int(r.get("stream_id") or 0)
        if not sid or not scope.allows_group((cmap.get(cid) or {}).get("group_id")):
            continue
        st = await keitaro.stream(sid)
        share = next((int(o.get("share") or 0) for o in (st or {}).get("offers") or [] if int(o["offer_id"]) == int(offer_id)), 0)
        out.append({"campaign_id": cid, "campaign": (cmap.get(cid) or {}).get("name"), "stream_id": sid,
                    "stream": (st or {}).get("name"), "offer_share_now": share, "clicks": int(r.get("clicks") or 0),
                    "active_offers": sum(1 for o in (st or {}).get("offers") or [] if o.get("state") == "active")})
    return out


# ---------------------------------------------------------------- AI edits for a copy

EDIT_SYSTEM = """Ты редактор текстов на арбитражных лендингах (товарные офферы нутры с оплатой при получении, трафик из Facebook).
Тебе дают тип страницы и как она продаёт, цели и исходный код главной страницы. Верни ТОЛЬКО JSON без пояснений:
{"edits": [{"find": "точный фрагмент из исходника", "replace": "тот же фрагмент с новым текстом",
            "why": "СТРОГО НА РУССКОМ, до 12 слов: что изменено и зачем"}, ...],
 "not_done": ["СТРОГО НА РУССКОМ, одно предложение: какая цель из списка «Цели» не выполнена и почему", ...]}
В not_done пиши только о целях из списка «Цели», не больше трёх пунктов.
Главное: ты меняешь только СЛОВА внутри уже существующих элементов. Механика страницы отлажена командой и не меняется:
никаких новых блоков, абзацев, кнопок, ссылок, форм, картинок; не меняешь атрибуты (class, style, id, href), видимость и
порядок блоков. Можно добавить или убрать выделение <b>, <strong>, <i>, <em>, <br>. Длину текста держи близкой к исходной.
Правки, нарушающие это, отбрасываются автоматически.
Правила:
- find копируй из исходника символ в символ. Бери фрагменты видимого текста (заголовки, подзаголовки, абзацы, подписи
  кнопок). Один и тот же текст в нескольких местах (например, заголовок в <title> и <h1>) меняется везде сразу, если find
  без тегов. Не больше 12 правок.
- Соблюдай тип страницы: для VSL никакой цены, формы и призыва заказать до момента оффера, над видео только крючок.
- Пиши на языке страницы (тот же язык, что у видимого текста), естественно и грамотно. Длинное тире не используй.
- Не трогай и не удаляй: <script>, PHP-код (<?php ... ?>), формы и поля формы, action формы, скрытые поля, ссылки, макросы
  в фигурных скобках ({subid}, {domonetka} и другие), подключение пикселей и счётчиков, пути к файлам и видео.
- Честность: не выдумывай отзывы, имена покупателей, цифры, исследования, врачей, сертификаты, гарантии и медицинские
  обещания, которых нет на странице, и не усиливай существующие заявления (не превращай «гарантию качества» в «проверенное»
  или «доказанное» качество, не добавляй «клинически», «100%», «навсегда», сроки излечения). Можно: сделать заголовок про реальную проблему покупателя, яснее описать выгоды, которые
  уже есть на странице, конкретнее подписать кнопки там, где они уже есть, сократить воду в тексте от лица продавца,
  исправить ошибки и неестественный перевод. Отзывы и комментарии должны звучать как живые люди: в них исправляй только
  явные ошибки и кривой перевод, не делай их глаже, короче и сдержаннее. Цену, скидку и сроки упоминай только там, где они уже
  стоят (на VSL это только окно оффера и форма).
- Если цель требует выдумки (например, «добавить отзывы», а их нет) или противоречит типу страницы (например, «показать форму
  сразу» на VSL, «добавить кнопки»), не выполняй её и напиши об этом пунктом в not_done."""


def code_spans(source: str) -> list[tuple[int, int]]:
    """Character ranges of <script>…</script>, <style>…</style> and <?php … ?> blocks (an unclosed PHP block runs to the end)."""
    spans = [(m.start(), m.end()) for m in re.finditer(r"<(script|style)\b.*?</\1\s*>", source, re.S | re.I)]
    spans += [(m.start(), m.end()) for m in re.finditer(r"<\?php.*?(?:\?>|\Z)", source, re.S)]
    return spans


def editor_view(source: str) -> str:
    """What the editor model reads: the page with svg, scripts, styles and PHP folded to «…» (often more than half of
    the size). Edits are still matched against the full source, so a find that spans a folded block is simply not found."""
    s = re.sub(r"(<svg\b[^>]*>).*?(</svg\s*>)", r"\1…\2", source, flags=re.S | re.I)
    s = re.sub(r"(<(script|style)\b[^>]*>).*?(</\2\s*>)", r"\1…\3", s, flags=re.S | re.I)
    s = re.sub(r"<\?php.*?(?:\?>|\Z)", "<?php … ?>", s, flags=re.S)
    return re.sub(r"<!--.*?-->", "", s, flags=re.S)


INLINE_TAGS = {"b", "strong", "i", "em", "br", "span", "u", "mark", "small", "sup", "sub"}


def _tags(fragment: str) -> list[str]:
    """Block-level tags in document order: text may be reworded inside them, never moved across them."""
    return [s + t.lower() for s, t in re.findall(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)\b", fragment) if t.lower() not in INLINE_TAGS]


def _attrs(fragment: str, name: str) -> list[str]:
    return re.findall(r'\b' + name + r'\s*=\s*"([^"]*)"', fragment)


def _text_len(fragment: str) -> int:
    return len(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment)).strip())


def structure_problem(find: str, rep: str) -> str | None:
    """Edits change words, not the page: no new or removed blocks, buttons, links, styles, visibility or ids."""
    if _tags(find) != _tags(rep):
        return "правка добавляет или убирает элементы страницы (блоки, кнопки, ссылки)"
    for attr in ("style", "class", "id", "href", "src", "action", "onclick", "type", "name"):
        if _attrs(find, attr) != _attrs(rep, attr):
            return f"правка меняет атрибут {attr} (стили, видимость, ссылки или поведение)"
    if len(re.findall(r"\shidden(?=[\s>=])", find)) != len(re.findall(r"\shidden(?=[\s>=])", rep)):
        return "правка меняет видимость элемента"
    if _text_len(rep) > max(2 * _text_len(find), _text_len(find) + 300):
        return "правка добавляет слишком много текста"
    return None


def validate_edits(source: str, edits: list[dict]) -> tuple[str, list[dict], list[str]]:
    """Apply edits to a copy of the source; returns (new source, applied edits, problems). Never touches protected code."""
    new = source
    applied, problems = [], []
    for e in (edits or [])[:MAX_EDITS]:
        find, rep = str(e.get("find") or ""), str(e.get("replace") or "")
        # short fragments only as the whole text of an element (a button caption like "Ordenar")
        if len(find) < 8 and not (len(find.strip()) >= 3 and re.search(r">\s*" + re.escape(find) + r"\s*<", new)):
            problems.append("слишком короткий фрагмент для замены")
            continue
        cnt = new.count(find)
        # the same plain text may repeat (the headline in <title> and <h1>): then every copy gets the new words
        if cnt == 0 or cnt > 3 or (cnt > 1 and "<" in find + rep):
            problems.append(f"фрагмент найден {cnt} раз: {find[:60]}")
            continue
        broken = [p for p in PROTECTED if find.count(p) != rep.count(p)]
        if broken:
            problems.append(f"правка затрагивает код ({', '.join(broken)}), пропущена")
            continue
        sp = structure_problem(find, rep)
        if sp:
            problems.append(f"{sp}: {find[:60]}")
            continue
        spans = code_spans(new)
        if any(a < m.end() and m.start() < b for m in re.finditer(re.escape(find), new) for a, b in spans):
            problems.append(f"фрагмент внутри скрипта или PHP, пропущен: {find[:60]}")
            continue
        new = new.replace(find, rep)
        applied.append({"find": find, "replace": rep, "why": str(e.get("why") or "").strip()[:200]})
    for p in PROTECTED:
        if source.count(p) != new.count(p):
            raise LandingError(f"После правок изменилось число «{p}» на странице, копия не создана")
    if sorted(_attrs(source, "id")) != sorted(_attrs(new, "id")) or playbook.hidden_ids(source) != playbook.hidden_ids(new):
        raise LandingError("После правок изменились элементы страницы или их видимость, копия не создана")
    return new, applied, problems


def set_reveal(source: str, sec: int) -> str:
    """VSL A/B test: move the moment the offer pops up (vsConfig.popup3Start) to `sec`. Only the active line is changed."""
    m = re.search(r"vsConfig\s*=\s*\{(.*?)\}\s*;", source, re.S)
    if not m:
        raise LandingError("На странице нет настроек VSL (vsConfig): момент оффера не поменять")
    lines = m.group(1).split("\n")
    for i, line in enumerate(lines):
        code = line.split("//", 1)[0]
        mm = re.search(r"(popup3Start\s*:\s*)(\d+)", code)
        if mm:
            lines[i] = line[:mm.start(2)] + str(int(sec)) + line[mm.end(2):]
            return source[:m.start(1)] + "\n".join(lines) + source[m.end(1):]
    raise LandingError("В настройках VSL нет popup3Start")


def _json_from(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise LandingError("ИИ не вернул правки")
    try:
        return json.loads(m.group(0))
    except ValueError:
        raise LandingError("ИИ вернул правки в неверном формате") from None


CYR = re.compile(r"[а-яА-ЯёЁ]")


async def draft_edits(offer_id: int, goals: list[str], user_id: int | None = None, reveal_sec: int | None = None) -> dict:
    o, path, files = await main_file(offer_id)
    src = await keitaro.offer_file(offer_id, path)
    if len(editor_view(src)) > MAX_SOURCE:
        raise LandingError(f"Страница слишком большая для автоматических правок ({len(src) // 1024} КБ)")
    kind = playbook.detect(o.get("name") or "", src)
    config: dict = {}
    summary: list[str] = []
    if reveal_sec:
        if kind != "vsl":
            raise LandingError("Момент появления оффера меняется только на VSL-страницах")
        facts = await vsl_facts(offer_id, src, files)
        cur, vid = facts.get("reveal_sec"), facts.get("video_sec")
        if not cur:
            raise LandingError("На странице не найден момент появления оффера (popup3Start)")
        if not (20 <= int(reveal_sec) < cur) or (vid and int(reveal_sec) >= vid):
            raise LandingError(f"Новый момент оффера должен быть от 20 с и раньше текущего ({cur} с)")
        set_reveal(src, int(reveal_sec))
        config["popup3Start"] = int(reveal_sec)
        summary.append(f"Окно оффера появится на {int(reveal_sec)}-й секунде ролика вместо {cur}-й (A/B-тест момента оффера)")
    goals = [str(g) for g in goals if str(g).strip()]
    applied, problems = [], []
    if goals or not config:
        goals_text = "\n".join(f"- {g}" for g in goals) or "- повысить конверсию в заявку"
        msg = await llm.chat([{"role": "system", "content": EDIT_SYSTEM},
                              {"role": "user", "content": f"Оффер: {o.get('name')}\n{playbook.text(kind)}\n"
                                                          "Момент появления оффера и сам ролик ты не меняешь и о них не пишешь: "
                                                          "это делается отдельно.\n\n"
                                                          f"Цели:\n{goals_text}\n\nИсходник {path} (svg, скрипты, стили и PHP "
                                                          f"свёрнуты в «…»: тексты внутри них недоступны, в find их не включай):\n"
                                                          f"{editor_view(src)}"}],
                             effort="medium", user_id=user_id, purpose="offer_edit", max_tokens=8000)
        js = _json_from(msg.get("content") or "")
        new, applied, problems = validate_edits(src, js.get("edits") or [])
        # the buyer sees only what was really applied: one line per accepted edit, never the model's own claims
        notes = [e["why"] for e in applied if CYR.search(e["why"])][:5]
        summary += notes
        rest = len(applied) - len(notes)
        if rest:
            summary.append(f"Переписан текст {'ещё ' if notes else ''}в {rest} местах страницы без изменения её устройства")
        summary += ["Не сделано: " + str(x)[:200] for x in (js.get("not_done") or []) if CYR.search(str(x))][:3]
        if problems:
            summary.append(f"Отброшено проверкой правок: {len(problems)} (меняли устройство страницы или фрагмент не найден)")
    if not applied and not config:
        raise LandingError("Не получилось подготовить ни одной безопасной правки" + (": " + "; ".join(problems[:3]) if problems else ""))
    return {"offer": o, "path": path, "type": kind, "source_sha": sha(src), "edits": applied, "config": config,
            "summary": summary, "problems": problems[:5], "chars_before": len(src)}


def apply_edits(source: str, edits: list[dict], config: dict | None = None) -> str:
    new, applied, problems = validate_edits(source, edits)
    if len(applied) != len(edits):
        raise LandingError("Страница изменилась: часть правок уже не применяется")
    if (config or {}).get("popup3Start"):
        new = set_reveal(new, int(config["popup3Start"]))
    return new


__all__ = ["page", "similar", "offer_streams", "draft_edits", "apply_edits", "validate_edits", "visible_text", "features",
           "code_spans", "structure_problem", "set_reveal", "vsl_facts", "LandingError", "sha", "VSL_RE"]

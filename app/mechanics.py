"""How one specific landing works, read from its own scripts: every VSL player is different (10438: the video autoplays
muted, a tap restarts it with sound in a fake fullscreen, and closing the video opens the order form at once).

The model reads the page skeleton and its local scripts once per player (many offers share one vsl.js); the reading is
cached in player_mechanics. Facts the code can read itself (vsConfig, the <video> tag, the domonetka macro, the chains
from an event to showing the hidden form) are this page's own and override the model.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re

from . import db, keitaro, llm, playbook

VERSION = "3"                # part of the cache key: a new reading method re-reads the players
MAX_SCRIPT = 60_000          # characters per local script file sent to the model
MAX_SCRIPTS = 120_000
TRIGGERS = {"time", "close_video", "video_end", "offer_popup_click", "backdrop_click", "button_click", "scroll",
            "timer", "page_load", "other"}

MECH_SYSTEM = """Ты разбираешь устройство арбитражного лендинга (нутра, оплата при получении) по его HTML-скелету и скриптам.
Задача: точно описать механику ИМЕННО этой страницы, как её увидит посетитель, по коду, без догадок. Если чего-то в коде
нет, ставь null или "unknown". Верни ТОЛЬКО JSON:
{"summary": "2-4 предложения по-русски: как страница ведёт человека к заказу, по шагам",
 "video_start": "autoplay_muted|autoplay_sound|click_to_play|no_video|unknown",
 "sound_on": "одно предложение по-русски: как включается звук",
 "sound_tap_restarts_video": true|false|null,
 "fullscreen_player": true|false|null,
 "resume_from_last_time": true|false|null,
 "form_visible_at_load": true|false|null,
 "form_opens_on": [{"trigger": "time|close_video|video_end|offer_popup_click|backdrop_click|button_click|scroll|timer|page_load|other",
                    "sec": null, "note": "коротко по-русски", "chain": "событие → функция → ... → показ формы, по коду"}],
 "offer_popup": {"at_sec": null, "shown_for_sec": null, "needs_sound": null},
 "progress_bar": "fake_fast_start|real|none|unknown",
 "other_mechanics": ["коротко по-русски: таймеры, счётчики остатка, подгрузка комментариев и т.п."],
 "metrics_notes": ["2-4 пункта по-русски: как читать метрики пикселя на этой странице"]}
Как искать пути к форме: для каждого обработчика (клик по кнопкам, крестику, фону, окнам, окончание видео, таймеры)
проследи вызовы функций до конца, в том числе через условия: обработчик вызывает z(true), а z при true вызывает j(),
а j показывает форму, значит этот обработчик открывает форму. Для каждого пути заполни chain. Код заранее нашёл цепочки
к показу скрытой формы (раздел «Цепочки, найденные кодом»): проверь каждую по коду и включи в form_opens_on, если она
реальна; если отбрасываешь, объясни в other_mechanics почему. Функция, которая только прячет форму или окно, путём
к форме не считается. Этот разбор используется для всех страниц с таким же плеером, поэтому в summary и note не пиши
секунды из vsConfig (их подставит код), пиши «в момент оффера»; секунды, зашитые в сам скрипт плеера, писать можно.
Метрики пикселя (sub_id_16 считается только при включённом звуке): p = видео проигрывается (в том числе беззвучный автозапуск), u = включили звук, f = форма заказа на экране,
d = ушёл кнопкой «Назад» на домонетку; sub_id_16 = до какой секунды ролика дошёл непрерывный просмотр.
В metrics_notes объясни, что эти метрики значат на этой странице: например, при беззвучном автозапуске p ставится почти
всем и начало просмотра показывает u; если форма открывается при закрытии видео, её видят и те, кто не дошёл до оффера."""


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def skeleton(src: str) -> str:
    """Blocks that matter for the mechanics: the video, forms, anything with an id, anything hidden at load."""
    out = []
    for m in re.finditer(r"<(section|div|video|form|iframe|button|a|main|header|footer)\b[^>]*>", src, re.I):
        tag = m.group(0)
        name = m.group(1).lower()
        if name in ("video", "form", "iframe", "button") or re.search(r'\bid="', tag) or re.search(r"display:\s*none|\shidden[\s>=]", tag):
            out.append(re.sub(r"\s+", " ", tag)[:220])
    return "\n".join(out[:150])


def local_script_paths(src: str, files: list[dict]) -> list[str]:
    paths = {f["path"] for f in files}
    out = []
    for s in re.findall(r"<script\b[^>]*\bsrc=[\"']([^\"']+)[\"']", src, re.I):
        p = s.split("?", 1)[0].split("#", 1)[0].lstrip("./")
        if not re.match(r"^(https?:)?//", s) and p in paths and p not in out:
            out.append(p)
    return out


def inline_scripts(src: str) -> str:
    parts = [m.group(1).strip() for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script\s*>", src, re.S | re.I)]
    return "\n/* --- */\n".join(p for p in parts if p and "application/ld+json" not in p)[:30_000]


NAME = r"[A-Za-z_$][\w$]*"


def readable(js: str) -> str:
    """Minified code, one statement per line: the model loses call chains in 28 KB single-line files."""
    if not js or len(js) / max(1, js.count("\n") + 1) < 300:
        return js
    return re.sub(r"\{(?=\S)", "{\n", re.sub(r";(?=\S)", ";\n", js))


def _block(s: str, i: int) -> tuple[str, int]:
    """Body of the {...} block that opens at s[i] == '{' (brace counting; minified code keeps braces balanced)."""
    depth = 0
    for k in range(i, len(s)):
        if s[k] == "{":
            depth += 1
        elif s[k] == "}":
            depth -= 1
            if depth == 0:
                return s[i + 1:k], k
    return s[i + 1:], len(s)


def _functions(js: str) -> dict[str, str]:
    out: dict[str, str] = {}
    pats = [rf"function\s+({NAME})\s*\([^)]*\)\s*\{{",
            rf"(?<![\w$.])({NAME})\s*=\s*(?:async\s*)?(?:function\s*\([^)]*\)|\([^)]*\)\s*=>|{NAME}\s*=>)\s*\{{"]
    for pat in pats:
        for m in re.finditer(pat, js):
            body, _ = _block(js, m.end() - 1)
            out[m.group(1)] = out.get(m.group(1), "") + "\n" + body
    return out


def _calls(body: str, names) -> set[str]:
    return {n for n in re.findall(rf"(?<![\w$.])({NAME})\s*\(", body) if n in names}


def _inner(src: str, start: int, tag: str) -> str:
    """HTML inside the element whose opening tag ends at `start` (nesting of the same tag counted)."""
    depth = 1
    for m in re.finditer(rf"<(/?){tag}\b[^>]*>", src[start:], re.I):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            return src[start:start + m.start()]
    return src[start:]


def form_markers(src: str) -> list[str]:
    """ids and classes of the blocks that hold the order form: blocks hidden at load (inline) and, since a form can be
    hidden by the stylesheet (10398: #order), the form's own id."""
    # scripts, styles and comments blanked out (same length): HTML templates inside scripts break the nesting count
    src = re.sub(r"<(script|style)\b.*?</\1\s*>|<!--.*?-->", lambda m: " " * len(m.group(0)), src, flags=re.S | re.I)
    marks = []
    for m in re.finditer(r"<(section|div|form)\b([^>]*)>", src, re.I):
        attrs = m.group(2)
        if not re.search(r"display:\s*none|\shidden[\s>=]", attrs):
            continue
        if m.group(1).lower() != "form" and "<form" not in _inner(src, m.end(), m.group(1)).lower():
            continue
        marks += re.findall(r'\bid="([^"]+)"', attrs)
        for cls in re.findall(r'\bclass="([^"]+)"', attrs):
            marks += [c for c in cls.split() if len(c) > 3]
    for f in re.finditer(r"<form\b([^>]*)>", src, re.I):
        # the form's own id only: showing a block around a CSS-hidden form does not show the form
        # (10398: closeOrderPopup shows #container_video, the form #order inside it stays hidden until showOrder)
        marks += re.findall(r'\bid="([^"]+)"', f.group(1))
    return list(dict.fromkeys(marks))


def _mark_re(mk: str) -> str:
    return rf"(?<![\w-]){re.escape(mk)}(?![\w-])"


def shows_form(body: str, markers: list[str]) -> bool:
    """The function makes a form block visible: the show operation is applied to that block itself, directly
    ($('#order').fadeIn()) or through a variable (t=querySelector('.section-form'); t.style.display='block'). A function
    that hides the form and shows something else (10398: closeOrderPopup shows the video container) does not count."""
    for mk in markers:
        for m in re.finditer(_mark_re(mk), body):
            if SHOW_RE.search(re.split(r"[;\n]", body[m.end():m.end() + 250], maxsplit=1)[0]):
                return True
        for v in re.findall(rf"({NAME})\s*=\s*[^;\n=]*?[\"'`][#.]?{re.escape(mk)}[\"'`]", body):
            for u in re.finditer(rf"(?<![\w$.]){re.escape(v)}(?![\w$])", body):
                if SHOW_RE.search(re.split(r"[;\n]", body[u.start():u.start() + 200], maxsplit=1)[0]):
                    return True
    return False


# an operation that makes something visible (display set to anything but none, a "show" class, scrolling to it);
# a function that only hides the form (10398: closeOrderPopup sets display="none") is not a way to the form
SHOW_RE = re.compile(
    r"""display\s*=\s*(["'`])(?!none\1)[^"'`]*\1"""
    r"""|classList\.(?:add|toggle)\(\s*["'`](?:show|shown|active|open|opened|visible|is-open|is-visible|is-active)["'`]"""
    r"""|classList\.remove\(\s*["'`](?:hidden|hide|d-none|is-hidden|invisible|none)["'`]"""
    r"""|\.show\(|fadeIn|slideDown|removeAttribute\(\s*["'`]hidden|scrollIntoView"""
    r"""|\.css\(\s*["'`]display["'`]\s*,\s*["'`](?!none)""")


def reveal_chains(js: str, markers: list[str]) -> list[str]:
    """Event -> function calls -> the function that shows the hidden form. Found by code, handed to the model as facts
    to check (10438: the close button calls z(!0), z calls j(), j shows .section-form)."""
    if not js or not markers:
        return []
    funcs = _functions(js)
    shows = {n for n, b in funcs.items() if shows_form(b, markers)}
    if not shows:
        return []
    graph = {n: _calls(b, funcs) - {n} for n, b in funcs.items()}

    def path_to_show(start: str) -> list[str] | None:
        seen, queue = {start}, [[start]]
        while queue:
            p = queue.pop(0)
            if p[-1] in shows:
                return p
            if len(p) > 5:
                continue
            for nxt in sorted(graph.get(p[-1], ())):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(p + [nxt])
        return None

    def target(var: str) -> str:
        m = re.search(rf"(?<![\w$.]){re.escape(var)}\s*=\s*(?:document\.)?{NAME}\s*\(([^)]*)\)", js)
        quoted = re.findall(r"[\"'`]([^\"'`]+)[\"'`]", m.group(1)) if m else []
        return " ".join(quoted) or var

    out = []
    for event, where, pos in bindings(js):
        rest = js[pos:pos + 4000]
        h = re.match(rf"({NAME})\s*[,)]", rest)
        if h:
            starts = [h.group(1)] if h.group(1) in funcs else []
        else:
            b = re.match(rf"(?:async\s*)?(?:function\s*\([^)]*\)|\([^)]*\)\s*=>|{NAME}\s*=>)\s*\{{", rest)
            if not b:
                continue
            body, _ = _block(rest, b.end() - 1)
            starts = sorted(_calls(body, funcs))
        for st in starts:
            p = path_to_show(st)
            if p:
                where_txt = target(where) + f"» ({where})" if re.fullmatch(NAME, where) else where + "»"
                out.append(f"{event} на «{where_txt}: {'' if h else 'обработчик → '}" + " → ".join(f"{x}()" for x in p)
                           + " (показывает скрытую форму)")
                break
    return list(dict.fromkeys(out))[:10]


def bindings(js: str) -> list[tuple[str, str, int]]:
    """(event, element, position of the handler) for the usual ways to bind an event:
    el.addEventListener('click', h), document.getElementById('play').addEventListener(...), $('#popup').on('click', h),
    $('#popup').click(h), and a jQuery chain like $('#video').on('timeupdate', ...).on('ended', showOrder)."""
    out = []
    sel = r"[\"'`]([^\"'`]+)[\"'`]"
    for m in re.finditer(rf"(?<![\w$.])({NAME})\.addEventListener\(\s*[\"'](\w+)[\"']\s*,\s*", js):
        out.append((m.group(2), m.group(1), m.end()))
    for m in re.finditer(rf"document\.(?:getElementById|querySelector)\(\s*{sel}\s*\)\s*\.addEventListener\(\s*[\"'](\w+)[\"']\s*,\s*", js):
        out.append((m.group(2), m.group(1), m.end()))
    jq = list(re.finditer(rf"(?:\$|jQuery)\(\s*{sel}\s*\)\s*\.(?:on\(\s*[\"'](\w+)[\"']\s*,\s*|(click|dblclick|touchend)\(\s*(?=[\w$(]))", js))
    for m in jq:
        out.append((m.group(2) or m.group(3), m.group(1), m.end()))
    for m in re.finditer(r"\}\s*\)\s*\.on\(\s*[\"'](\w+)[\"']\s*,\s*", js):
        prev = [x for x in jq if x.start() < m.start()]          # the chain continues the last $(...) before it
        out.append((m.group(1), prev[-1].group(1) if prev else "?", m.end()))
    return sorted(out, key=lambda x: x[2])


def _video_tag(src: str) -> str:
    m = re.search(r"<video\b[^>]*>", src, re.I)
    return m.group(0) if m else ""


def chain_trigger(chain: str) -> str:
    """Kind of path by the event and the element only: function names say nothing («closeOrderPopup» on page load)."""
    head = chain.split(":", 1)[0].lower()
    event = head.split(" ", 1)[0]
    if event == "ended":
        return "video_end"
    if event in ("domcontentloaded", "load", "readystatechange"):
        return "page_load"
    if event == "timeupdate":
        return "time"
    if event == "scroll":
        return "scroll"
    if event in ("click", "touchend", "touchstart", "pointerup", "pointerdown", "mouseup"):
        if re.search(r"close|закры", head):
            return "close_video"
        if re.search(r"popup|offer|оффер|cta", head):       # the sound popup never leads to the form, so no chain for it
            return "offer_popup_click"
        if re.search(r"fakefs|backdrop|overlay|modal|shadow", head):
            return "backdrop_click"
        return "button_click"
    return "other"


def _fix(data: dict, src: str, chains: list[str] | None = None) -> dict:
    """Code-readable facts win over the model."""
    cfg = playbook.vsl_config(src)
    reveal = cfg.get("popup3Start") if isinstance(cfg.get("popup3Start"), int) else None
    trig = []
    for t in data.get("form_opens_on") or []:
        if not isinstance(t, dict):
            continue
        kind = t.get("trigger") if t.get("trigger") in TRIGGERS else "other"
        sec = t.get("sec") if isinstance(t.get("sec"), int) else None
        if kind == "time" and reveal:
            sec = reveal
        trig.append({"trigger": kind, "sec": sec, "note": str(t.get("note") or "")[:160],
                     "chain": str(t.get("chain") or "")[:200]})
    for ch in chains or []:
        # a path the code found and the model left out is still a path to the form (10438: the close button)
        kind = chain_trigger(ch)
        if not any(t["trigger"] == kind for t in trig):
            trig.append({"trigger": kind, "sec": None, "note": "найдено кодом, модель этот путь не назвала", "chain": ch[:200]})
    data["form_opens_on"] = trig[:10]
    pop = data.get("offer_popup") if isinstance(data.get("offer_popup"), dict) else {}
    if reveal:
        pop["at_sec"] = reveal
        if isinstance(cfg.get("popup3Duration"), int):
            pop["shown_for_sec"] = cfg["popup3Duration"]
    data["offer_popup"] = pop
    vt = _video_tag(src).lower()
    if vt and data.get("video_start") in (None, "", "unknown") and "autoplay" in vt:
        data["video_start"] = "autoplay_muted" if "muted" in vt else "autoplay_sound"
    if not vt and "<iframe" not in src.lower() and data.get("video_start") in (None, "", "unknown"):
        data["video_start"] = "no_video"
    data["back_button"] = "domonetka" if "{domonetka}" in src else "none"
    for k in ("summary", "sound_on"):
        data[k] = str(data.get(k) or "")[:600]
    data["other_mechanics"] = [str(x)[:200] for x in (data.get("other_mechanics") or [])][:6]
    data["metrics_notes"] = [str(x)[:300] for x in (data.get("metrics_notes") or [])][:5]
    return data


async def of(offer_id: int, src: str, files: list[dict], user_id: int | None = None) -> dict:
    """Mechanics of the page (cached per page version). Never raises: {"error": ...} when it cannot be read."""
    scripts = []
    size = 0
    for p in local_script_paths(src, files):
        try:
            body = (await keitaro.offer_file(offer_id, p))[:MAX_SCRIPT]
        except keitaro.KeitaroError:
            continue
        if size + len(body) > MAX_SCRIPTS:
            break
        size += len(body)
        scripts.append((p, body))
    inline = inline_scripts(src)
    markers = form_markers(src)
    chains = reveal_chains("\n".join(b for _, b in scripts) + "\n" + inline, markers)
    key = player_sig(src, scripts, markers)
    cached = db.one("SELECT data FROM player_mechanics WHERE sig=?", (key,))
    if cached:
        # the same player on another page: its reading holds, page facts (offer second, domonetka) are this page's
        data = _fix(db.jload(cached["data"], {}), src, chains)
        return {**data, "scripts_read": [p for p, _ in scripts], "form_reveal_chains_by_code": chains, "cached": True}
    parts = [f"<video>: {_video_tag(src) or 'нет'}", f"vsConfig: {json.dumps(playbook.vsl_config(src), ensure_ascii=False)}",
             "Скелет страницы (блоки с id, скрытые при загрузке, видео, формы, кнопки):\n" + skeleton(src),
             "Цепочки, найденные кодом (от события до показа скрытой формы):\n" + ("\n".join(chains) or "не найдено"),
             "Встроенные скрипты:\n" + readable(inline)]
    parts += [f"Файл {p}:\n{readable(b)}" for p, b in scripts]
    try:
        # medium effort with the code-found chains as facts to check: high effort took 5-6 minutes per page and timed out
        msg = await llm.chat([{"role": "system", "content": MECH_SYSTEM}, {"role": "user", "content": "\n\n".join(parts)}],
                             effort="medium", user_id=user_id, purpose="page_mechanics", max_tokens=4000, timeout=240)
        m = re.search(r"\{.*\}", msg.get("content") or "", re.S)
        data = json.loads(m.group(0)) if m else None
    except (llm.LLMError, ValueError):
        data = None
    if not isinstance(data, dict):
        return {"error": "Не получилось разобрать механику страницы по скриптам"}
    data = _fix(data, src, chains)
    db.exe("INSERT OR REPLACE INTO player_mechanics(sig, offer_id, data, created_at) VALUES (?, ?, ?, ?)",
           (key, int(offer_id), db.jdump(_page_neutral(data, src)), db.now()))
    return {**data, "scripts_read": [p for p, _ in scripts], "form_reveal_chains_by_code": chains}


def _page_neutral(data: dict, src: str) -> dict:
    """What is stored for the player: seconds that come from this page's vsConfig are left for _fix to fill per page
    (a second hardcoded in the player script, like 30 s in 10398's video1.js, belongs to the player and is kept)."""
    d = json.loads(json.dumps(data))
    if isinstance(playbook.vsl_config(src).get("popup3Start"), int):
        d["offer_popup"] = {**(d.get("offer_popup") or {}), "at_sec": None, "shown_for_sec": None}
        for t in d.get("form_opens_on") or []:
            if t.get("trigger") == "time":
                t["sec"] = None
    d.pop("back_button", None)
    return d


def player_sig(src: str, scripts: list[tuple[str, str]], markers: list[str]) -> str:
    """Identity of the player: its script files, the hidden form blocks, how the <video> starts and the shape of the inline
    scripts with numbers and texts removed (vsConfig seconds, product names and phone texts differ from page to page)."""
    vt = _video_tag(src).lower()
    shape = re.sub(r"\d+", "0", re.sub(r"([\"'`])(?:(?!\1).)*\1", "''", inline_scripts(src)))
    return _sha("|".join([VERSION, "".join(b for _, b in scripts), json.dumps(markers), str("autoplay" in vt),
                          str("muted" in vt), shape]))


_pending: dict[int, asyncio.Task] = {}


async def of_quick(offer_id: int, src: str, files: list[dict], wait: float = 100) -> dict:
    """of() without holding the answer hostage: a first reading that takes longer keeps going in the background
    and lands in the cache for the next question."""
    t = _pending.get(int(offer_id))
    if t is None or t.done():
        t = asyncio.ensure_future(of(offer_id, src, files))
        _pending[int(offer_id)] = t
    try:
        return await asyncio.wait_for(asyncio.shield(t), timeout=wait)
    except asyncio.TimeoutError:
        return {"error": "Разбор механики страницы ещё идёт (читаю скрипты плеера), спросите ещё раз через пару минут"}


def team_notes(offer_id: int) -> list[dict]:
    """What the team told the bot about this page (checked by people): wins over the automatic reading."""
    rows = db.q("SELECT note, user_id, created_at FROM offer_notes WHERE offer_id=? ORDER BY id DESC LIMIT 5", (int(offer_id),))
    return [{"note": r["note"], "at": r["created_at"][:16]} for r in rows]


def add_team_note(offer_id: int, note: str, user_id: int) -> dict:
    note = re.sub(r"\s+", " ", str(note or "")).strip()[:500]
    if len(note) < 5:
        raise ValueError("Пустое уточнение")
    db.exe("INSERT INTO offer_notes(offer_id, note, user_id, created_at) VALUES (?, ?, ?, ?)",
           (int(offer_id), note, int(user_id), db.now()))
    db.audit(user_id, "offer_note", {"offer_id": int(offer_id), "note": note[:200]})
    return {"ok": True, "offer_id": int(offer_id), "notes": team_notes(offer_id)}

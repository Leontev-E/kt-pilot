"""Telegram updates: questions in the group and in private chat, buttons for changes, access requests."""
from __future__ import annotations

import asyncio
import base64
import re
import time

import httpx

from . import access, actions, agent, analytics, bridge, config, db, digest, fbagent, fbtool, keitaro, telegram, notifications
from . import semantics as sem
from .tg_format import details_block, esc, header, human_error

SYSTEM = access.Scope(0, "owner")
_inflight: set[int] = set()
_rate: dict[int, list[float]] = {}
_confirm: dict[str, tuple[int, float]] = {}      # action_id -> (user_id, expires)
_queued: dict[int, tuple] = {}                     # user_id -> next question while one is being answered
_tasks: set[asyncio.Task] = set()
bot_id: int = 0

PAGE = 24


def help_text() -> str:
    fb = fbtool.enabled()
    return (f"<b>KT Pilot · {esc(config.settings.team_name)}</b> отвечает на вопросы о трафике и помогает "
            f"управлять трекером.\n\n"
            + (f"Как спросить: упомяните @{esc(telegram.bot_username)} или ответьте на моё сообщение. Например:\n"
               if config.settings.group_mode else "Как спросить: просто напишите мне вопрос. Например:\n")
            + 
            "• <i>какой плейсмент за 10 дней лучший по продажам?</i>\n"
            "• <i>почему вчера просел доход?</i>\n"
            "• <i>выключи слабые офферы в кампании … и дай трафик лучшему</i>\n"
            + ("• <i>сколько потратили в FB вчера и какой ROI по кампаниям?</i>\n" if fb else
               "• <i>какой ROI по моим кампаниям за неделю?</i>\n")
            + "\nКоманды: /digest сводка, /problems что требует внимания, /top лучшие связки, "
            + ("/fb аккаунты FB, " if fb else "")
            + "/actions журнал изменений, /app приложение.\n\n"
            + ("<b>Facebook-агент</b> ведёт кампании по правилам: присылает владельцу кампании в личку предложения с кнопками «Да» и «Нет», "
               "запускает и дублирует связки. Команды: /status адсеты, /proposals открытые предложения, "
               "/launch запуск, /dup дублирование, /accounts кабинеты; всё то же в приложении, раздел «Facebook».\n\n"
               if fbagent.active() else "")
            + ("<b>Facebook через FBTool</b>: /launch запуск рекламы (кабинет → кампания → креативы), "
               "/status что крутится, /proposals вопросы автопилота, /dup дублирование. Автопилот сам "
               "останавливает адсеты по правилам и присылает владельцу кампании отчёт в личку.\n\n" if bridge.enabled() else "")
            + "Изменения в трекере я только предлагаю: применяются они вашей кнопкой, с откатом.")


def intro_text() -> str:
    s = config.settings
    hour = db.get_setting("digest_hour") or str(s.digest_hour)
    return ("👋 <b>Привет! Я KT Pilot</b>, помощник баеров команды "
            f"{esc(s.team_name)}.\n\n" + help_text().split("\n\n", 1)[1]
            + f"\n\nКаждый день в {esc(hour)}:00 ({esc(s.tz)}) пришлю утреннюю сводку, а если оффер перестанет конвертить "
              "или лиды остановятся, напишу сразу.")


def where_to_ask() -> str:
    if config.settings.group_mode:
        return "Спрашивайте меня здесь или в группе команды."
    return "Спрашивайте меня здесь, в личке: напишите вопрос обычными словами."


def notify_keyboard(uid: int) -> list:
    kb = [[{"text": "Открыть KT Pilot", "web_app": {"url": telegram.webapp_url("home")}}]]
    if not config.settings.group_mode:
        on = access.notify_enabled(access.get_user(uid))
        kb.append([{"text": "🔕 Не присылать сводку и алерты" if on else "🔔 Присылать мне сводку и алерты",
                    "callback_data": f"n:{0 if on else 1}"}])
    return kb


async def notify_owners(text: str, keyboard: list | None = None) -> int:
    """DM every owner who has started the bot. Returns how many were reached."""
    ids = {int(u["tg_id"]) for u in access.owners()} | set(config.settings.owners)
    sent = 0
    for oid in ids:
        try:
            await telegram.send(oid, text, keyboard=keyboard)
            sent += 1
        except telegram.TelegramError:
            pass
    return sent


async def notify_team(text: str, keyboard: list | None = None) -> bool:
    """Administrative notices go privately; campaign notices use their own recipient context."""
    return await notifications.send(notifications.administrators(), text, keyboard)


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def ensure_identity() -> bool:
    """The bot's own name and id, asked of Telegram until it answers.

    Without them a group @mention or a reply to the bot is not recognised. On 2026-10-10 three restarts in a row hit
    a connect timeout on getMe in the container's first second, and the bot went deaf in the group for the day.
    """
    global bot_id
    if telegram.bot_username and bot_id:
        return True
    try:
        me = await telegram.api("getMe")
    except telegram.TelegramError as e:
        db.audit(None, "getme_error", {"error": str(e)})
        return False
    telegram.bot_username = me.get("username") or ""
    bot_id = int(me.get("id") or 0)
    return bool(telegram.bot_username and bot_id)


async def handle_update(u: dict) -> None:
    telegram.be_patient()          # this task only: a reply that waits two minutes beats a reply that never comes
    try:
        await ensure_identity()
        if "callback_query" in u:
            await on_callback(u["callback_query"])
        elif "message" in u:
            await on_message(u["message"])
        elif "my_chat_member" in u:
            await on_my_chat_member(u["my_chat_member"])
    except Exception as e:  # noqa: BLE001 - never crash the webhook loop
        db.audit(None, "update_error", {"error": repr(e)[:500]})


# ---------------------------------------------------------------- messages

def _addressed(msg: dict) -> tuple[bool, str]:
    text = msg.get("text") or msg.get("caption") or ""
    me = telegram.bot_username.lower()
    reply = msg.get("reply_to_message") or {}
    if reply.get("from", {}).get("id") == bot_id and bot_id:
        return True, text
    if me and f"@{me}" in text.lower():
        return True, re.sub(rf"@{re.escape(me)}\b", "", text, flags=re.I).strip()
    if text.startswith("/"):
        cmd = text.split()[0]
        if "@" not in cmd or cmd.lower().endswith("@" + me):
            return True, text
    return False, text


async def on_message(msg: dict) -> None:
    chat = msg.get("chat") or {}
    frm = msg.get("from") or {}
    if not frm or frm.get("is_bot"):
        return
    private = chat.get("type") == "private"
    gid = db.group_chat_id()
    if msg.get("migrate_to_chat_id") and gid and int(chat.get("id") or 0) == gid:
        db.set_setting("group_chat_id", str(msg["migrate_to_chat_id"]))     # group became a supergroup
        return
    if not private and (not gid or int(chat.get("id") or 0) != gid):
        return
    addressed, text = (True, msg.get("text") or msg.get("caption") or "") if private else _addressed(msg)
    if not addressed:
        return
    user = access.touch_user(frm)
    scope = access.scope_for(user["tg_id"])
    chat_id = int(chat["id"])
    mid = msg["message_id"]
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    if cmd == "/start":
        return await cmd_start(chat_id, user, scope, text, private)
    if cmd == "/help" or (not text.strip() and not msg.get("photo")):
        return await telegram.send(chat_id, help_text(), reply_to=mid)
    if not scope.active:
        return await request_access(chat_id, mid, user, private)
    if fbagent.active() and fbagent.group_command(msg, cmd):
        return await telegram.send(chat_id, f"Команды Facebook-агента работают в личке: @{esc(telegram.bot_username)}",
                                   reply_to=mid)
    if fbagent.active() and fbagent.wants(msg, cmd):
        try:
            return await fbagent.forward({"update_id": 0, "message": msg}, user, scope)
        except fbagent.AgentError:
            return await telegram.send(chat_id, "Facebook-агент сейчас недоступен, попробуйте через минуту.", reply_to=mid)
    if cmd in FB_COMMANDS and bridge.enabled():
        return await fb_command(chat_id, cmd, private, mid)
    if cmd == "/app":
        return await send_app_button(chat_id, private, "Открыть KT Pilot", "home", mid)
    if cmd in ("/digest", "/summary"):
        return await telegram.send(chat_id, await digest.summary_text(scope, "yesterday"), reply_to=mid,
                                   keyboard=[[open_button(private, "Открыть сводку", "home")]])
    if cmd == "/problems":
        return await telegram.send(chat_id, await digest.problems_text(scope), reply_to=mid)
    if cmd == "/top":
        return await telegram.send(chat_id, await digest.top_text(scope), reply_to=mid,
                                   keyboard=[[open_button(private, "Все связки", "bundles")]])
    if cmd == "/fb" and fbtool.enabled():
        return await telegram.send(chat_id, digest.fb_text(), reply_to=mid,
                                   keyboard=[[open_button(private, "Открыть FB", "fb")]])
    if cmd == "/actions":
        return await telegram.send(chat_id, await digest.actions_text(scope), reply_to=mid,
                                   keyboard=[[open_button(private, "Журнал изменений", "actions")]])
    if cmd == "/ask":
        text = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
    elif cmd:
        return await telegram.send(chat_id, "Не знаю такой команды. /help", reply_to=mid)

    # free-form question
    conv_id = None
    reply = msg.get("reply_to_message") or {}
    if reply and reply.get("from", {}).get("id") == bot_id:
        link = db.one("SELECT conv_id FROM msg_links WHERE chat_id=? AND message_id=?", (chat_id, reply["message_id"]))
        if link:
            conv_id = link["conv_id"]
        elif reply.get("text"):
            text = f"Контекст, сообщение бота:\n{reply['text'][:1500]}\n\nВопрос: {text}"
    images = await _images(msg)
    await answer_question(chat_id, mid, user, scope, text or "Разбери изображение", conv_id, private, images)


async def answer_question(chat_id: int, reply_to: int, user: dict, scope: access.Scope, text: str,
                          conv_id: str | None, private: bool, images: list[str] | None = None) -> None:
    uid = user["tg_id"]
    if uid in _inflight:
        # do not drop the question: answer it right after the current one (the latest one wins)
        _queued[uid] = (chat_id, reply_to, user, scope, text, conv_id, private, images)
        await telegram.send(chat_id, "Принял, отвечу сразу после текущего вопроса.", reply_to=reply_to)
        return
    hits = [t for t in _rate.get(uid, []) if t > time.time() - 3600]
    if len(hits) >= 40:
        await telegram.send(chat_id, "Слишком много вопросов за час, передохните немного.", reply_to=reply_to)
        return
    _rate[uid] = hits + [time.time()]
    _inflight.add(uid)
    try:
        ph = await telegram.send(chat_id, "⏳ Смотрю данные…", reply_to=reply_to)
        ph_id = ph["message_id"]
        last = {"t": 0.0}

        async def progress(label: str) -> None:
            if time.time() - last["t"] < 2.5:
                return
            last["t"] = time.time()
            await telegram.typing(chat_id)
            try:
                await telegram.edit(chat_id, ph_id, f"⏳ {esc(label)}…")
            except telegram.TelegramError:
                pass

        await telegram.typing(chat_id)
        ans = await agent.ask_with_deadline(scope, user, text, surface="private" if private else "group",
                                            conv_id=conv_id, chat_id=chat_id, images=images, progress=progress)
        db.exe("INSERT OR REPLACE INTO msg_links(chat_id, message_id, conv_id, text, meta, user_id) "
               "VALUES (?, ?, ?, ?, ?, ?)",
               (chat_id, ph_id, ans.conv_id, ans.text, db.jdump({"reports": ans.reports, "actions": ans.actions,
                                                                  "clarify": ans.clarify, "private": private,
                                                                  "winner_jobs": getattr(ans, "winner_jobs", []),
                                                                  "copy_jobs": getattr(ans, "copy_jobs", [])}), uid))
        for aid in ans.actions:
            db.exe("UPDATE actions SET chat_id=?, message_id=? WHERE id=?", (chat_id, ph_id, aid))
        await render(chat_id, ph_id)
    except Exception as e:  # noqa: BLE001
        db.audit(uid, "answer_error", {"error": repr(e)[:400]})
        await telegram.send(chat_id, "Не получилось ответить: внутренняя ошибка. Уже записал, попробуйте ещё раз.",
                            reply_to=reply_to)
    finally:
        _inflight.discard(uid)
        nxt = _queued.pop(uid, None)
        if nxt:
            spawn(answer_question(*nxt))


async def render(chat_id: int, message_id: int) -> None:
    """(Re)draw an answer message from DB state: text, action statuses, buttons."""
    link = db.one("SELECT * FROM msg_links WHERE chat_id=? AND message_id=?", (chat_id, message_id))
    if not link:
        return
    meta = db.jload(link["meta"], {})
    private = bool(meta.get("private"))
    body = telegram.sanitize(link["text"] or "")
    kb: list[list[dict]] = []
    acts = [actions.get(a) for a in meta.get("actions", [])]
    acts = [a for a in acts if a]
    numbered = len(acts) > 1
    for i, a in enumerate(acts, 1):
        if not await actions.receipt_visible(a, int(chat_id) if int(chat_id) > 0 else None):
            body += "\n\nКвитанция доступна в личном журнале изменений участникам с доступом к объекту."
            continue
        d = await actions.describe(a)
        n = f" {i}" if numbered else ""
        icon = {"applied": "✅", "accepted": "📨", "failed": "⚠️", "requires_verification": "⚠️", "stale": "⚠️", "cancelled": "✖️", "expired": "⌛",
                "rolled_back": "↩️", "needs_approval": "🕓"}.get(a["status"], "📝")
        lines = "\n".join(f"   {esc(x)}" for x in d["lines"][:8])
        who = ""
        if a["status"] == "applied" and a.get("applied_by"):
            who = f", {esc(access.display_name(access.get_user(a['applied_by'])))}"
        err = f"\n{human_error(a['error'])}" if a.get("error") and a["status"] in ("failed", "stale") else ""
        if a["status"] == "requires_verification":
            err = "\n" + esc(actions.verification_message(a))
        body += f"\n\n{icon} <b>Изменение{n}:</b> {esc(d['title'])}\n{lines}\n   <i>{esc(d['status_label'])}{who}</i>{err}"
        conf = _confirm.get(a["id"])
        if not d["can_apply"] and a["status"] in ("pending", "needs_approval", "approved"):
            continue
        if a["status"] == "pending" and conf and conf[1] > time.time():
            kb.append([{"text": f"Да, применить{n}", "callback_data": f"a:{a['id']}:yes"},
                       {"text": "Нет", "callback_data": f"a:{a['id']}:back"}])
        elif a["status"] == "pending":
            kb.append([{"text": f"✅ Применить{n}", "callback_data": f"a:{a['id']}:ok"},
                       {"text": f"✖ Отмена{n}", "callback_data": f"a:{a['id']}:no"}])
        elif a["status"] == "needs_approval":
            kb.append([{"text": f"👍 Одобрить{n}", "callback_data": f"a:{a['id']}:approve"},
                       {"text": f"👎 Отклонить{n}", "callback_data": f"a:{a['id']}:no"}])
        elif d["has_rollback_receipt"]:
            kb.append([{"text": f"Квитанция отката{n}", "callback_data": f"a:{a['id']}:receipt"}])
        elif a["status"] == "applied" and not a.get("rollback_of") and d["can_rollback"]:
            kb.append([{"text": f"↩ Откатить{n}", "callback_data": f"a:{a['id']}:undo"}])
    clar = meta.get("clarify")
    if clar and not meta.get("clarified"):
        row = []
        for i, o in enumerate(clar.get("options", [])[:6]):
            row.append({"text": o[:40], "callback_data": f"c:{message_id}:{i}"})
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
    if meta.get("alert") and not meta.get("explained"):
        kb.append([{"text": "🔎 Разобрать", "callback_data": f"p:{message_id}"}])
    reports = meta.get("reports") or []
    if reports:
        btn = open_button(private, "📊 Открыть отчёт", f"r_{reports[-1]}")
        if btn:
            kb.append([btn])
    elif acts:
        btn = open_button(private, "📋 Журнал изменений", "actions")
        if btn:
            kb.append([btn])
    if meta.get("winner_jobs"):
        from .api import _winner_refs
        for job in _winner_refs(meta["winner_jobs"], link["user_id"])[-3:]:
            btn = open_button(private, "🚀 Открыть запуск из ИИ", "winnerlaunch_" + job["id"])
            if btn:
                kb.append([btn])
    if meta.get('copy_jobs'):
        from .api import _copy_refs
        for job in _copy_refs(meta['copy_jobs'],link['user_id'])[-3:]:
            btn = open_button(private,'Открыть копирование кампании','campaigncopy_'+job['id'])
            if btn:
                kb.append([btn])
    await telegram.edit(chat_id, message_id, body, kb)


FB_COMMANDS = ("/launch", "/status", "/proposals", "/dup")


async def fb_command(chat_id: int, cmd: str, private: bool, mid: int):
    """Facebook in the bot, through FBTool: the launch and the autopilot open in the Mini App, the rest is text."""
    from . import autopilot
    if cmd == "/launch":
        return await telegram.send(
            chat_id, "🚀 <b>Запуск рекламы</b>\nВыберите кабинет, кампанию Keitaro и креативы - ссылку, гео и пиксель "
            "кабинета я подставлю сам. Каждый креатив станет кампанией 1-3-1, её сразу возьмёт автопилот.",
            reply_to=mid, keyboard=[[open_button(private, "Запустить рекламу", "launch")]])
    if cmd == "/proposals":
        pending = db.q("SELECT * FROM fb_proposals WHERE status='pending' ORDER BY created_at")
        if not pending:
            return await telegram.send(chat_id, "Вопросов от автопилота нет: всё, что требует вашего «Да», "
                                                "придёт сюда само.", reply_to=mid)
        for p in pending:
            await telegram.send(chat_id, autopilot._message(p), keyboard=autopilot.keyboard(p["id"]))
        return None
    text = autopilot.status_text(duplication=cmd == "/dup")
    return await telegram.send(chat_id, text, reply_to=mid,
                               keyboard=[[open_button(private, "Открыть автопилот", "autopilot")]])


def open_button(private: bool, label: str, start: str) -> dict | None:
    if private:
        url = telegram.webapp_url(start)
        return {"text": label, "web_app": {"url": url}} if config.settings.public_url else None
    url = telegram.app_link(start)
    return {"text": label, "url": url} if url else None


async def send_app_button(chat_id: int, private: bool, label: str, start: str, reply_to: int | None = None):
    btn = open_button(private, label, start)
    if not btn:
        return await telegram.send(chat_id, "Публичный адрес приложения (PUBLIC_URL) ещё не настроен.", reply_to=reply_to)
    text = "Откройте приложение кнопкой ниже." if private else "Приложение откроется в личке с ботом."
    return await telegram.send(chat_id, text, reply_to=reply_to, keyboard=[[btn]])


async def cmd_start(chat_id: int, user: dict, scope: access.Scope, text: str, private: bool) -> None:
    payload = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else "home"
    if payload.startswith("inv_") and private:
        ok, msg = access.use_invite(payload[4:], {"id": user["tg_id"], "username": user.get("username"),
                                                  "first_name": user.get("first_name"),
                                                  "last_name": user.get("last_name")})
        if not ok:
            await telegram.send(chat_id, esc(msg))
            return
        u = access.get_user(user["tg_id"])
        try:
            names = await keitaro.group_names()
        except keitaro.KeitaroError:
            names = {}
        groups = ", ".join(access.group_label(g, names.get(g, str(g))) for g in u["groups"])
        btn = open_button(True, "Открыть KT Pilot", "home")
        await telegram.send(chat_id, f"Готово, {esc(u.get('first_name') or '')}! Ваша роль в KT Pilot: "
                                     f"<b>{esc(msg)}</b>{', группы: ' + esc(groups) if groups and u['role'] != 'owner' else ''}.\n"
                                     f"{where_to_ask()}",
                            keyboard=[[btn]] if btn else None)
        await notify_team(f"🔑 {esc(access.display_name(u))} подключился к KT Pilot по приглашению: {esc(msg)}"
                          f"{', ' + esc(groups) if groups and u['role'] != 'owner' else ''}.")
        return
    if not scope.active:
        await request_access(chat_id, None, user, private)
        return
    labels = {"home": "Открыть KT Pilot", "app": "Открыть KT Pilot", "bundles": "Открыть связки",
              "actions": "Открыть журнал", "fb": "Открыть FB"}
    label = "Открыть отчёт" if payload.startswith("r_") else labels.get(payload, "Открыть KT Pilot")
    btn = open_button(True, label, payload)
    await telegram.send(chat_id, f"Привет, {esc(user.get('first_name') or '')}! Всё самое подробное в приложении.",
                        keyboard=[[btn]] if btn else None)


async def request_access(chat_id: int, reply_to: int | None, user: dict, private: bool) -> None:
    await telegram.send(chat_id, "У вас пока нет доступа к KT Pilot. Заявку получили овнеры, после одобрения "
                                 "я напишу вам в личку" + ("" if private else " (для этого нажмите /start в чате со мной)")
                                 + ".", reply_to=reply_to)
    if user.get("asked_access"):
        return
    db.exe("UPDATE users SET asked_access=1 WHERE tg_id=?", (user["tg_id"],))
    kb = await access_keyboard(user)
    who = esc(access.display_name(user))
    text = f"🔑 <b>{who}</b> просит доступ к KT Pilot {esc(config.settings.team_name)}. Выберите роль:"
    reached = await notify_owners(text, kb)
    gid = db.group_chat_id()
    if gid and (db.setting_bool("access_requests_in_group") or not reached):
        await telegram.send(gid, text + "\n<i>Нажать может только овнер.</i>", keyboard=kb)


def _norm(s: str) -> str:
    import re as _re
    return _re.sub(r"[^a-zа-я0-9]+", "", (s or "").lower())


async def suggest_groups(user: dict, limit: int = 3) -> list[dict]:
    """Groups whose code looks like this person's name or username."""
    try:
        groups = await keitaro.campaign_groups() or []
    except keitaro.KeitaroError:
        groups = []
    own = access.owner_groups()
    words = [_norm(w) for w in f"{user.get('username') or ''} {user.get('first_name') or ''} "
                                f"{user.get('last_name') or ''}".replace("_", " ").split()]
    words = [w for w in words if w]
    out = []
    for g in groups:
        code = _norm(g["name"])
        if len(code) < 2 or int(g["id"]) in own:
            continue
        if any(w == code or w.startswith(code) or (len(w) >= 3 and code.startswith(w)) for w in words):
            out.append(g)
    return out[:limit]


async def access_keyboard(user: dict) -> list:
    uid = user["tg_id"]
    kb = [[{"text": f"Баер {g['name']}", "callback_data": f"r:{uid}:buyer:{g['id']}"}]
          for g in await suggest_groups(user)]
    kb.append([{"text": "Баер… выбрать группу", "callback_data": f"gp:{uid}:buyer:0"},
               {"text": "Тимлид…", "callback_data": f"gp:{uid}:lead:0"}])
    kb.append([{"text": "Наблюдатель…", "callback_data": f"gp:{uid}:viewer:0"},
               {"text": "Овнер (всё)", "callback_data": f"r:{uid}:owner:all"}])
    kb.append([{"text": "Отклонить", "callback_data": f"r:{uid}:pending:none"}])
    return kb


async def group_picker(uid: int, role: str, page: int) -> list:
    try:
        raw_groups = await keitaro.campaign_groups() or []
    except keitaro.KeitaroError:
        raw_groups = []
    groups = sorted(raw_groups, key=lambda g: g["name"].lower())
    if role == "buyer":
        own = access.owner_groups()
        groups = [g for g in groups if int(g["id"]) not in own]
    pages = max(1, (len(groups) + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    chunk = groups[page * PAGE:(page + 1) * PAGE]
    kb = [[{"text": g["name"][:24], "callback_data": f"r:{uid}:{role}:{g['id']}"} for g in chunk[i:i + 3]]
          for i in range(0, len(chunk), 3)]
    nav = []
    if page > 0:
        nav.append({"text": "◀", "callback_data": f"gp:{uid}:{role}:{page - 1}"})
    if pages > 1:
        nav.append({"text": f"{page + 1} из {pages}", "callback_data": "noop"})
    if page < pages - 1:
        nav.append({"text": "▶", "callback_data": f"gp:{uid}:{role}:{page + 1}"})
    if nav:
        kb.append(nav)
    if role in ("lead", "viewer"):
        kb.append([{"text": "Все группы", "callback_data": f"r:{uid}:{role}:all"}])
    kb.append([{"text": "← Назад", "callback_data": f"gb:{uid}"}])
    return kb


async def on_my_chat_member(m: dict) -> None:
    """An owner adds the bot to a group: that group becomes the team group."""
    chat = m.get("chat") or {}
    frm = m.get("from") or {}
    status = (m.get("new_chat_member") or {}).get("status")
    if chat.get("type") not in ("group", "supergroup"):
        return
    cid = int(chat["id"])
    if status in ("member", "administrator") and not config.settings.group_mode:
        # this bot works only in private chats: leave any group it was added to
        adder = access.touch_user(frm) if frm.get("id") else None
        try:
            await telegram.api("leaveChat", chat_id=cid)
        except telegram.TelegramError:
            pass
        await notify_owners(f"{esc(access.display_name(adder))} добавил меня в группу «{esc(chat.get('title'))}». "
                            f"KT Pilot {esc(config.settings.team_name)} работает только в личке, поэтому я вышел из группы.")
        return
    if status in ("member", "administrator"):
        if cid == db.group_chat_id():
            if status == "administrator":
                await telegram.send(cid, "Спасибо, теперь я вижу упоминания и ответы в группе.")
            return
        adder = access.touch_user(frm) if frm.get("id") else None
        if not adder or not access.scope_for(adder["tg_id"]).all:
            await notify_owners(f"⚠️ {esc(access.display_name(adder))} добавил меня в группу «{esc(chat.get('title'))}», "
                                f"но он не овнер, поэтому группу я не подключил.")
            return
        db.set_setting("group_chat_id", str(cid))
        db.set_setting("group_title", chat.get("title") or "")
        db.audit(adder["tg_id"], "group_bound", {"chat": cid, "title": chat.get("title")})
        text = intro_text()
        if status == "member":
            text += ("\n\n<i>Чтобы я видел обращения по @упоминанию, сделайте меня администратором группы "
                     "(права можно не давать). Команды и ответы на мои сообщения работают и так.</i>")
        await telegram.send(cid, text, keyboard=[[{"text": "Открыть KT Pilot", "url": telegram.app_link("app")}]])
    elif status in ("left", "kicked") and cid == db.group_chat_id():
        db.set_setting("group_chat_id", "0")
        await notify_owners(f"Меня убрали из группы «{esc(chat.get('title'))}». "
                            f"Личные уведомления по кампаниям продолжают работать.")


async def _images(msg: dict) -> list[str]:
    """Photos -> data URLs (the bot token must never leave our server inside a file URL)."""
    photos = msg.get("photo") or []
    doc = msg.get("document") or {}
    file_id = photos[-1]["file_id"] if photos else (doc.get("file_id") if str(doc.get("mime_type", ""))
                                                    .startswith("image/") else None)
    if not file_id:
        return []
    try:
        info = await telegram.api("getFile", file_id=file_id)
        if int(info.get("file_size") or 0) > 8_000_000:
            return []
        proxy = (config.settings.telegram_proxy or None) if telegram.transport is None else None
        url = f"https://api.telegram.org/file/bot{config.settings.bot_token}/{info['file_path']}"
        async with httpx.AsyncClient(timeout=60, transport=telegram.transport, proxy=proxy) as c:
            r = await c.get(url)
        mime = "image/png" if info["file_path"].lower().endswith(".png") else "image/jpeg"
        return [f"data:{mime};base64," + base64.b64encode(r.content).decode()]
    except (telegram.TelegramError, httpx.HTTPError, KeyError):
        return []


# ---------------------------------------------------------------- buttons

async def on_callback(cq: dict) -> None:
    data = cq.get("data") or ""
    frm = cq.get("from") or {}
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    mid = msg.get("message_id")
    user = access.touch_user(frm)
    uid = user["tg_id"]
    parts = data.split(":")
    if parts[0] == "prop" and fbagent.enabled():
        scope = access.scope_for(uid)
        if not scope.active:
            return await telegram.answer_callback(cq["id"], "Доступа пока нет", True)
        try:
            return await fbagent.forward({"update_id": 0, "callback_query": cq}, user, scope)
        except fbagent.AgentError:
            return await telegram.answer_callback(cq["id"], "Facebook-агент сейчас недоступен, попробуйте через минуту", True)
    if parts[0] == "fr" and len(parts) == 3:
        await _autopilot_button(cq, parts[1], parts[2], uid, chat_id, mid)
    elif parts[0] == "a" and len(parts) == 3:
        await _action_button(cq, parts[1], parts[2], uid, chat_id, mid)
    elif parts[0] == "c" and len(parts) == 3:
        try:
            c_mid, c_idx = int(parts[1]), int(parts[2])
        except ValueError:
            return await telegram.answer_callback(cq["id"])
        await _clarify_button(cq, c_mid, c_idx, user, chat_id)
    elif parts[0] == "r" and len(parts) == 4:
        try:
            target_uid = int(parts[1])
        except ValueError:
            return await telegram.answer_callback(cq["id"])
        await _role_button(cq, target_uid, parts[2], parts[3], uid, chat_id, mid)
    elif parts[0] == "p" and len(parts) == 2:
        try:
            p_mid = int(parts[1])
        except ValueError:
            return await telegram.answer_callback(cq["id"])
        await _explain_button(cq, p_mid, user, chat_id)
    elif parts[0] == "n" and len(parts) == 2:
        access.set_notify(uid, parts[1] == "1")
        await telegram.answer_callback(cq["id"], "Буду присылать сводку и алерты" if parts[1] == "1"
                                       else "Больше не присылаю сводку и алерты")
        try:
            await telegram.api("editMessageReplyMarkup", chat_id=chat_id, message_id=mid,
                               reply_markup={"inline_keyboard": notify_keyboard(uid)})
        except telegram.TelegramError:
            pass
    elif parts[0] in ("gp", "gb") and len(parts) >= 2:
        if not access.scope_for(uid).all:
            return await telegram.answer_callback(cq["id"], "Выдать роль может только овнер", True)
        try:
            target_uid = int(parts[1])
            page_idx = int(parts[3]) if parts[0] == "gp" and len(parts) == 4 else 0
        except ValueError:
            return await telegram.answer_callback(cq["id"])
        target = access.get_user(target_uid) or {"tg_id": target_uid}
        kb = await (group_picker(target_uid, parts[2], page_idx) if parts[0] == "gp" and len(parts) == 4
                    else access_keyboard(target))
        await telegram.answer_callback(cq["id"])
        try:
            await telegram.api("editMessageReplyMarkup", chat_id=chat_id, message_id=mid,
                               reply_markup={"inline_keyboard": kb})
        except telegram.TelegramError:
            pass
    else:
        await telegram.answer_callback(cq["id"])


async def _autopilot_button(cq, pid: str, op: str, uid: int, chat_id, mid) -> None:
    """п. 5: «Да», «Нет», «Подожди», «Проверь позже» under an autopilot proposal."""
    from . import autopilot
    await telegram.answer_callback(cq["id"], "Принято" if op == "yes" else "")
    base = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,)) or {}

    async def progress(text: str) -> None:            # show at once that the press was taken, buttons gone
        await telegram.edit(chat_id, mid, autopilot._message(base, text))
    try:
        line = await autopilot.answer(pid, op, uid, on_claimed=progress)
    except autopilot.AutopilotError as e:
        p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,)) or {}
        if p.get("status") == "pending":              # given back: put the buttons back
            try:
                await telegram.edit(chat_id, mid, autopilot._message(p, f"⚠ {esc(str(e))}"),
                                    keyboard=autopilot.keyboard(pid))
            except telegram.TelegramError:
                pass
        return await telegram.send(chat_id, f"⚠ {esc(str(e))}", reply_to=mid) if p.get("status") == "pending" \
            else None
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,)) or {}
    try:
        await telegram.edit(chat_id, mid, autopilot._message(p, line))
    except telegram.TelegramError:
        await telegram.send(chat_id, line, reply_to=mid)


async def _action_button(cq, aid: str, op: str, uid: int, chat_id, mid) -> None:
    a = actions.get(aid)
    if not a:
        return await telegram.answer_callback(cq["id"], "Изменение не найдено", True)
    if op in ("ok", "yes", "undo", "back"):
        err = actions.check_can_confirm(a, uid)
        if err:
            return await telegram.answer_callback(cq["id"], err, True)
    if op == "ok":
        if a["status"] != "pending":
            return await telegram.answer_callback(cq["id"], "Уже обработано")
        if actions.needs_approval(a, uid):
            try:
                actions.mark(aid, "needs_approval", uid)
            except actions.ActionError as e:
                return await telegram.answer_callback(cq["id"], str(e), True)
            await telegram.answer_callback(cq["id"], "Нужно одобрение тимлида или овнера")
            await render(chat_id, mid)
            await _notify_approvers(a)
            return
        _confirm[aid] = (uid, time.time() + 90)
        await telegram.answer_callback(cq["id"], "Подтвердите ещё раз")
        return await render(chat_id, mid)
    if op == "back":
        _confirm.pop(aid, None)
        await telegram.answer_callback(cq["id"])
        return await render(chat_id, mid)
    if op == "yes":
        conf = _confirm.pop(aid, None)
        if not conf or conf[0] != uid or conf[1] < time.time():
            await telegram.answer_callback(cq["id"], "Подтверждение устарело, нажмите «Применить» ещё раз", True)
            return await render(chat_id, mid)
        await telegram.answer_callback(cq["id"], "Применяю…")
        try:
            res = await actions.apply(aid, uid)
        except actions.ActionError as e:
            await telegram.answer_callback(cq["id"], str(e), True)
            res = None
        await render(chat_id, mid)
        if res and res["status"] in {"applied", "accepted"}:
            await _announce(res, uid, chat_id, mid)
            await offer_copy_followup(res, uid, chat_id, private=int(chat_id or 0) != db.group_chat_id())
        return
    if op == "approve":
        sc = access.scope_for(uid)
        if not sc.can_approve or not sc.allows_group(a.get("group_id")):
            return await telegram.answer_callback(cq["id"], "Одобрить может тимлид или овнер", True)
        if a["status"] not in ("needs_approval", "pending"):
            return await telegram.answer_callback(cq["id"], "Уже обработано")
        try:
            actions.mark(aid, "approved", uid)
            res = await actions.apply(aid, uid)
        except actions.ActionError as e:
            return await telegram.answer_callback(cq["id"], str(e), True)
        await telegram.answer_callback(cq["id"], actions.verification_message(res) if res["status"] == "requires_verification"
                                       else ("Принято Булкой" if res["status"] == "accepted" else "Одобрено"),
                                       res["status"] == "requires_verification")
        await _rerender_action(res or actions.get(aid))
        if res and res["status"] in {"applied", "accepted"}:
            await _announce(res, uid, chat_id, mid)
            await offer_copy_followup(res, int(res["created_by"] or uid), res.get("chat_id") or chat_id,
                                      private=int(res.get("chat_id") or chat_id or 0) != db.group_chat_id())
        return
    if op == "no":
        sc = access.scope_for(uid)
        if int(a["created_by"] or 0) not in (0, uid) and not sc.can_approve:
            return await telegram.answer_callback(cq["id"], "Отменить может автор, тимлид или овнер", True)
        if a["status"] not in ("pending", "needs_approval", "approved"):
            return await telegram.answer_callback(cq["id"], "Уже обработано")
        try:
            await actions.cancel(aid, uid)
        except actions.ActionError as e:
            return await telegram.answer_callback(cq["id"], str(e), True)
        await telegram.answer_callback(cq["id"], "Отменено")
        return await _rerender_action(actions.get(aid))
    if op in ("undo", "receipt"):
        try:
            res = await (actions.rollback(aid, uid) if op == "undo" else actions.rollback_receipt(aid, uid))
        except actions.ActionError as e:
            return await telegram.answer_callback(cq["id"], str(e), True)
        await telegram.answer_callback(cq["id"], actions.undo_feedback(res), res["status"] == "requires_verification")
        await render(chat_id, mid)


async def offer_copy_followup(a: dict, uid: int, chat_id=None, private: bool = True) -> None:
    """After a copy of an offer is created: tell the new number and offer to add it as a split (buttons in Telegram)."""
    new = (a.get("after") or {})
    if a.get("kind") != "offer_copy" or not new.get("offer_id"):
        return
    nid, oid = int(new["offer_id"]), int(a["payload"]["offer_id"])
    plain = (f"Готово: копия оффера создана, новый оффер #{nid} «{new.get('name')}». Оригинал #{oid} не менялся. "
             f"Добавить оффер #{nid} сплитом в кампанию, где крутится оригинал?")
    if a.get("conv_id"):
        agent.add_message(a["conv_id"], "assistant", plain)
    if not chat_id:
        return
    text = (f"✅ Готово: копия оффера создана, новый оффер <code>#{nid}</code> «{esc(new.get('name') or '')}».\n"
            f"Оригинал <code>#{oid}</code> не менялся.\n\nДобавить оффер <code>#{nid}</code> сплитом в кампанию, где крутится оригинал?")
    try:
        m = await telegram.send(int(chat_id), text)
    except telegram.TelegramError:
        return
    options = [f"Да, добавь оффер #{nid} сплитом к #{oid}", "Нет, не надо"]
    db.exe("INSERT OR REPLACE INTO msg_links(chat_id, message_id, conv_id, text, meta, user_id) VALUES (?,?,?,?,?,?)",
           (int(chat_id), m["message_id"], a.get("conv_id"), text,
            db.jdump({"clarify": {"question": text, "options": options}, "private": private}), uid))
    await render(int(chat_id), m["message_id"])


async def _rerender_action(a: dict | None) -> None:
    if a and a.get("chat_id") and a.get("message_id"):
        await render(int(a["chat_id"]), int(a["message_id"]))


async def _announce(a: dict, uid: int, chat_id, mid) -> None:
    """Tell the campaign owner privately when another chat initiated a change."""
    targets = (await notifications.keitaro_targets(int(a['campaign_id'])) if a.get('campaign_id') else
               notifications.targets({'created_by': a.get('created_by')}))
    targets.discard(int(chat_id or 0))
    targets = {target for target in targets if await actions.receipt_visible(a, target)}
    if not targets:
        return
    d = await actions.describe(a)
    lines = "\n".join(f"• {esc(x)}" for x in d["lines"][:8])
    accepted = a["status"] == "accepted"
    text = (header('📨' if accepted else '✅', 'Принято Булкой' if accepted else 'Изменение применено',
                   f"{access.display_name(access.get_user(uid))}: {d['title']}")
            + '\n' + details_block([esc(x) for x in d['lines'][:8]]))
    await notifications.send(targets, text)


async def _notify_approvers(a: dict) -> None:
    d = await actions.describe(a)
    text = (header('🕓', 'Нужно одобрение', d['title'])
            + '\n' + details_block([esc(x) for x in d['lines'][:8]])
            + (f"\n<i>{esc(a.get('reason') or '')}</i>" if a.get('reason') else ''))
    owners = await notifications.keitaro_targets(int(a.get('campaign_id') or 0))
    targets = {uid for uid in owners if access.scope_for(uid).can_approve}
    if not targets:
        targets = {int(u['tg_id']) for u in db.q("SELECT tg_id FROM users WHERE role IN ('owner','lead')")
                   if access.scope_for(u['tg_id']).allows_group(a.get('group_id'))}
    for target in targets:
        try:
            m = await telegram.send(target, text)
        except telegram.TelegramError:
            continue
        db.exe("INSERT OR REPLACE INTO msg_links(chat_id, message_id, conv_id, text, meta, user_id) VALUES (?,?,?,?,?,?)",
               (target, m["message_id"], a.get("conv_id"), "Запрос на изменение",
                db.jdump({"actions": [a["id"]], "private": True}), a["created_by"]))
        db.exe("UPDATE actions SET chat_id=?, message_id=? WHERE id=?", (target, m["message_id"], a["id"]))
        await render(target, m["message_id"])


async def _clarify_button(cq, message_id: int, idx: int, user: dict, chat_id) -> None:
    link = db.one("SELECT * FROM msg_links WHERE chat_id=? AND message_id=?", (chat_id, message_id))
    if not link:
        return await telegram.answer_callback(cq["id"])
    if link.get("user_id") and int(link["user_id"]) != user["tg_id"]:
        return await telegram.answer_callback(cq["id"], "Этот вопрос задавал другой участник", True)
    meta = db.jload(link["meta"], {})
    opts = (meta.get("clarify") or {}).get("options") or []
    if idx < 0 or idx >= len(opts) or meta.get("clarified"):
        return await telegram.answer_callback(cq["id"])
    meta["clarified"] = True
    db.exe("UPDATE msg_links SET meta=? WHERE chat_id=? AND message_id=?", (db.jdump(meta), chat_id, message_id))
    await telegram.answer_callback(cq["id"], opts[idx][:180])
    await render(chat_id, message_id)
    scope = access.scope_for(user["tg_id"])
    await answer_question(chat_id, message_id, user, scope, opts[idx], link["conv_id"], bool(meta.get("private")))


async def _explain_button(cq, message_id: int, user: dict, chat_id) -> None:
    link = db.one("SELECT * FROM msg_links WHERE chat_id=? AND message_id=?", (chat_id, message_id))
    scope = access.scope_for(user["tg_id"])
    if not link or not scope.active:
        return await telegram.answer_callback(cq["id"], "Нет доступа" if link else "", bool(link))
    meta = db.jload(link["meta"], {})
    p = meta.get("alert") or {}
    meta["explained"] = True
    db.exe("UPDATE msg_links SET meta=? WHERE chat_id=? AND message_id=?", (db.jdump(meta), chat_id, message_id))
    await telegram.answer_callback(cq["id"], "Разбираю")
    await render(chat_id, message_id)
    q = (f"Разбери сигнал и предложи, что сделать: {p.get('title')}. {p.get('text')}"
         + (f" (кампания #{p['campaign_id']})" if p.get("campaign_id") else ""))
    await answer_question(chat_id, message_id, user, scope, q, None, bool(meta.get("private")))


async def _role_button(cq, target: int, role: str, gid: str, uid: int, chat_id, mid) -> None:
    if not access.scope_for(uid).all:
        return await telegram.answer_callback(cq["id"], "Выдать роль может только овнер", True)
    if gid in ("all", "none"):
        groups = []
    else:
        try:
            groups = [int(gid)]
        except ValueError:
            return await telegram.answer_callback(cq["id"], "Некорректная группа", True)
    if role in ("lead", "viewer") and gid == "all":
        try:
            groups = [int(g["id"]) for g in await keitaro.campaign_groups() or []]
        except keitaro.KeitaroError:
            groups = []
    try:
        u = access.set_role(target, role, groups, uid)
    except ValueError as e:
        return await telegram.answer_callback(cq["id"], str(e), True)
    await telegram.answer_callback(cq["id"], "Готово")
    try:
        names = await keitaro.group_names()
    except keitaro.KeitaroError:
        names = {}
    if role == "owner":
        gtext = "все"
    else:
        gtext = ", ".join(names.get(g, str(g)) for g in u["groups"]) or "нет"
    await telegram.edit(chat_id, mid, f"🔑 {esc(access.display_name(u))}: {esc(access.ROLES[role])}"
                                      f"{'' if role == 'pending' else ', группы: ' + esc(gtext)}. "
                                      f"Выдал {esc(access.display_name(access.get_user(uid)))}.")
    try:
        if role == "pending":
            await telegram.send(target, "Заявку на доступ к KT Pilot отклонили.")
        else:
            await telegram.send(target, f"✅ Доступ к KT Pilot {esc(config.settings.team_name)} открыт: "
                                        f"<b>{esc(access.ROLES[role])}</b>"
                                        f"{'' if role == 'owner' else ', группы: ' + esc(gtext)}.\n"
                                        f"{where_to_ask()}",
                                keyboard=notify_keyboard(target))
    except telegram.TelegramError:
        pass       # the person has not started the bot yet


# keep module references used by other modules
__all__ = ["handle_update", "spawn", "render", "answer_question", "open_button", "analytics", "fbtool", "sem"]

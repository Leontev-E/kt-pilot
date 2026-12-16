"""Minimal Telegram Bot API client and HTML helpers."""
from __future__ import annotations

import asyncio
import contextvars
import html
import re

import httpx

from . import config
from .tg_format import safe_clip_html

transport: httpx.AsyncBaseTransport | None = None
_client: httpx.AsyncClient | None = None
bot_username: str = ""
sent_log: list[dict] = []   # tests read what was sent
CONNECT_RETRIES = (1.0, 2.0, 4.0, 8.0)
# Retry longer for interactive replies when api.telegram.org is slow or throttled.
PATIENT_RETRIES = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0, 30.0, 30.0, 30.0)
_patient: contextvars.ContextVar[bool] = contextvars.ContextVar("telegram_patient", default=False)


def be_patient() -> None:
    """Calls to Telegram from the current task wait out a long run of failed connections."""
    _patient.set(True)


class TelegramError(Exception):
    pass


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        proxy = config.settings.telegram_proxy or None
        _client = httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{config.settings.bot_token}/",
                                    timeout=httpx.Timeout(40.0, connect=5.0), transport=transport,
                                    proxy=proxy if transport is None else None)
    return _client


async def reset_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


FLOOD_WAIT_MAX = 35   # «Too Many Requests: retry after N» is waited out up to this many seconds, twice at most


async def api(method: str, **params):
    """One Bot API call. A 429 is waited out as Telegram asks: on 2026-10-10 at 23:04 twenty answers to the
    deletion questions in a minute hit the group's flood limit, and one action was lost to «retry after 9»."""
    payload = {k: v for k, v in params.items() if v is not None}
    sent_log.append({"method": method, **payload})
    del sent_log[:-300]
    for attempt in range(3):
        js = await _post(method, payload)
        if js.get("ok"):
            return js.get("result")
        wait = int((js.get("parameters") or {}).get("retry_after") or 0)
        if js.get("error_code") == 429 and 0 < wait <= FLOOD_WAIT_MAX and attempt < 2:
            await asyncio.sleep(wait + 0.5)
            continue
        raise TelegramError(f"{method}: {js.get('description')}")
    raise TelegramError(f"{method}: Too Many Requests")


async def _post(method: str, payload: dict) -> dict:
    for wait in (*(PATIENT_RETRIES if _patient.get() else CONNECT_RETRIES), None):
        try:
            r = await client().post(method, json=payload)
            break
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as e:
            if wait is None:
                raise TelegramError(f"{method}: {type(e).__name__}") from None
            await asyncio.sleep(wait)
        except httpx.HTTPError as e:
            raise TelegramError(f"{method}: {type(e).__name__}") from None
    try:
        return r.json()
    except ValueError:
        raise TelegramError(f"{method}: HTTP {r.status_code}") from None


async def send(chat_id: int, text: str, reply_to: int | None = None, keyboard: list | None = None,
               thread_id: int | None = None) -> dict:
    text = safe_clip_html(no_dashes(text))
    kw = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
          "message_thread_id": thread_id,
          "reply_markup": {"inline_keyboard": keyboard} if keyboard else None}
    if reply_to:
        kw["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    try:
        return await api("sendMessage", **kw)
    except TelegramError as e:
        if "parse entities" in str(e) or "can't parse" in str(e).lower():
            kw["text"], kw["parse_mode"] = strip_tags(text), None
            return await api("sendMessage", **kw)
        raise


async def edit(chat_id: int, message_id: int, text: str, keyboard: list | None = None) -> dict | None:
    text = safe_clip_html(no_dashes(text))
    kw = {"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML",
          "link_preview_options": {"is_disabled": True},
          "reply_markup": {"inline_keyboard": keyboard} if keyboard else {"inline_keyboard": []}}
    try:
        return await api("editMessageText", **kw)
    except TelegramError as e:
        s = str(e)
        if "message is not modified" in s:
            return None
        if "parse entities" in s or "can't parse" in s.lower():
            kw["text"], kw["parse_mode"] = strip_tags(text), None
            return await api("editMessageText", **kw)
        raise


async def answer_callback(callback_id: str, text: str = "", alert: bool = False) -> None:
    try:
        await api("answerCallbackQuery", callback_query_id=callback_id, text=no_dashes(text)[:190] or None, show_alert=alert)
    except TelegramError:
        pass


async def typing(chat_id: int) -> None:
    try:
        await api("sendChatAction", chat_id=chat_id, action="typing")
    except TelegramError:
        pass


async def is_member(chat_id: int, user_id: int) -> bool:
    try:
        m = await api("getChatMember", chat_id=chat_id, user_id=user_id)
    except TelegramError:
        return False
    return (m or {}).get("status") in ("creator", "administrator", "member", "restricted")


# ---------------------------------------------------------------- links

def app_link(start: str = "") -> str:
    """Direct Mini App link if BotFather app exists, else a deep link to the bot (or public URL fallback)."""
    user = (bot_username or config.settings.bot_username or "").lstrip("@")
    if user:
        if config.settings.miniapp_short_name:
            return f"https://t.me/{user}/{config.settings.miniapp_short_name}" + (f"?startapp={start}" if start else "")
        return f"https://t.me/{user}?start={start or 'app'}"
    return webapp_url(start) if config.settings.public_url else ""


def webapp_url(start: str = "") -> str:
    return config.settings.public_url + "/" + (f"?start={start}" if start else "")


# ---------------------------------------------------------------- HTML

ALLOWED = {"b", "strong", "i", "em", "u", "s", "code", "pre", "a", "blockquote", "tg-spoiler"}
_TAG = re.compile(r"</?([a-zA-Z0-9-]+)([^>]*)>")


def esc(s) -> str:
    return html.escape("" if s is None else str(s), quote=False)


def sanitize(text: str) -> str:
    """Keep Telegram-supported tags, escape everything else, balance open tags."""
    out = []
    pos = 0
    stack: list[str] = []
    for m in _TAG.finditer(text or ""):
        out.append(html.escape(text[pos:m.start()], quote=False).replace("&amp;nbsp;", " "))
        tag = m.group(1).lower()
        closing = m.group(0).startswith("</")
        if tag == "br":
            out.append("\n")
        elif tag in ALLOWED:
            if closing:
                if tag in stack:
                    while stack:
                        t = stack.pop()
                        out.append(f"</{t}>")
                        if t == tag:
                            break
            else:
                attrs = ""
                if tag == "a":
                    href = re.search(r'href\s*=\s*"([^"]+)"', m.group(2) or "")
                    if not href or not href.group(1).startswith(("https://", "http://", "tg://")):
                        pos = m.end()
                        continue
                    attrs = f' href="{html.escape(href.group(1))}"'
                elif tag == 'blockquote' and re.search(r'\bexpandable\b', m.group(2) or ''):
                    attrs = ' expandable'
                out.append(f"<{tag}{attrs}>")
                stack.append(tag)
        elif tag in ("li",) and not closing:
            out.append("• ")
        elif tag in ("p", "div", "ul", "ol", "li", "h1", "h2", "h3", "h4", "tr") and closing:
            out.append("\n")
        pos = m.end()
    out.append(html.escape((text or "")[pos:], quote=False))
    while stack:
        out.append(f"</{stack.pop()}>")
    s = "".join(out)
    s = s.replace("&amp;lt;", "&lt;").replace("&amp;gt;", "&gt;").replace("&amp;amp;", "&amp;")
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or ""))


def clip(text: str, limit: int = 4000) -> str:
    if len(text) <= limit:
        return text
    return safe_clip_html(text, limit)


def no_dashes(s: str) -> str:
    """House style: no long dashes in texts."""
    return (s or "").replace(" \u2014 ", " - ").replace("\u2014", "-").replace(" \u2013 ", " - ").replace("\u2013", "-")

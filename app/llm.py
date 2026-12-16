"""OpenAI-compatible chat completions client with fallback model and usage accounting."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit

import httpx

from . import config, db

transport: httpx.AsyncBaseTransport | None = None

REFUSAL = re.compile(r"(I can(?:'|no)t help|I'm unable to|не могу (?:помочь|с этим)|не могу выполнить|cannot assist)",
                     re.I)
_REASONING_MODELS = re.compile(r"^(?:o[1-9]|gpt-5|deepseek-reasoner|qwq)", re.I)


class LLMError(Exception):
    pass


def is_local_base(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1", "host.docker.internal", "ollama"}


def _reasoning_effort(model: str, effort: str) -> str | None:
    s = config.settings
    explicit = (getattr(s, "llm_reasoning_effort", "") or "").strip().lower()
    if explicit:
        return None if explicit in {"off", "none", "0", "false"} else explicit
    base = (model or "").rsplit("/", 1)[-1]
    if _REASONING_MODELS.match(base):
        return effort
    return None


async def chat(messages: list[dict], tools: list[dict] | None = None, *, model: str | None = None,
               effort: str = "medium", user_id: int | None = None, purpose: str = "chat",
               max_tokens: int = 4000, timeout: float | None = None) -> dict:
    """Returns the assistant message dict. Retries once, then tries the fallback model.
    timeout: seconds per request for long one-off readings (default LLM_TIMEOUT)."""
    s = config.settings
    if not s.llm_base:
        raise LLMError("LLM URL не настроен (задайте LLM_BASE)")
    models = [model or s.llm_model]
    if s.llm_fallback_model and s.llm_fallback_model not in models:
        models.append(s.llm_fallback_model)
    last = None
    for i, m in enumerate(models):
        for attempt in range(2):
            try:
                msg = await _once(m, messages, tools, effort, user_id, purpose, max_tokens, timeout)
            except LLMError as e:
                last = e
                if "LLM_KEY" in str(e):
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if i == 0 and not msg.get("tool_calls") and REFUSAL.search(msg.get("content") or "") \
                    and len(msg.get("content") or "") < 600:
                last = LLMError("модель отказалась отвечать")
                break    # go to fallback model
            msg["_model"] = m
            return msg
    raise last or LLMError("ИИ недоступен")


async def _once(model, messages, tools, effort, user_id, purpose, max_tokens, timeout=None) -> dict:
    s = config.settings
    api_key = (s.llm_key or "").strip()
    if not api_key:
        if is_local_base(s.llm_base):
            api_key = "ollama"
        else:
            raise LLMError("Не задан API-ключ ИИ (LLM_KEY)")
    body = {"model": model, "messages": messages, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    selected_effort = _reasoning_effort(model, effort)
    if selected_effort:
        body["reasoning_effort"] = selected_effort
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout or s.llm_timeout, connect=15), transport=transport) as c:
        headers = {"Authorization": f"Bearer {api_key}", "User-Agent": "kt-pilot/1.0"}
        try:
            r = await c.post(f"{s.llm_base}/chat/completions", json=body, headers=headers)
            if (r.status_code == 400 and "reasoning_effort" in body
                    and re.search(r"reasoning_effort|unsupported|unknown_parameter|extra_forbidden", r.text, re.I)):
                retry_body = {k: v for k, v in body.items() if k != "reasoning_effort"}
                r = await c.post(f"{s.llm_base}/chat/completions", json=retry_body, headers=headers)
        except httpx.HTTPError as e:
            raise LLMError(f"LLM: {type(e).__name__}") from None
    if r.status_code >= 400:
        raise LLMError(f"LLM {r.status_code}: {r.text[:200]}")
    try:
        js = r.json()
        msg = (js.get("choices") or [])[0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise LLMError("LLM: неожиданный ответ") from None
    u = js.get("usage") or {}
    if not isinstance(u, dict):
        u = {}
    db.exe("INSERT INTO llm_usage(user_id, ts, model, prompt_tokens, completion_tokens, cost, purpose) "
           "VALUES (?, ?, ?, ?, ?, ?, ?)",
           (user_id, db.now(), model, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0),
            float(u.get("cost") or 0), purpose))
    return {"role": "assistant", "content": msg.get("content") or "", "tool_calls": msg.get("tool_calls") or []}


def spent_today(user_id: int | None = None) -> float:
    day = db.now()[:10]
    if user_id is None:
        r = db.one("SELECT COALESCE(SUM(cost),0) AS c FROM llm_usage WHERE ts >= ?", (day,))
    else:
        r = db.one("SELECT COALESCE(SUM(cost),0) AS c FROM llm_usage WHERE ts >= ? AND user_id=?", (day, user_id))
    return float((r or {}).get("c") or 0)


def budget_error(user_id: int) -> str | None:
    total = db.setting_float("daily_budget_usd", 10)
    per_user = db.setting_float("user_daily_budget_usd", 3)
    if total > 0 and spent_today() >= total:
        return "Дневной лимит ИИ для группы исчерпан. Овнер может поднять его в настройках."
    if per_user > 0 and spent_today(user_id) >= per_user:
        return "Ваш дневной лимит ИИ исчерпан. Овнер может поднять его в настройках."
    return None

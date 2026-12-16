"""Self-hosting hardening regressions: fresh install without tracker/autouploaders,
portable LLM parameters, safe callbacks, ISO timestamp parsing, and input validation.
"""
from __future__ import annotations

import json
import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, bot, config, db, keitaro, llm, notifications, telegram
from app.main import app
from tests.conftest import BUYER, OWNER, run


def _headers(user: dict) -> dict[str, str]:
    return {"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)}


def test_fresh_install_me_and_health_without_tracker(env, monkeypatch):
    access.touch_user(OWNER)
    monkeypatch.setattr(config.settings, "keitaro_url", "")
    monkeypatch.setattr(config.settings, "keitaro_key", "")
    keitaro.transport = None
    run(keitaro.reset_client())

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/api/me").status_code == 401
        r = client.get("/api/me", headers=_headers(OWNER))
        assert r.status_code == 200
        body = r.json()
        assert body["tracker_ok"] is False
        assert body["groups"] == []
        assert body["capabilities"]["tracker"] is False
        assert "llm_model" in body and "timezone" in body


def test_empty_keitaro_url_raises_keitaro_error(env, monkeypatch):
    monkeypatch.setattr(config.settings, "keitaro_url", "")
    run(keitaro.reset_client())
    with pytest.raises(keitaro.KeitaroError, match="KEITARO_URL"):
        keitaro.client()


def test_llm_reasoning_effort_only_on_reasoning_models_and_retries_on_400(env, monkeypatch):
    seen = []

    def handler(request):
        payload = json.loads(request.content)
        seen.append(payload)
        if "reasoning_effort" in payload:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: reasoning_effort"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": None})

    monkeypatch.setattr(llm, "transport", httpx.MockTransport(handler))
    monkeypatch.setattr(config.settings, "llm_key", "test-key")
    monkeypatch.setattr(config.settings, "llm_base", "https://api.openai.com/v1")
    monkeypatch.setattr(config.settings, "llm_reasoning_effort", "")

    res = run(llm.chat([{"role": "user", "content": "hi"}], model="gpt-4o-mini"))
    assert res["content"] == "ok"
    assert "reasoning_effort" not in seen[0]

    seen.clear()
    monkeypatch.setattr(config.settings, "llm_reasoning_effort", "medium")
    res2 = run(llm.chat([{"role": "user", "content": "hi"}], model="o3-mini"))
    assert res2["content"] == "ok"
    assert "reasoning_effort" in seen[0] and "reasoning_effort" not in seen[1]


def test_llm_local_ollama_allows_empty_key_and_cloud_requires_key(env, monkeypatch):
    def handler(request):
        assert request.headers["Authorization"] == "Bearer ollama"
        return httpx.Response(200, json={"choices": [{"message": {"content": "local-ok"}}], "usage": {}})

    monkeypatch.setattr(llm, "transport", httpx.MockTransport(handler))
    monkeypatch.setattr(config.settings, "llm_key", "")
    monkeypatch.setattr(config.settings, "llm_base", "http://127.0.0.1:11434/v1")
    out = run(llm.chat([{"role": "user", "content": "ping"}], model="llama3.2"))
    assert out["content"] == "local-ok"

    monkeypatch.setattr(config.settings, "llm_base", "https://api.openai.com/v1")
    with pytest.raises(llm.LLMError, match="LLM_KEY"):
        run(llm.chat([{"role": "user", "content": "ping"}], model="gpt-4o-mini"))


def test_bot_open_button_and_malformed_callbacks_are_safe(env, monkeypatch):
    monkeypatch.setattr(config.settings, "public_url", "")
    monkeypatch.setattr(config.settings, "bot_username", "")
    telegram.bot_username = ""
    assert bot.open_button(True, "App", "home") is None
    assert bot.open_button(False, "App", "home") is None

    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    # Malformed integer or negative clarify index must not raise ValueError / IndexError.
    for data in ("c:notint:0", "c:10:-1", "r:badint:buyer:4", "p:badint", "gp:badint:buyer:0"):
        run(bot.handle_update({"update_id": 1, "callback_query": {
            "id": "cb1", "from": BUYER, "data": data,
            "message": {"message_id": 10, "chat": {"id": BUYER["id"], "type": "private"}},
        }}))


def test_notifications_utc_before_parses_z_suffix(env):
    val = notifications.utc_before(hours=1)
    assert val.endswith("Z") and len(val) == 20


def test_api_malformed_payloads_return_400_or_422_never_500(env):
    access.touch_user(OWNER)
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    with TestClient(app) as client:
        assert client.post("/api/report", headers=_headers(BUYER), json={"limit": "not-an-int"}).status_code == 400
        assert client.post("/api/plan/offers", headers=_headers(BUYER), json={"changes": "not-a-list"}).status_code == 400
        assert client.post("/api/fb/status/plan", headers=_headers(BUYER), json={"fb_id": ""}).status_code == 400
        assert client.post("/api/fb/status/plan", headers=_headers(BUYER), json={"fb_id": "123", "level": "invalid"}).status_code == 400
        assert client.get("/api/team", headers=_headers(BUYER)).status_code == 403

"""AI job references survive answers and history without crossing user boundaries."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import access, agent, api, bot, config, db, winner_launches as W
from tests.conftest import BUYER, OWNER, BUYER2, run


def setup_users():
    for user in (OWNER, BUYER, BUYER2):
        access.touch_user(user)
    for user in (BUYER, BUYER2):
        access.set_role(user["id"], "buyer", [4], OWNER["id"])


def headers(user=BUYER):
    return {"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)}


def scoped_public(monkeypatch):
    calls = []
    def public(uid, jid):
        calls.append((uid, jid))
        scope = access.scope_for(uid)
        if uid != BUYER["id"] or jid != "own-job" or not scope.can_write or not scope.allows_group(4):
            raise W.WinnerError("Задание не найдено", 404)
        return {"id": jid, "status": "queued", "campaign_name": "<Test campaign>", "source_token": "private-value"}
    monkeypatch.setattr(W, "public", public)
    return calls


def test_answer_payload_scopes_and_minimizes_winner_references(env, monkeypatch):
    setup_users()
    calls = scoped_public(monkeypatch)
    payload = run(api._answer_payload("Готово", [], [], None,
                                      winner_jobs=["own-job", "foreign", "own-job", "<script>"],
                                      user_id=BUYER["id"]))
    assert payload["winner_jobs"] == [{"id": "own-job", "status": "queued", "campaign_name": "<Test campaign>"}]
    assert "private-value" not in db.jdump(payload)
    assert all(uid == BUYER["id"] for uid, _ in calls)
    assert (BUYER["id"], "<script>") not in calls
    assert run(api._answer_payload("Hello", [], [], None, winner_jobs=["own-job"]))["winner_jobs"] == []


def test_conversation_history_restores_scoped_job_links(env, monkeypatch):
    setup_users()
    calls = scoped_public(monkeypatch)
    conv = agent.new_conv("app", None, BUYER["id"], "Launch")
    agent.add_message(conv, "assistant", "Задание сохранено", {"winner_jobs": ["own-job", "foreign"]})
    app = FastAPI(); app.include_router(api.router)
    with TestClient(app) as client:
        response = client.get("/api/conversations/" + conv, headers=headers())
        assert response.status_code == 200
        assert response.json()["messages"][0]["winner_jobs"][0]["id"] == "own-job"
        before = len(calls)
        assert client.get("/api/conversations/" + conv, headers=headers(BUYER2)).status_code == 404
        assert len(calls) == before


def test_private_bot_answer_persists_and_renders_winner_deeplink(env, monkeypatch):
    setup_users(); scoped_public(monkeypatch)
    async def answer(*args, **kwargs):
        return SimpleNamespace(text="Задание сохранено", conv_id="conv", reports=[], actions=[], clarify=None,
                               winner_jobs=["own-job", "foreign"])
    monkeypatch.setattr(agent, "ask_with_deadline", answer)
    run(bot.answer_question(BUYER["id"], 22, access.get_user(BUYER["id"]), access.scope_for(BUYER["id"]),
                            "Запусти", None, True))
    link = db.one("SELECT * FROM msg_links WHERE user_id=?", (BUYER["id"],))
    assert db.jload(link["meta"])["winner_jobs"] == ["own-job", "foreign"]
    edits = [call for call in env.tg.calls if call["method"] == "editMessageText"]
    keyboard = edits[-1]["reply_markup"]["inline_keyboard"]
    urls = [button.get("web_app", {}).get("url", "") for row in keyboard for button in row]
    assert sum("winnerlaunch_own-job" in url for url in urls) == 1
    assert not any("foreign" in url for url in urls)


def test_completed_app_answer_includes_scoped_winner_attachment(env, monkeypatch):
    setup_users(); scoped_public(monkeypatch)
    monkeypatch.setattr(api, "_jobs", {})
    async def answer(*args, **kwargs):
        return SimpleNamespace(text="Задание сохранено", conv_id=kwargs["conv_id"], reports=[], actions=[],
                               clarify=None, winner_jobs=["own-job"], error=False)
    monkeypatch.setattr(agent, "ask_with_deadline", answer)
    app = FastAPI(); app.include_router(api.router)
    with TestClient(app) as client:
        created = client.post("/api/ask", headers=headers(), json={"text": "Запусти 4 кампании"})
        assert created.status_code == 200
        response = client.get("/api/ask/" + created.json()["job_id"], headers=headers())
        assert response.json()["answer"]["winner_jobs"][0]["id"] == "own-job"
        access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
        refreshed = client.get("/api/ask/" + created.json()["job_id"], headers=headers())
        assert refreshed.json()["answer"]["winner_jobs"] == []

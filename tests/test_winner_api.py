"""Winner jobs are private, authenticated and never started by a status screen."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import access, config
from app.api import Who, who
from tests.conftest import BUYER, OWNER, BUYER2


def headers(user=BUYER):
    return {"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)}


@pytest.fixture
def winner_client(env, monkeypatch):
    from app import winner_api, winner_launches as W

    for user in (OWNER, BUYER, BUYER2):
        access.touch_user(user)
    for user in (BUYER, BUYER2):
        access.set_role(user["id"], "buyer", [4], OWNER["id"])
    calls = []
    row = {"id": "mine", "status": "queued", "campaign_id": 135,
           "campaign_name": "UZ / Test", "budget_total": 40, "source_guarded": True,
           "candidates": [], "campaigns": [], "missing": [],
           "choices": {"cabinets": [{"id": "123", "name": "Test cabinet", "token": "private-test-value"}],
                       "rules": [{"id": "rule-1", "name": "Test rules", "config": "private-test-value"}],
                       "budget_range": [5, 30], "raw": "private-test-value"},
           "source_token": "private-test-value"}

    def public(uid, job_id):
        calls.append(("public", uid, job_id))
        if uid != BUYER["id"] or job_id != "mine":
            error = W.WinnerError("Задание не найдено")
            error.status_code = 404
            raise error
        return row.copy()

    def listing(uid):
        calls.append(("list", uid))
        return [row.copy()] if uid == BUYER["id"] else []

    async def cancel(uid, job_id):
        calls.append(("cancel", uid, job_id))
        return {**public(uid, job_id), "status": "cancelled"}

    monkeypatch.setattr(W, "public", public, raising=False)
    monkeypatch.setattr(W, "list_for", listing, raising=False)
    monkeypatch.setattr(W, "cancel", cancel, raising=False)
    app = FastAPI()
    app.include_router(winner_api.router)
    with TestClient(app) as client:
        yield client, app, calls


def test_job_endpoints_require_authenticated_telegram(winner_client):
    client, _, calls = winner_client
    assert client.get("/api/fb/winner-launches").status_code == 401
    assert client.get("/api/fb/winner-launches/mine").status_code == 401
    assert client.post("/api/fb/winner-launches/mine/cancel").status_code == 401
    assert calls == []


def test_list_and_detail_pass_current_user_without_disclosing_private_fields(winner_client):
    client, _, calls = winner_client
    listed = client.get("/api/fb/winner-launches", headers=headers())
    detail = client.get("/api/fb/winner-launches/mine", headers=headers())
    assert listed.status_code == detail.status_code == 200
    assert listed.json()["jobs"][0]["id"] == detail.json()["id"] == "mine"
    assert detail.json()["source_guarded"] is True
    assert "private-test-value" not in listed.text + detail.text
    assert detail.json()["choices"] == {"cabinets": [{"id": "123", "name": "Test cabinet"}],
                                         "rules": [{"id": "rule-1", "name": "Test rules"}],
                                         "budget_range": [5, 30]}
    assert ("list", BUYER["id"]) in calls
    assert ("public", BUYER["id"], "mine") in calls
    assert not any(call[0] == "cancel" for call in calls)


def test_another_buyer_cannot_read_or_cancel_a_job(winner_client):
    client, _, _ = winner_client
    assert client.get("/api/fb/winner-launches", headers=headers(BUYER2)).json() == {"jobs": []}
    assert client.get("/api/fb/winner-launches/mine", headers=headers(BUYER2)).status_code == 404
    assert client.post("/api/fb/winner-launches/mine/cancel", headers=headers(BUYER2)).status_code == 404


def test_cancel_passes_only_authenticated_user_and_preserves_readonly_safety(winner_client):
    from app import db
    client, _, calls = winner_client
    db.set_setting("write_enabled", "0")
    response = client.post("/api/fb/winner-launches/mine/cancel", headers=headers(),
                           json={"user_id": BUYER2["id"], "status": "scheduled"})
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert sum(call[0] == "cancel" for call in calls) == 1
    assert ("cancel", BUYER["id"], "mine") in calls


@pytest.mark.parametrize("route,method", [("", "get"), ("/mine", "get"), ("/mine/cancel", "post")])
def test_revoked_scope_is_refreshed_before_job_access(winner_client, route, method):
    client, app, calls = winner_client
    stale = Who(access.get_user(BUYER["id"]), access.Scope(BUYER["id"], "buyer", {4}))
    app.dependency_overrides[who] = lambda: stale
    access.set_role(BUYER["id"], "pending", [], OWNER["id"])
    assert getattr(client, method)("/api/fb/winner-launches" + route).status_code == 403
    assert calls == []


def test_viewer_cannot_inspect_or_change_a_previous_launch_job(winner_client):
    client, _, calls = winner_client
    access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
    assert client.get("/api/fb/winner-launches/mine", headers=headers()).status_code == 403
    assert client.post("/api/fb/winner-launches/mine/cancel", headers=headers()).status_code == 403
    assert calls == []

"""Desired behavior for the eight isolated backend audit findings; no live services."""
import copy
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, actions, agent, analytics, api, config, db, keitaro
from app import semantics as sem
from app.main import app
from tests.conftest import OWNER, BUYER, BUYER2, run
from tests.fakes import tool_call
from tests.test_offers import _plan_copy


@pytest.fixture(autouse=True)
def users(env):
    api._jobs.clear()
    for user in (OWNER, BUYER, BUYER2):
        access.touch_user(user)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    access.set_role(BUYER2["id"], "buyer", [5], OWNER["id"])
    yield
    api._jobs.clear()


def headers(user=BUYER):
    return {"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)}


def poll(client, jid):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        response = client.get("/api/ask/" + jid, headers=headers())
        assert response.status_code == 200, response.text
        result = response.json()
        if result["status"] != "running":
            return result
        time.sleep(.01)
    pytest.fail("Fake AI job did not complete")


@pytest.mark.parametrize("kind", ["foreign", "unknown", "private", "group"])
def test_ask_rejects_inaccessible_conversation_before_job(env, kind):
    cid = "does-not-exist" if kind == "unknown" else agent.new_conv(
        "app" if kind == "foreign" else kind, None,
        OWNER["id"] if kind == "foreign" else BUYER["id"], "Private")
    if kind != "unknown":
        agent.add_message(cid, "assistant", "PRIVATE_AUDIT_MARKER")
    with TestClient(app) as client:
        response = client.post("/api/ask", headers=headers(), json={"text": "Repeat context", "conv_id": cid})
        assert response.status_code == 404
        assert not api._jobs and not env.ai.requests
        assert not db.q("SELECT * FROM messages WHERE conv_id=? AND role='user'", (cid,))


@pytest.mark.parametrize("entry", ["ask", "ask_with_deadline"])
def test_common_agent_rejects_foreign_history(env, entry):
    cid = agent.new_conv("app", None, OWNER["id"], "Private")
    agent.add_message(cid, "assistant", "PRIVATE_AUDIT_MARKER")
    with pytest.raises(ValueError, match="Разговор"):
        run(getattr(agent, entry)(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]),
                                 "Repeat context", surface="app", conv_id=cid))
    assert not env.ai.requests
    assert len(agent.history(cid)) == 1


def test_common_agent_preserves_shared_group_and_private_threads(env):
    chat = db.group_chat_id()
    cid = agent.new_conv("group", chat, OWNER["id"], "Shared")
    agent.add_message(cid, "assistant", "Shared context")
    env.ai.script = [lambda messages: {"content": "Group reply"}, lambda messages: {"content": "Private reply"}]
    answer = run(agent.ask(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "Continue",
                           surface="group", chat_id=chat, conv_id=cid))
    assert answer.conv_id == cid and answer.text == "Group reply"
    private = agent.new_conv("private", BUYER["id"], BUYER["id"])
    assert run(agent.ask(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "Hi",
                         surface="private", chat_id=BUYER["id"], conv_id=private)).text == "Private reply"
    with pytest.raises(ValueError):
        run(agent.ask(access.scope_for(BUYER["id"]), access.get_user(BUYER["id"]), "Cross chat",
                      surface="group", chat_id=chat - 1, conv_id=cid))


def test_all_http_routes_are_unique_and_fb_status_contracts_are_separate(env):
    routes = []
    for route in app.routes:
        # FastAPI 0.162 keeps included routers lazy; inspect their concrete APIRoute entries.
        routes.extend(route.original_router.routes if hasattr(route, "original_router") else [route])
    pairs = [(method, route.path) for route in routes for method in getattr(route, "methods", [])]
    assert len(pairs) == len(set(pairs))
    direct = [r for r in routes if getattr(r, "path", "") == "/api/fb/status" and "POST" in r.methods]
    plans = [r for r in routes if getattr(r, "path", "") == "/api/fb/status/plan" and "POST" in r.methods]
    assert len(direct) == len(plans) == 1
    assert direct[0].endpoint.__module__ == "app.launch_api" and plans[0].endpoint.__module__ == "app.api"


def test_startup_creates_autorule_tables_before_any_autorule_request(env):
    expected = {"fb_autorule_cache", "fb_autorule_mappings"}
    with TestClient(app):
        tables = db.q("SELECT name FROM sqlite_schema WHERE type='table'")
        assert expected <= {table["name"] for table in tables}


@pytest.mark.parametrize("kind", ["stream_state", "stream_offers", "campaign_state"])
def test_apply_rechecks_current_campaign_group_before_writing(env, kind):
    scope = access.scope_for(BUYER["id"])
    if kind == "stream_state":
        action = run(actions.plan_stream_state(scope, 5, False))
    elif kind == "stream_offers":
        action = run(actions.plan_stream_offers(scope, 5, [{"offer_id": 419, "share": 100}]))
    else:
        action = run(actions.plan_campaign_state(scope, 2, False))
    # The cached campaign map still says group 4. The actual tracker now says group 5.
    env.kt.campaigns[0]["group_id"] = 5
    env.kt.requests.clear()
    with pytest.raises(actions.ActionError):
        run(actions.apply(action["id"], BUYER["id"]))
    assert not [r for r in env.kt.requests if r["method"] != "GET"]
    assert actions.get(action["id"])["status"] == "pending"


def test_apply_rejects_stream_moved_to_another_campaign_even_in_same_scope(env):
    action = run(actions.plan_stream_state(access.scope_for(BUYER["id"]), 5, False))
    env.kt.streams[5]["campaign_id"] = 88
    with pytest.raises(actions.ActionError):
        run(actions.apply(action["id"], BUYER["id"]))
    assert env.kt.streams[5]["state"] == "active"


def test_group_transfer_invalidates_confirmed_target_even_for_owner(env):
    action = run(actions.plan_campaign_state(access.scope_for(OWNER["id"]), 2, False))
    env.kt.campaigns[0]["group_id"] = 5
    with pytest.raises(actions.ActionError):
        run(actions.apply(action["id"], OWNER["id"]))
    assert env.kt.campaigns[0]["state"] == "active"


def test_missing_current_target_fails_as_action_error_without_writes(env):
    action = run(actions.plan_stream_state(access.scope_for(BUYER["id"]), 5, False))
    original = env.kt.handler

    def deleted(request):
        if request.url.path.endswith("/streams/5"):
            return httpx.Response(404, json={"error": "deleted"})
        return original(request)

    keitaro.transport = httpx.MockTransport(deleted)
    with pytest.raises(actions.ActionError):
        run(actions.apply(action["id"], BUYER["id"]))
    assert env.kt.streams[5]["state"] == "active"


def test_concurrent_confirmations_write_target_once(env):
    action = run(actions.plan_stream_state(access.scope_for(BUYER["id"]), 5, False))
    original = env.kt.handler

    async def delayed(request):
        if request.method == "GET":
            await asyncio.sleep(.01)
        return original(request)

    keitaro.transport = httpx.MockTransport(delayed)

    async def both():
        return await asyncio.gather(actions.apply(action["id"], BUYER["id"]),
                                    actions.apply(action["id"], BUYER["id"]), return_exceptions=True)

    outcomes = run(both())
    assert sum(isinstance(result, dict) and result["status"] == "applied" for result in outcomes) == 1
    changes = [r for r in env.kt.requests if r["method"] == "POST" and r["path"].endswith("/disable")]
    assert len(changes) == 1


@pytest.mark.parametrize("role,groups", [("viewer", [5]), ("viewer", [4]), ("buyer", [5]), ("lead", [5])])
def test_cancel_requires_writer_and_action_scope(env, role, groups):
    access.set_role(BUYER2["id"], role, groups, OWNER["id"])
    action = run(actions.plan_stream_state(access.Scope(0, "owner"), 5, False))
    with TestClient(app) as client:
        response = client.post("/api/actions/" + action["id"] + "/cancel", headers=headers(BUYER2))
        assert response.status_code == 403
    assert actions.get(action["id"])["status"] == "pending"


def test_cancel_does_not_relabel_applied_action_or_allow_other_creator(env):
    action = run(actions.plan_stream_state(access.scope_for(BUYER["id"]), 5, False))
    access.set_role(BUYER2["id"], "buyer", [4], OWNER["id"])
    with TestClient(app) as client:
        assert client.post("/api/actions/" + action["id"] + "/cancel", headers=headers(BUYER2)).status_code == 403
        assert run(actions.apply(action["id"], BUYER["id"]))["status"] == "applied"
        assert client.post("/api/actions/" + action["id"] + "/cancel", headers=headers()).status_code == 400
    assert actions.get(action["id"])["status"] == "applied"


def test_common_cancel_guards_bot_entrypoint_and_allows_author(env):
    action = run(actions.plan_stream_state(access.scope_for(BUYER["id"]), 5, False))
    with pytest.raises(actions.ActionError):
        actions.mark(action["id"], "cancelled", BUYER2["id"])
    assert actions.mark(action["id"], "cancelled", BUYER["id"])["status"] == "cancelled"


def test_copy_rollback_respects_readonly_before_archive(env):
    plan = _plan_copy(env)
    copied = run(actions.apply(plan["action_id"], BUYER["id"]))
    db.set_setting("write_enabled", "0")
    env.kt.requests.clear()
    with pytest.raises(actions.ActionError, match="Только чтение"):
        run(actions.rollback(copied["id"], BUYER["id"]))
    assert actions.get(copied["id"])["status"] == "applied"
    assert not env.kt.requests


@pytest.mark.parametrize("method,path", [("PUT", "/streams/5"), ("POST", "/streams/5/disable"),
                                         ("DELETE", "/offers/458/archive"), ("PATCH", "/offers/458")])
def test_keitaro_transport_boundary_blocks_all_mutations_readonly(env, method, path):
    db.set_setting("write_enabled", "0")
    with pytest.raises(keitaro.KeitaroError, match="Только чтение"):
        run(keitaro.call(method, path, {}))
    assert not env.kt.requests


def test_keitaro_readonly_still_builds_reports(env):
    db.set_setting("write_enabled", "0")
    result = run(analytics.run_report(access.scope_for(BUYER["id"]), ["offer"], "today"))
    assert result["total"]["clicks"] > 0
    assert any(r["method"] == "POST" and r["path"] == "/report/build" for r in env.kt.requests)


def test_report_fetches_every_page_before_totals_and_derived_ranking(env):
    base = copy.deepcopy(env.kt.facts[0])
    env.kt.facts = [{**base, "day": str(sem.today()), "sub_id_6": str(i),
                     "clicks": 2 if i < 2000 else 1, "conversions": 1, "sales": 1,
                     "sale_revenue": 10 if i < 2000 else 1000, "cost": 1} for i in range(2001)]
    # Protocol-faithful paginated server, exercised through the real HTTP client and report builder.
    original = env.kt.handler

    def paginated(request):
        if request.url.path.endswith("/report/build"):
            body = json.loads(request.content)
            result = env.kt.report({**body, "limit": 10000})
            offset = body.get("offset", 0)
            result["rows"] = result["rows"][offset:offset + body["limit"]]
            env.kt.requests.append({"method": request.method, "path": "/report/build", "body": body})
            return httpx.Response(200, json=result)
        return original(request)

    keitaro.transport = httpx.MockTransport(paginated)
    result = run(analytics.run_report(access.scope_for(OWNER["id"]), ["ad_id"], "today", sort_by="profit", limit=10))
    assert result["row_count"] == 2001 and result["total"]["clicks"] == 4001
    assert result["total"]["profit"] == 18999 and result["rows"][0]["ad_id"] == "2000"
    assert result["truncated"] and len(result["rows"]) == 10
    bodies = [r["body"] for r in env.kt.requests if r["path"] == "/report/build"]
    assert [b.get("offset", 0) for b in bodies] == [0, 2000]


@pytest.mark.parametrize("clicks,conversions", [(300, 12), (10000, 9), (299, 20)])
def test_offer_verdicts_refuse_incomparable_or_low_lead_segments(env, clicks, conversions):
    offers = [{"clicks": 10000, "conversions": 100, "cr": 1, "epc": .1, "enough_data": True},
              {"clicks": clicks, "conversions": conversions, "cr": 4, "epc": .4, "enough_data": True}]
    analytics._verdicts(offers)
    assert all(not any("лучш" in label for label in row["verdict"]) for row in offers)
    assert offers[1]["verdict"] and not offers[1].get("comparable", True)


def test_offer_verdicts_still_compare_sufficient_similar_volumes(env):
    offers = [{"clicks": 1000, "conversions": 50, "cr": 5, "epc": .5, "enough_data": True},
              {"clicks": 800, "conversions": 10, "cr": 1.25, "epc": .1, "enough_data": True}]
    analytics._verdicts(offers)
    assert "лучший CR" in offers[0]["verdict"] and "лучший EPC" in offers[0]["verdict"]
    assert "CR достоверно ниже лучшего" in offers[1]["verdict"]


def test_unexpected_ai_error_survives_reopening_and_job_cache_loss(env):
    env.ai.script = [lambda messages: tool_call("get_campaign_streams", {"campaign_id": "invalid"})]
    with TestClient(app) as client:
        created = client.post("/api/ask", headers=headers(), json={"text": "Check campaign"}).json()
        result = poll(client, created["job_id"])
        assert result["status"] == "error" and result.get("error")
        conversation = client.get("/api/conversations/" + created["conv_id"], headers=headers()).json()
        assert conversation["pending"] is None
        assert [m["role"] for m in conversation["messages"]] == ["user", "assistant"]
        assert "Не получилось ответить" in conversation["messages"][-1]["html"]
        api._jobs.clear()
        restored = client.get("/api/ask/" + created["job_id"], headers=headers())
        assert restored.status_code == 200 and restored.json()["status"] == "error"


def test_completed_job_survives_cache_loss_and_remains_private(env):
    env.ai.script = [lambda messages: {"content": "Saved answer"}]
    with TestClient(app) as client:
        created = client.post("/api/ask", headers=headers(), json={"text": "Question"}).json()
        assert poll(client, created["job_id"])["status"] == "done"
        api._jobs.clear()
        restored = client.get("/api/ask/" + created["job_id"], headers=headers())
        assert restored.status_code == 200
        assert restored.json()["answer"]["html"] == "Saved answer"
        assert client.get("/api/ask/" + created["job_id"], headers=headers(BUYER2)).status_code == 404


def test_restart_marks_orphan_running_job_interrupted_once(env):
    env.ai.script = [lambda messages: {"content": "Unused completed answer"}]
    with TestClient(app) as client:
        created = client.post("/api/ask", headers=headers(), json={"text": "Question before restart"}).json()
        poll(client, created["job_id"])
        saved = db.one("SELECT payload FROM ask_jobs WHERE id=?", (created["job_id"],))
        assert saved is not None
        payload = db.jload(saved["payload"], {})
        payload["status"] = "running"
        payload.pop("answer", None)
        db.exe("UPDATE ask_jobs SET payload=? WHERE id=?", (db.jdump(payload), created["job_id"]))
        db.exe("DELETE FROM messages WHERE conv_id=? AND role='assistant'", (created["conv_id"],))
        api._jobs.clear()  # A new process has the DB, but none of the old in-memory tasks.
        conversation = client.get("/api/conversations/" + created["conv_id"], headers=headers()).json()
        assert conversation["pending"] is None
        assert [m["role"] for m in conversation["messages"]] == ["user", "assistant"]
        assert "прерван" in conversation["messages"][-1]["html"]
        assert client.get("/api/ask/" + created["job_id"], headers=headers()).json()["status"] == "error"
        api._jobs.clear()
        again = client.get("/api/conversations/" + created["conv_id"], headers=headers()).json()
        assert len(again["messages"]) == 2


def test_write_guard_rechecks_setting_before_transport_retry(env):
    calls = []

    def fail_and_disable(request):
        calls.append(request)
        db.set_setting("write_enabled", "0")
        return httpx.Response(503, json={"error": "busy"})

    keitaro.transport = httpx.MockTransport(fail_and_disable)
    with pytest.raises(keitaro.KeitaroError, match="Только чтение"):
        run(keitaro.call("PUT", "/streams/5", {}, retries=1))
    assert len(calls) == 1


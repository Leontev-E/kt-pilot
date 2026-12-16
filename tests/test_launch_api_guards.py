"""Ownership, immutable previews and write switches at the real HTTP boundary."""
import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, bridge, cabinets, config, db, keitaro, launches
from tests.conftest import BUYER, OWNER

ACC, OWNER_AD, BUYER_AD = "19046776", "777", "888"


def headers(user=OWNER):
    return {"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)}


@pytest.fixture
def launch_env(env, monkeypatch):
    access.touch_user(OWNER)
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    cabinets.claim(OWNER["id"], ACC, OWNER_AD)
    cabinets.claim(BUYER["id"], ACC, BUYER_AD)
    db.set_setting("write_enabled", "1")
    calls, batches = [], {}

    async def granted(*args, **kwargs):
        return {}

    async def presets():
        return [{"id":"preset-uz","name":"UZ // Test [TEAM_A]","geo":"25-65 UZ","objective":"OUTCOME_LEADS"}]

    async def pixel(*args):
        calls.append(("pixel", args))
        return {"pixel": "123456789"}

    async def stats(*args, **kwargs):
        return {"rows": [{"id": "ad-owner", "adset_id": "set-owner", "campaign_id": "camp-owner",
                          "ad_account_id": OWNER_AD, "account": ACC},
                         {"id": "ad-buyer", "adset_id": "set-buyer", "campaign_id": "camp-buyer",
                          "ad_account_id": BUYER_AD, "account": ACC}]}

    async def record_status(*args, **kwargs):
        calls.append(("status", args))
        return {"ok": True}

    async def record_budget(*args, **kwargs):
        calls.append(("budget", args))
        return {"ok": True}

    async def record_copy(*args, **kwargs):
        calls.append(("copy", args))
        return {"ok": True}

    def start(*args):
        calls.append(("launch", args))
        batch = {"id": "batch-" + str(len(batches) + 1)}
        batches[batch["id"]] = batch
        return batch

    for name, value in [("enabled", lambda: True), ("set_granted", granted), ("ensure_pixel", pixel), ("presets",presets),
                        ("stats", stats), ("set_status", record_status), ("set_budget", record_budget),
                        ("copy_adset", record_copy)]:
        monkeypatch.setattr(bridge, name, value)
    monkeypatch.setattr(launches, "start", start)
    monkeypatch.setattr(launches, "get", lambda bid: batches.get(bid))
    monkeypatch.setattr(launches, "public", lambda batch: batch)
    from app.main import app
    with TestClient(app) as client:
        yield client, calls, env


@pytest.mark.parametrize("operation", ["budget", "copy", "status"])
def test_each_manual_write_rejects_another_buyers_cabinet(launch_env, operation):
    client, calls, _ = launch_env
    body = {"account": ACC, "ad_account": OWNER_AD, "ids": ["set-owner"], "action": "set", "param": 500}
    if operation == "copy":
        body.update(adset_id="set-owner", count=3)
    elif operation == "status":
        body["action"] = "stop"
    response = client.post("/api/fb/" + operation, headers=headers(BUYER), json=body)
    assert response.status_code == 403, response.json()
    assert not any(c[0] == operation for c in calls)


@pytest.mark.parametrize("operation", ["budget", "copy", "status"])
def test_each_manual_write_accepts_the_owners_own_object(launch_env, operation):
    client, calls, _ = launch_env
    body = {"account": ACC, "ad_account": OWNER_AD, "ids": ["set-owner"], "action": "set", "param": 15}
    if operation == "copy":
        body.update(adset_id="set-owner", count=1)
    elif operation == "status":
        body["action"] = "stop"
    response = client.post("/api/fb/" + operation, headers=headers(), json=body)
    assert response.status_code == 200, response.json()
    assert sum(c[0] == operation for c in calls) == 1


def test_mixed_object_batch_is_rejected_before_any_budget_write(launch_env):
    client, calls, _ = launch_env
    response = client.post("/api/fb/budget", headers=headers(BUYER), json={
        "account": ACC, "ids": ["set-buyer", "set-owner"], "action": "set", "param": 15,
    })
    assert response.status_code == 403, response.json()
    assert not any(c[0] == "budget" for c in calls)


@pytest.mark.parametrize('operation', ['status', 'copy'])
def test_an_owner_cannot_accidentally_bypass_a_profit_hold(launch_env, operation):
    client, calls, _ = launch_env
    from app import autopilot
    autopilot.manage('camp-owner', ACC, OWNER_AD, 'Hold', 2, OWNER['id'])
    db.exe('INSERT INTO fb_adsets(adset_id,campaign_id,account,ad_account,stage,profit_hold_until) '
           'VALUES (?,?,?,?,?,?)', ('set-owner','camp-owner',ACC,OWNER_AD,'wait_profit','2026-11-02T05:57:32+00:00'))
    response = client.post('/api/fb/' + operation, headers=headers(), json={
        'account': ACC, 'ids':['set-owner'], 'adset_id':'set-owner', 'action':'start', 'count':1})
    assert response.status_code == 409, response.json()
    assert not any(c[0] == operation for c in calls)


def spec(ad=OWNER_AD):
    return {"account": ACC, "ad_accounts": [ad], "campaign_id": 2, "preset": "preset-uz",
            "creatives": [{"path": "/test.jpg", "name": "test.jpg"}], "budget": 10, "preview": True}


def preview(client, body=None, user=OWNER):
    body = body or spec()
    response = client.post("/api/fb/launch", headers=headers(user), json=body)
    assert response.status_code == 200, response.json()
    assert response.json().get("plan_id"), response.json()
    return response.json()


def test_launch_requires_a_preview(launch_env):
    client, calls, _ = launch_env
    response = client.post("/api/fb/launch", headers=headers(), json={**spec(), "preview": False})
    assert response.status_code == 409, response.json()
    assert not any(c[0] == "launch" for c in calls)


def test_changed_launch_parameters_cannot_use_the_previous_preview(launch_env):
    client, calls, _ = launch_env
    plan = preview(client)
    response = client.post("/api/fb/launch", headers=headers(), json={
        **spec(), "preview": False, "plan_id": plan["plan_id"], "budget": 500,
    })
    assert response.status_code == 409, response.json()
    assert not any(c[0] == "launch" for c in calls)


def test_confirmed_launch_uses_saved_plan_and_retries_return_same_batch(launch_env):
    client, calls, _ = launch_env
    plan = preview(client)
    assert not calls
    assert plan["pairs"][0]["pixel_pending"] is True
    assert plan["spec"]["pixel"] == ""
    body = {**spec(), "preview": False, "plan_id": plan["plan_id"]}
    first = client.post("/api/fb/launch", headers=headers(), json=body)
    second = client.post("/api/fb/launch", headers=headers(), json=body)
    assert first.status_code == second.status_code == 200, (first.json(), second.json())
    assert first.json()["batch"]["id"] == second.json()["batch"]["id"]
    assert sum(c[0] == "launch" for c in calls) == 1
    assert not any(c[0] == "pixel" for c in calls)
    job = next(c for c in calls if c[0] == "launch")[1][3][0]
    assert job["pixel_pending"] is True
    assert job["spec"]["pixel"] == ""
    assert job["spec"]["budget"] == 10
    assert "ktl=" in job["spec"]["url_tags"]


def test_expired_preview_cannot_launch(launch_env):
    client, calls, _ = launch_env
    plan = preview(client)
    db.exe("UPDATE fb_launch_plans SET expires_at=? WHERE id=?", (time.time() - 1, plan["plan_id"]))
    response = client.post("/api/fb/launch", headers=headers(), json={
        **spec(), "preview": False, "plan_id": plan["plan_id"],
    })
    assert response.status_code == 409
    assert not any(c[0] == "launch" for c in calls)


def test_each_filename_is_previewed_and_sent_with_exactly_the_same_tracker_tags(launch_env):
    from urllib.parse import parse_qs
    client,calls,_=launch_env
    body={**spec(),'creatives':[{'path':'/stored/hash1.mp4','name':'Крео & врач.mp4'},
                               {'path':'/stored/hash2.jpg','name':'uz neyr noga.jpeg'}]}
    plan=preview(client,body)
    for pair,file in zip(plan['pairs'],body['creatives']):
        assert parse_qs(pair['url_params'])['creative_id']==[file['name']]
    r=client.post('/api/fb/launch',headers=headers(),json={**body,'preview':False,'plan_id':plan['plan_id']})
    assert r.status_code==200,r.json()
    jobs=next(c for c in calls if c[0]=='launch')[1][3]
    assert [j['spec']['url_tags'] for j in jobs]==[p['url_params'] for p in plan['pairs']]


def test_oversized_filename_fails_before_submitting_ads(launch_env):
    client,calls,_=launch_env
    body={**spec(),'creatives':[{'path':'/a.mp4','name':'я'*500+'.mp4'}]}
    r=client.post('/api/fb/launch',headers=headers(),json=body)
    assert r.status_code==400,r.text
    assert not [c for c in calls if c[0]=='launch']


def test_preview_recovery_is_user_bound_and_returns_existing_queue(launch_env):
    client, calls, _ = launch_env
    plan = preview(client)
    path = "/api/fb/launch-plan/" + plan["plan_id"]
    prepared = client.get(path, headers=headers()).json()
    assert prepared["status"] == "prepared" and prepared["batch"] is None
    assert client.get(path, headers=headers(BUYER)).status_code == 404
    response = client.post("/api/fb/launch", headers=headers(), json={
        **spec(), "preview": False, "plan_id": plan["plan_id"],
    })
    assert response.status_code == 200
    recovered = client.get(path, headers=headers()).json()
    assert recovered["status"] == "queued"
    assert recovered["batch"]["id"] == response.json()["batch"]["id"]
    assert sum(c[0] == "launch" for c in calls) == 1


def test_campaign_transfer_after_preview_revokes_launch_permission(launch_env):
    client, calls, env = launch_env
    body = spec(BUYER_AD)
    plan = preview(client, body, BUYER)
    next(c for c in env.kt.campaigns if c["id"] == 2)["group_id"] = 5
    response = client.post("/api/fb/launch", headers=headers(BUYER), json={
        **body, "preview": False, "plan_id": plan["plan_id"],
    })
    assert response.status_code == 403, response.json()
    assert not any(c[0] == "launch" for c in calls)


@pytest.mark.parametrize("change", ["cabinet", "role", "group"])
def test_permissions_changed_during_final_campaign_read_block_queue(launch_env, monkeypatch, change):
    client, calls, _ = launch_env
    body = spec(BUYER_AD)
    plan = preview(client, body, BUYER)
    original = keitaro.campaign

    async def change_during_read(cid):
        result = await original(cid)
        if change == "cabinet":
            cabinets.release(access.scope_for(OWNER["id"]), ACC, BUYER_AD)
            cabinets.claim(OWNER["id"], ACC, BUYER_AD)
        elif change == "role":
            access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
        else:
            access.set_role(BUYER["id"], "buyer", [5], OWNER["id"])
        return result

    monkeypatch.setattr(keitaro, "campaign", change_during_read)
    response = client.post("/api/fb/launch", headers=headers(BUYER), json={
        **body, "preview": False, "plan_id": plan["plan_id"],
    })
    assert response.status_code == 403, response.json()
    assert not any(c[0] == "launch" for c in calls)


def test_readonly_blocks_all_external_bridge_mutations_but_keeps_reads(env, monkeypatch):
    config.settings.bridge_url, config.settings.bridge_secret = "http://bridge.test", "test-secret"
    seen = []

    def handler(request):
        seen.append(request.method + " " + request.url.path)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(bridge, "transport", httpx.MockTransport(handler))
    db.set_setting("write_enabled", "0")

    async def check():
        await bridge.reset_client()
        try:
            assert (await bridge.state())["ok"]
            for path in ["/status", "/budget", "/copy", "/launch", "/pixel", "/presets"]:
                with pytest.raises(bridge.BridgeError, match="[Чч]тени"):
                    await bridge.call("POST", path, json={})
            await bridge.set_granted([], caller="scope-revocation")
        finally:
            await bridge.reset_client()
    asyncio.run(check())
    assert seen == ["GET /state", "POST /granted"]

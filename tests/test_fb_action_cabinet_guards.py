"""The legacy proposal/confirm path enforces the same cabinet ownership as direct writes."""
import pytest
from fastapi.testclient import TestClient

from app import access, actions, cabinets, config, db, fbtool
from app.main import app
from tests.conftest import BUYER, OWNER, run

ACCOUNT, CABINET = "18965071", "2188217118420154"


@pytest.fixture(autouse=True)
def fb_environment(env):
    for user in (OWNER, BUYER):
        access.touch_user(user)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    run(fbtool.sync_accounts())
    run(fbtool.sync_stats())
    cabinets.claim(BUYER["id"], ACCOUNT, CABINET)
    return env


def transfer_cabinet():
    cabinets.release(access.scope_for(OWNER["id"]), ACCOUNT, CABINET)
    cabinets.claim(OWNER["id"], ACCOUNT, CABINET)


def status_writes(env):
    return [call for call in env.fb.calls if call["method"] == "status"]


@pytest.mark.parametrize("level,fb_id", [("ad", "111"), ("adset", "a1"), ("campaign", "c1")])
def test_foreign_cabinet_is_rejected_before_a_status_proposal(env, level, fb_id):
    transfer_cabinet()
    with pytest.raises(actions.ActionError):
        run(actions.plan_fb_status(access.scope_for(BUYER["id"]), level, fb_id, False))
    assert not db.q("SELECT * FROM actions") and not status_writes(env)


def test_legacy_http_path_cannot_bypass_owner_cabinet(env):
    transfer_cabinet()
    headers = {"X-Init-Data": access.sign_init_data(BUYER, config.settings.bot_token)}
    with TestClient(app) as client:
        response = client.post("/api/fb/status/plan", headers=headers,
                               json={"level": "ad", "fb_id": "111", "run": False})
    assert response.status_code in (400, 403)
    assert not status_writes(env)


def test_owner_can_use_any_registered_cabinet_but_cannot_use_an_unregistered_one(env):
    action = run(actions.plan_fb_status(access.scope_for(OWNER["id"]), "ad", "111", False))
    assert run(actions.apply(action["id"], OWNER["id"]))["status"] == "applied"
    cabinets.release(access.scope_for(BUYER["id"]), ACCOUNT, CABINET)
    with pytest.raises(actions.ActionError):
        run(actions.plan_fb_status(access.scope_for(OWNER["id"]), "ad", "111", True))
    assert len(status_writes(env)) == 1


def test_confirm_rechecks_cabinet_after_proposal(env):
    action = run(actions.plan_fb_status(access.scope_for(BUYER["id"]), "ad", "111", False))
    transfer_cabinet()
    with pytest.raises(actions.ActionError):
        run(actions.apply(action["id"], BUYER["id"]))
    assert actions.get(action["id"])["status"] == "pending" and not status_writes(env)


def test_rollback_rechecks_cabinet_after_original_apply(env):
    action = run(actions.plan_fb_status(access.scope_for(BUYER["id"]), "ad", "111", False))
    run(actions.apply(action["id"], BUYER["id"]))
    transfer_cabinet()
    with pytest.raises(actions.ActionError):
        run(actions.rollback(action["id"], BUYER["id"]))
    assert actions.get(action["id"])["status"] == "applied" and len(status_writes(env)) == 1
    assert run(actions.rollback(action["id"], OWNER["id"]))["status"] == "applied"
    assert len(status_writes(env)) == 2


@pytest.mark.parametrize("change", ["role", "group", "cabinet"])
@pytest.mark.parametrize("operation", ["plan", "apply", "rollback"])
def test_role_group_and_cabinet_are_fresh_after_async_group_lookup(env, monkeypatch, change, operation):
    scope = access.scope_for(BUYER["id"])
    action = None
    if operation != "plan":
        action = run(actions.plan_fb_status(scope, "ad", "111", False))
        if operation == "rollback":
            run(actions.apply(action["id"], BUYER["id"]))
    before = len(status_writes(env))
    original = fbtool.group_for_entity

    async def changed_during_read(*args):
        gid = await original(*args)
        if change == "role":
            access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
        elif change == "group":
            access.set_role(BUYER["id"], "buyer", [5], OWNER["id"])
        else:
            transfer_cabinet()
        return gid

    monkeypatch.setattr(fbtool, "group_for_entity", changed_during_read)
    with pytest.raises(actions.ActionError):
        if operation == "plan":
            run(actions.plan_fb_status(scope, "ad", "111", False))
        elif operation == "apply":
            run(actions.apply(action["id"], BUYER["id"]))
        else:
            run(actions.rollback(action["id"], BUYER["id"]))
    assert len(status_writes(env)) == before


def test_final_execution_revalidates_ownership_after_initial_check(env, monkeypatch):
    action = run(actions.plan_fb_status(access.scope_for(BUYER["id"]), "ad", "111", False))
    original, count = fbtool.group_for_entity, [0]

    async def transfer_on_final_check(*args):
        gid = await original(*args)
        count[0] += 1
        if count[0] == 2:
            transfer_cabinet()
        return gid

    monkeypatch.setattr(fbtool, "group_for_entity", transfer_on_final_check)
    result = run(actions.apply(action["id"], BUYER["id"]))
    assert result["status"] == "failed" and not status_writes(env)


def test_ambiguous_member_cabinets_are_rejected_as_a_whole(env):
    db.exe("UPDATE fb_ads SET adset_id='a1',campaign_id='c1',ad_account_id='foreign' WHERE ad_id='999'")
    cabinets.claim(OWNER["id"], ACCOUNT, "foreign")
    with pytest.raises(actions.ActionError):
        run(actions.plan_fb_status(access.scope_for(BUYER["id"]), "adset", "a1", False))
    assert not status_writes(env)


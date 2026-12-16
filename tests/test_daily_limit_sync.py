"""Read-only daily limits, from one profile snapshot to the launch preview."""
import asyncio
import sqlite3

import httpx
import pytest

from app import access, bridge, cabinets, config, db, fbtool, scheduler
from tests.conftest import BUYER, OWNER, BUYER2, run
from tests.test_launches import miniapp_client

PROFILE, OTHER = "101", "102"
AD, AD2, FOREIGN = "201", "202", "299"


def item(ad=AD, amount="250.50", status="ok", **extra):
    return {"account_id": PROFILE, "ad_account_id": ad, "daily_spend_limit": amount,
            "daily_spend_remaining": "12.30", "spend_cap": "500.25", "currency": "USD",
            "dsl_status": status, **extra}


def snapshot(account=PROFILE, items=None, synced_at=None, **extra):
    return {"account": account, "items": [item()] if items is None else items,
            "synced_at": synced_at or db.now(), "stale": False, **extra}


@pytest.fixture
def assigned(env):
    for user, role in [(OWNER, "owner"), (BUYER, "buyer"), (BUYER2, "buyer")]:
        access.touch_user(user)
        access.set_role(user["id"], role, [4], OWNER["id"])
    cabinets.claim(BUYER["id"], PROFILE, AD, "Mine")
    cabinets.claim(BUYER["id"], PROFILE, AD2)
    cabinets.claim(BUYER2["id"], PROFILE, FOREIGN)
    cabinets.claim(BUYER2["id"], OTHER, AD)


@pytest.fixture
def remote(monkeypatch, assigned):
    config.settings.bridge_url = "https://bridge.test/"
    config.settings.bridge_secret = "test"
    requests = []
    responses = {PROFILE: snapshot(items=[item(), item(AD2, None, "missing"), item(FOREIGN, "876.54")]),
                 OTHER: snapshot(OTHER, [item(account_id=OTHER)])}

    def handler(request):
        requests.append(request)
        assert request.method == "GET", "daily-limit paths must not write to the bridge"
        assert request.url.path == "/ad-accounts/limits"
        result = responses[request.url.params["account"]]
        if isinstance(result, httpx.Response):
            return result
        if isinstance(result, Exception):
            raise result
        return httpx.Response(200, json=result)

    asyncio.run(bridge.reset_client())
    monkeypatch.setattr(bridge, "transport", httpx.MockTransport(handler))
    yield requests, responses
    asyncio.run(bridge.reset_client())


def test_bridge_preserves_envelope_and_numeric_decimal(remote):
    requests, responses = remote
    raw = b'{"account":"101","synced_at":"2026-11-28T12:00:00Z","stale":true,"items":[{"daily_spend_limit":250.50}],"source":"finance"}'
    responses[PROFILE] = httpx.Response(200, content=raw)
    result = run(bridge.get_ad_account_limits(PROFILE))
    assert result.keys() == {"account", "synced_at", "stale", "items", "source"}
    assert result["source"] == "finance" and result["stale"] is True
    assert str(result["items"][0]["daily_spend_limit"]) == "250.50"
    assert dict(requests[0].url.params) == {"account": PROFILE, "refresh": "false"}
    responses[PROFILE] = httpx.Response(409, json={"detail": "do not publish upstream internals", "need_session": True})
    error = run(bridge.get_ad_account_limits(PROFILE, refresh=True))
    assert error["stale"] and error["items"] == [] and error["need_session"] and error["status_code"] == 409
    assert error["error"] and "upstream internals" not in error["error"]
    responses[PROFILE] = httpx.ConnectError("test")
    failed = run(bridge.get_ad_account_limits(PROFILE))
    assert failed["error"] and len(requests) == 3  # a dropped read is not retried for this operation


def test_sync_deduplicates_profiles_and_respects_toggle_and_reserve(remote):
    requests, responses = remote
    extra = [item(str(n)) for n in range(300, 317)]
    for row in extra:
        cabinets.claim(BUYER["id"], PROFILE, row["ad_account_id"])
    responses[PROFILE]["items"].extend(extra)
    db.set_setting("fb_dsl_auto_sync", "0")
    run(scheduler.sync_daily_limits())
    assert not requests
    db.set_setting("fb_dsl_auto_sync", "1")
    quota_day = fbtool.quota()["day"]
    db.exe("INSERT INTO fb_quota(day,used,left_reported) VALUES (?,?,?)", (quota_day, 75, 25))
    run(scheduler.sync_daily_limits())
    assert not requests
    db.exe("UPDATE fb_quota SET left_reported=30")
    run(scheduler.sync_daily_limits())
    run(scheduler.sync_daily_limits())
    assert [(r.url.params["account"], r.url.params["refresh"]) for r in requests] == [(PROFILE, "true"), (OTHER, "true")]
    assert db.one("SELECT COUNT(*) AS n FROM fb_ad_account_limits WHERE fb_profile=?", (PROFILE,))["n"] == 20
    assert db.one("SELECT used,left_reported FROM fb_quota") == {"used": 75, "left_reported": 30}
    unknown = db.one("SELECT daily_spend_limit,dsl_status FROM fb_ad_account_limits WHERE ad_account_id=?", (AD2,))
    assert unknown == {"daily_spend_limit": None, "dsl_status": "unknown"}


@pytest.mark.parametrize("fail", [
    httpx.Response(409, json={"need_session": True}),
    httpx.Response(502, text="failure"),
    httpx.Response(200, json={"account": PROFILE, "stale": False, "items": [], "synced_at": "2026-11-28T12:00:00Z"}),
])
def test_sync_preserves_old_read_on_error(remote, fail):
    requests, responses = remote
    run(scheduler.sync_daily_limits())
    db.exe("UPDATE fb_daily_limit_sync SET attempted_at=0 WHERE fb_profile=?", (PROFILE,))
    db.exe("UPDATE fb_ad_account_limits SET stale=1 WHERE fb_profile=?", (PROFILE,))
    responses[PROFILE] = fail
    run(scheduler.sync_daily_limits())
    run(scheduler.sync_daily_limits())
    old = db.one("SELECT * FROM fb_ad_account_limits WHERE fb_profile=? AND ad_account_id=?", (PROFILE, AD))
    assert old["daily_spend_limit"] == "250.50" and old["stale"] and old["source_error"]
    assert len(requests) == 3


def test_daily_limits_endpoints_authorize_and_scope(remote):
    requests, _ = remote
    viewer = {"id": 10001, "first_name": "Viewer"}
    unassigned = {"id": 10002, "first_name": "Buyer"}
    for user, role in [(viewer, "viewer"), (unassigned, "buyer")]:
        access.touch_user(user)
        access.set_role(user["id"], role, [4], OWNER["id"])

    async def go():
        async with miniapp_client(BUYER) as client:
            base = await client.get("daily-limits")
            assert base.status_code == 200 and base.json()["auto_from_fbtool"] is True
            assert {v["freshness"] for v in base.json()["items"]} == {"unknown"}
            assert (await client.get("daily-limits", params={"account": OTHER})).status_code == 403
            assert (await client.post("daily-limits/refresh", json={"account": OTHER})).status_code == 403
            assert (await client.post("daily-limits/settings", json={"auto_from_fbtool": "0"})).status_code == 422
            toggled = await client.post("daily-limits/settings", json={"auto_from_fbtool": False})
            assert toggled.json() == {"ok": True, "auto_from_fbtool": False}
            assert not requests
            refreshed = await client.post("daily-limits/refresh")
            data = refreshed.json()
            assert data["ok"] is True and data["auto_from_fbtool"] is False
            assert [(r["account"], r["ad_account_id"]) for r in data["items"]] == [(PROFILE, AD), (PROFILE, AD2)]
            assert [(r["daily_spend_limit"], r["freshness"]) for r in data["items"]] == [("250.50", "fresh"), (None, "unknown")]
            assert data["stale_after_seconds"] == 86400
            assert [r["account"] for r in data["profiles"]] == [PROFILE]
            assert data["profiles"][0]["freshness"] == "fresh"
            assert db.one("SELECT 1 FROM fb_ad_account_limits WHERE ad_account_id=?", (FOREIGN,)) is None
        async with miniapp_client(viewer) as client:
            assert (await client.get("daily-limits")).status_code == 403
            assert (await client.post("daily-limits/refresh")).status_code == 403
            assert (await client.post("daily-limits/settings", json={"auto_from_fbtool": True})).status_code == 403
        async with miniapp_client(unassigned) as client:
            assert (await client.get("daily-limits")).json()["items"] == []
            assert (await client.post("daily-limits/refresh")).status_code == 403
            assert (await client.post("daily-limits/settings", json={"auto_from_fbtool": True})).status_code == 403
        async with miniapp_client(OWNER) as client:
            toggled = await client.post("daily-limits/settings", json={"auto_from_fbtool": True})
            assert toggled.json() == {"ok": True, "auto_from_fbtool": True}
            assert len((await client.get("daily-limits")).json()["items"]) == 4

    run(go())
    assert [(r.url.params["account"], r.url.params["refresh"]) for r in requests] == [(PROFILE, "true")]


def test_manual_refresh_honors_quota_without_following_read_only_write_gate(remote):
    requests, _ = remote
    db.set_setting("write_enabled", "0")
    quota_day = fbtool.quota()["day"]
    db.exe("INSERT INTO fb_quota(day,used,left_reported) VALUES (?,?,?)", (quota_day, 100, 0))

    async def go():
        async with miniapp_client(BUYER) as client:
            denied = (await client.post("daily-limits/refresh")).json()
            assert denied["ok"] is False and "квота" in denied["profiles"][0]["error"]
            assert denied["items"][0]["daily_spend_limit"] is None and not requests
            db.exe("UPDATE fb_quota SET used=99,left_reported=1")
            accepted = (await client.post("daily-limits/refresh")).json()
            assert accepted["ok"] is True and accepted["items"][0]["daily_spend_limit"] == "250.50"
            throttled = (await client.post("daily-limits/refresh")).json()
            assert throttled["ok"] is False and throttled["profiles"][0]["error"]
            assert len(requests) == 1 and fbtool.quota()["left"] == 1

    run(go())


def test_initial_stale_snapshot_is_not_fresh_or_zero(remote):
    _, responses = remote
    responses[PROFILE].update(stale=True, items=[item(), item(AD2, "2_0", "ok")])
    run(scheduler.sync_daily_limits())

    async def go():
        async with miniapp_client(BUYER) as client:
            result = (await client.get("daily-limits")).json()
            known, unknown = result["items"]
            assert known["freshness"] == "stale" and known["daily_spend_limit"] == "250.50"
            assert unknown["freshness"] == "unknown" and unknown["daily_spend_limit"] is None
            assert result["profiles"][0]["stale"] and result["profiles"][0]["error"]

    run(go())


def test_old_db_migrates_without_changing_quota_or_settings(tmp_path, env):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE settings (key TEXT PRIMARY KEY,value TEXT);"
                           "INSERT INTO settings VALUES ('write_enabled','0');"
                           "CREATE TABLE fb_quota(day TEXT PRIMARY KEY,used INTEGER,left_reported INTEGER);"
                           "INSERT INTO fb_quota VALUES ('2026-11-28',11,89);")
    db.reset()
    config.settings.db_path = str(path)
    assert db.get_setting("fb_dsl_auto_sync") == "1"
    assert db.get_setting("write_enabled") == "0"
    assert db.one("SELECT used,left_reported FROM fb_quota") == {"used": 11, "left_reported": 89}
    assert db.q("SELECT * FROM fb_ad_account_limits") == []
    db.set_setting("fb_dsl_auto_sync", "0")
    db.reset()
    assert db.get_setting("fb_dsl_auto_sync") == "0"


def test_options_and_preview_sum_only_known_daily_budgets(remote, monkeypatch):
    requests, _ = remote
    run(scheduler.sync_daily_limits())
    db.exe("UPDATE fb_ad_account_limits SET source_synced_at='2000-01-01T00:00:00Z' "
           "WHERE fb_profile=? AND ad_account_id=?", (PROFILE, AD2))
    cabinets.claim(BUYER["id"], PROFILE, "203")
    stats_calls = []

    def stat(cid, sid, **budgets):
        return {"account": PROFILE, "ad_account_id": AD, "campaign_id": cid, "adset_id": sid,
                "campaign_effective_status": "ACTIVE", "adset_effective_status": "ACTIVE",
                "currency": "USD", **budgets}

    async def stats(account):
        stats_calls.append(account)
        return {"rows": [stat("11", "113", campaign_daily_budget="25.10", adset_daily_budget="10"),
                         stat("11", "114", campaign_daily_budget="25.10", adset_daily_budget="10"),
                         stat("12", "121", adset_daily_budget="5.30"), stat("12", "121", adset_daily_budget="5.30"),
                         stat("13", "131", campaign_lifetime_budget="90", adset_daily_budget="10"),
                         stat("14", "141", adset_lifetime_budget="90", adset_daily_budget="10"),
                         stat("15", "151", adset_daily_budget="4"),
                         stat("16", "161", adset_daily_budget="50", adset_effective_status="PAUSED"),
                         {**stat("17", "171", campaign_daily_budget="90"), "ad_account_id": FOREIGN}]}

    async def ad_accounts(account):
        return [{"id": ad, "usable": True, "daily_spend_limit": 9876, "spend_cap": 9999}
                for ad in (AD, AD2, "203", FOREIGN)]

    presets = [{"id": "10", "name": "UZ // Test [TEAM_A]", "geo": "UZ", "budget_type": "daily", "budget_object": "adset"}]

    async def list_presets():
        return presets

    monkeypatch.setattr(bridge, "stats", stats)
    monkeypatch.setattr(bridge, "ad_accounts", ad_accounts)
    monkeypatch.setattr(bridge, "presets", list_presets)
    jobs = [{"ad_account": AD, "status": "queued", "spec": {"budget": "8.20", "adsets": 3,
             "budget_type": "daily", "budget_object": "adset"}},
            {"ad_account": AD, "status": "queued", "spec": {"budget": "99", "adsets": 3,
             "budget_type": "lifetime", "budget_object": "adset"}},
            {"ad_account": AD, "status": "creating", "campaign_ids": ["15"],
             "spec": {"budget": "4", "adsets": 1, "budget_type": "daily", "budget_object": "adset"}}]
    db.exe("INSERT INTO fb_batches(id,account,jobs,status) VALUES (?,?,?,?)", ("batch", PROFILE, db.jdump(jobs), "running"))
    quota_before = fbtool.quota()

    async def go():
        async with miniapp_client(BUYER) as client:
            result = await client.get("ad-accounts", params={"account": PROFILE})
            assert result.status_code == 200, result.text
            options = {row["id"]: row for row in result.json()["ad_accounts"]}
            assert all(key not in options[FOREIGN] for key in ("daily_limit", "daily_spend_limit", "spend_cap"))
            assert options[AD]["daily_limit"]["planned_queue_budget"] == "59.00"
            assert options[AD]["daily_limit"]["daily_spend_limit"] == "250.50"
            assert options[AD2]["daily_limit"]["stale"] and options[AD2]["daily_limit"]["daily_spend_limit"] is None
            assert options["203"]["daily_limit"]["freshness"] == "unknown"
            body = {"preview": True, "account": PROFILE, "campaign_id": 2, "preset": "10", "budget": "2.20",
                    "ad_accounts": [AD, AD2, "203"], "adsets": 3, "creatives": ["/media/a.jpg", "/media/b.jpg"]}
            preview = await client.post("launch", json=body)
            assert preview.status_code == 200, preview.text
            plan = preview.json()
            assert plan["per_ad"][AD]["daily_limit"]["planned_queue_budget"] == "72.20"
            assert all(pair["daily_limit"] == plan["per_ad"][pair["ad_account_id"]]["daily_limit"] for pair in plan["pairs"])
            assert any(c["code"] == "daily_limit_unknown" and c["severity"] == "warning" for c in plan["conflicts"])
            assert db.one("SELECT COUNT(*) AS n FROM fb_batches")["n"] == 1
            presets[0]["budget_type"] = "lifetime"
            preview = await client.post("launch", json=body)
            assert preview.json()["per_ad"][AD]["daily_limit"]["planned_queue_budget"] == "59.00"
            assert preview.json()["estimated_total_budget"] is None
            assert all(pair["estimated_daily_budget"] is None for pair in preview.json()["pairs"])
            del presets[0]["budget_type"]
            preview = await client.post("launch", json=body)
            assert preview.json()["per_ad"][AD]["daily_limit"]["planned_queue_budget"] == "59.00"
            assert any(c["code"] == "planned_daily_budget_unknown" for c in preview.json()["conflicts"])

    run(go())
    assert stats_calls == [PROFILE]  # an options read and all previews share one profile snapshot
    assert len(requests) == 2
    assert fbtool.quota() == quota_before

from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, actions, bridge, bulka, bulka_stats, cabinets, config, db, fbtool, providers
from app.access import Scope
from app.main import app
from tests.conftest import OWNER, run


DAY = date(2026, 12, 1)


def snapshot(spend, label):
    return {"data": [{"account_id": "401", "id": "act_401", "currency": "USD", "name": label,
                      "ads": {"data": [{"id": "404", "name": label, "effective_status": "ACTIVE",
                                        "adset": {"id": "403"}, "campaign": {"id": "402"},
                                        "insights": {"data": [{"date_start": str(DAY), "date_stop": str(DAY),
                                                                "impressions": "100", "clicks": "5", "spend": str(spend),
                                                                "actions": []}]}}]}}], "requestsLeft": 200}


@pytest.mark.parametrize("first_service", ["bulka", "fbtool"])
def test_shared_ad_keeps_both_observed_values_and_one_consolidated_day(env, monkeypatch, first_service):
    monkeypatch.setattr(fbtool.sem, "period_range", lambda period: (DAY, DAY, ""))
    async def tracker(*args, **kwargs):
        return {"rows": []}
    monkeypatch.setattr(fbtool.keitaro, "report", tracker)
    if first_service == "fbtool":
        fbtool._store_stats("801", snapshot(17, "FB Tool"))
    bulka_stats.store("con_team", snapshot(23, "Булка"), DAY, DAY)
    if first_service == "bulka":
        fbtool._store_stats("801", snapshot(17, "FB Tool"), source_is_bridge=True)
    for service, account, expected in (("fbtool", None, 17), ("bulka", "bulka:con_team", 23)):
        report = run(fbtool.report(Scope(1, "owner"), level="ad", account=account, provider=service))
        assert report["count"] == 1
        assert report["total_spend"] == expected
    combined = run(fbtool.report(Scope(1, "owner"), level="ad"))
    assert combined["count"] == 1
    assert combined["total_spend"] == (23 if first_service == "bulka" else 17)


def test_provider_quota_does_not_skip_other_source(env, monkeypatch):
    monkeypatch.setattr(config.settings, "bulka_api_key", "test-bulka")
    monkeypatch.setattr(bridge, "enabled", lambda: False)
    monkeypatch.setattr(fbtool.sem, "today", lambda: DAY)
    calls = []

    def handle(request):
        calls.append("fbtool")
        return httpx.Response(200, json={"success": False, "message": "Daily request limit exceeded"})

    async def read_bulka(account, first, last):
        calls.append("bulka")
        return snapshot(9, "Булка")

    monkeypatch.setattr(fbtool, "transport", httpx.MockTransport(handle))
    monkeypatch.setattr(bulka, "statistics", read_bulka)
    result = run(fbtool.sync_stats(days=1, on_demand=True, accounts=["801", "802", "bulka:con_team"]))
    assert calls == ["fbtool", "bulka"]
    assert fbtool.quota()["left"] == 0
    assert result["accounts"] == 1 and result["ads"] == 1
    assert db.one("SELECT spend FROM fb_stats WHERE ad_id='404'")["spend"] == 9


def test_bound_account_reads_old_history_once_and_never_uses_fbtool_bridge(env, monkeypatch):
    from app import meta_graph
    monkeypatch.setattr(fbtool.sem, "period_range", lambda period: (DAY, DAY, ""))
    async def tracker(*args, **kwargs):
        return {"rows": []}
    monkeypatch.setattr(fbtool.keitaro, "report", tracker)
    fbtool._store_stats("801", snapshot(15, "FB Tool"))
    cabinets.claim(1, "801", "401")
    db.exe("INSERT INTO fb_bulka_bindings(account,external_id,meta_profile_id,bound_at) VALUES(?,?,?,?)",
           ("801", "con_team", "901", "2026-12-02T10:00:00Z"))
    assert providers.bulka_account_id("con_team") == "801"
    assert "801" not in cabinets.accounts_in_use()
    before = run(fbtool.report(Scope(1, "owner"), level="ad", account="801", provider="bulka"))
    assert before["total_spend"] == 15
    bulka_stats.store("con_team", snapshot(21, "Булка"), DAY, DAY)
    after = run(fbtool.report(Scope(1, "owner"), level="ad", account="801", provider="bulka"))
    assert after["total_spend"] == 21 and after["count"] == 1
    with pytest.raises(bridge.BridgeError, match="Булка"):
        run(bridge.stats("801"))

    async def legacy_graph():
        async with meta_graph.profile("801"):
            pytest.fail("The legacy client opened a migrated profile")
    with pytest.raises(meta_graph.GraphError, match="Булка"):
        run(legacy_graph())


def test_cabinet_cannot_be_claimed_again_via_old_source(env):
    cabinets.claim(1, "bulka:con_team", "401")
    with pytest.raises(cabinets.CabinetError, match="другую программу"):
        cabinets.claim(2, "801", "401")
    assert cabinets.owner_of("bulka:con_team", "401")["user_id"] == 1


def test_legacy_report_action_uses_its_observed_profile_and_keeps_bulka_state(env, monkeypatch):
    access.touch_user(OWNER)
    owner = OWNER["id"]
    cabinets.claim(owner, "801", "401")
    bulka_stats.store("con_team", snapshot(23, "Булка"), DAY, DAY)
    fbtool._store_stats("801", snapshot(17, "FB Tool"), source_is_bridge=True)
    monkeypatch.setattr(fbtool.sem, "period_range", lambda period: (DAY, DAY, ""))
    calls = []

    async def original_call(method, **kwargs):
        assert method == "status"
        calls.append((kwargs["params"]["account"], kwargs["data"]["id"], kwargs["data"]["action"]))
        return {"success": True}

    monkeypatch.setattr(fbtool, "_call", original_call)
    headers = {"X-Init-Data": access.sign_init_data(OWNER, config.settings.bot_token)}
    with TestClient(app) as client:
        row = client.get("/api/fb/report?level=ad", headers=headers).json()["rows"][0]
        assert (row["source_profile"], row["source_cabinet"]) == ("801", "401")
        payload = {"level": "ad", "fb_id": row["id"], "source_profile": row["source_profile"],
                   "source_cabinet": row["source_cabinet"], "run": False}
        assert client.post("/api/fb/status/plan", headers=headers, json={**payload, "source_profile": "802"}).status_code == 400
        response = client.post("/api/fb/status/plan", headers=headers, json=payload)
        assert response.status_code == 200
        result = run(actions.apply(response.json()["id"], owner))
        assert result["status"] == "applied"
    assert calls == [("801", "404", "stop")]
    assert fbtool.fbtool_entity_rows("ad", "404", "801")[0]["effective_status"] == "PAUSED"
    assert db.one("SELECT effective_status FROM fb_ads WHERE ad_id='404'")["effective_status"] == "ACTIVE"


def test_consolidated_report_keeps_days_observed_only_by_second_provider(env, monkeypatch):
    tomorrow = DAY + timedelta(days=1)
    monkeypatch.setattr(fbtool.sem, "period_range", lambda period: (DAY, tomorrow, ""))
    fbtool._store_stats("801", snapshot(17, "FB Tool"))
    later = snapshot(23, "Булка")
    later["data"][0]["ads"]["data"][0]["insights"]["data"][0].update(date_start=str(tomorrow), date_stop=str(tomorrow))
    bulka_stats.store("con_team", later, tomorrow, tomorrow)
    report = run(fbtool.report(Scope(1, "owner"), level="ad"))
    assert report["count"] == 1
    assert report["total_spend"] == 40
    assert run(fbtool.report(Scope(1, "owner"), level="ad", provider="fbtool"))["total_spend"] == 17


def test_old_route_cannot_release_bulka_cabinet(env):
    access.touch_user(OWNER)
    cabinets.claim(OWNER["id"], "bulka:con_team", "401")
    headers = {"X-Init-Data": access.sign_init_data(OWNER, config.settings.bot_token)}
    target = {"account": "bulka:con_team", "ad_account": "401"}
    with TestClient(app) as client:
        assert client.post("/api/fb/cabinets/remove", headers=headers, json=target).status_code == 409
        db.set_setting("write_enabled", 0)
        assert client.post("/api/fb/cabinets/remove", headers=headers, json=target).status_code == 409
    assert cabinets.owner_of("bulka:con_team", "401")["user_id"] == OWNER["id"]


def test_historical_shared_fbtool_spend_uses_current_status_for_the_action(env, monkeypatch):
    tomorrow = DAY + timedelta(days=1)
    bulka_stats.store("con_team", snapshot(23, "Булка"), DAY, DAY)
    old = snapshot(17, "FB Tool")
    old["data"][0]["ads"]["data"][0]["effective_status"] = "PAUSED"
    fbtool._store_stats("801", old, source_is_bridge=True)
    latest = snapshot(3, "FB Tool")
    latest["data"][0]["ads"]["data"][0]["insights"]["data"][0].update(date_start=str(tomorrow), date_stop=str(tomorrow))
    fbtool._store_stats("801", latest, source_is_bridge=True)
    for end, expected in ((DAY, 17), (tomorrow, 20)):
        monkeypatch.setattr(fbtool.sem, "period_range", lambda period: (DAY, end, ""))
        row = run(fbtool.report(Scope(1, "owner"), level="ad", provider="fbtool"))["rows"][0]
        assert row["spend"] == expected
        assert (row["status"], row["source_profile"]) == ("ACTIVE", "801")

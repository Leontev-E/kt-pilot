"""Every member of the bot launches from their own FBTool cabinets (owner, 2026-10-16)."""

import pytest
from fastapi.testclient import TestClient

from app import access, autopilot, bridge, cabinets, config, db
from tests.conftest import BUYER, OWNER

ACC, OTHER_ACC = "19046776", "18818551"
SECOND = {"id": 5002, "first_name": "Alfa", "username": "NurSalAlfa65577"}


@pytest.fixture
def fb(env, monkeypatch):
    access.touch_user(OWNER)
    for u in (BUYER, SECOND):
        access.touch_user(u)
        access.set_role(u["id"], "buyer", [5], OWNER["id"])
    granted = []

    async def ad_accounts(account):
        return [{"id": "777", "usable": True}, {"id": "888", "usable": True}] if account == OTHER_ACC else \
               [{"id": "1453011756649103", "usable": True}]

    async def set_granted(accounts, caller=""):
        granted[:] = list(accounts)
        return {"fence": sorted(set(accounts) | {ACC})}

    monkeypatch.setattr(bridge, "enabled", lambda: True)
    monkeypatch.setattr(bridge, "ad_accounts", ad_accounts)
    monkeypatch.setattr(bridge, "set_granted", set_granted)
    db.set_setting("write_enabled", "1")
    return granted


def head(user):
    return {"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)}


def test_a_cabinet_belongs_to_one_person_and_opens_its_account_on_the_bridge(fb):
    from app.main import app
    with TestClient(app) as c:
        r = c.post("/api/fb/cabinets/add", json={"account": OTHER_ACC, "ad_account": "777", "account_name": "Alfa"},
                   headers=head(SECOND))
        assert r.status_code == 200 and [x["ad_account"] for x in r.json()["mine"]] == ["777"]
        assert OTHER_ACC in fb                                             # the bridge may now write there
        r = c.post("/api/fb/cabinets/add", json={"account": OTHER_ACC, "ad_account": "777"}, headers=head(BUYER))
        assert r.status_code == 409 and "уже у" in r.json()["error"]
        rows = c.get(f"/api/fb/ad-accounts?account={OTHER_ACC}", headers=head(BUYER)).json()["ad_accounts"]
        assert {r["id"]: (r["taken"], r["mine"]) for r in rows} == {"777": (True, False), "888": (False, False)}
        r = c.post("/api/fb/cabinets/add", json={"account": OTHER_ACC, "ad_account": "999"}, headers=head(SECOND))
        assert r.status_code == 404                                        # not a cabinet of that account


def test_a_buyer_launches_only_into_their_own_cabinets_the_owner_into_any(fb):
    cabinets.claim(SECOND["id"], OTHER_ACC, "777")
    body = {"account": OTHER_ACC, "ad_accounts": ["777"], "campaign_id": 125, "creatives": [{"path": "/x.jpg"}],
            "preview": True}
    from app.main import app
    with TestClient(app) as c:
        r = c.post("/api/fb/launch", json=body, headers=head(BUYER))
        assert r.status_code == 403 and "только он сам" in r.json()["error"]
        r = c.post("/api/fb/launch", json={**body, "ad_accounts": ["888"]}, headers=head(SECOND))
        assert r.status_code == 403 and "не добавлен" in r.json()["error"]
        assert c.get("/api/fb/state", headers=head(BUYER)).status_code in (200, 502)
    assert cabinets.may_launch(access.scope_for(OWNER["id"]), OTHER_ACC, "777") == ""
    assert cabinets.may_launch(access.scope_for(SECOND["id"]), OTHER_ACC, "777") == ""


def test_only_its_owner_or_the_bot_owner_takes_a_cabinet_back(fb):
    cabinets.claim(SECOND["id"], OTHER_ACC, "777")
    with pytest.raises(cabinets.CabinetError):
        cabinets.release(access.scope_for(BUYER["id"]), OTHER_ACC, "777")
    assert cabinets.release(access.scope_for(OWNER["id"]), OTHER_ACC, "777")
    assert cabinets.owner_of(OTHER_ACC, "777") is None


def test_an_account_the_autopilot_runs_a_campaign_in_stays_open_after_its_cabinet_is_given_up(fb):
    cabinets.claim(SECOND["id"], OTHER_ACC, "777")
    autopilot.manage("120254900000000066", OTHER_ACC, "777", "UZ // DemoOffer · x", 125, SECOND["id"])
    cabinets.release(access.scope_for(SECOND["id"]), OTHER_ACC, "777")
    assert OTHER_ACC in cabinets.accounts_in_use()


def test_the_cabinets_launched_from_so_far_become_the_owners_on_the_first_start(fb):
    autopilot.manage("120254687106370066", ACC, "1453011756649103", "UZ // DemoOffer", 125, OWNER["id"])
    assert cabinets.seed() == 1
    assert cabinets.owner_of(ACC, "1453011756649103")["user_id"] == OWNER["id"]
    assert cabinets.seed() == 0                                            # only once


def test_a_viewer_cannot_launch_or_take_cabinets(fb):
    access.set_role(BUYER["id"], "viewer", [5], OWNER["id"])
    from app.main import app
    with TestClient(app) as c:
        r = c.post("/api/fb/cabinets/add", json={"account": OTHER_ACC, "ad_account": "777"}, headers=head(BUYER))
        assert r.status_code == 403

import asyncio
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, bulka, cabinets, config, db, fbtool, providers
from tests.conftest import BUYER, OWNER, BUYER2


PROFILE = "con_first"
MY_CABINET = "12345"
FREE_CABINET = "23456"
OTHER_CABINET = "34567"
PRESET = "preset_team"
BASE = "/api/fb/bulka"


def headers(user):
    return {"X-Init-Data": access.sign_init_data(user, config.settings.bot_token)}


class Service:
    def __init__(self):
        self.prepares = []
        self.runtime_inputs = []
        self.submissions = []
        self.lookups = []
        self.prepare_error = self.submit_error = self.job = None
        self.before_cabinet_reply = None
        self.confirm_started = self.allow_confirm = None
        self.cabinet_ids = [MY_CABINET, FREE_CABINET, OTHER_CABINET]
        self.preset_version = 3

    async def accounts(self):
        return [{"id": PROFILE, "name": "Профиль A", "status": "1", "account_id": "private-id", "cookie": "private"}]

    async def ad_accounts(self, account):
        if self.before_cabinet_reply:
            self.before_cabinet_reply()
        return [{"id": f"act_{i}", "account_id": i, "name": f"Кабинет {i}", "currency": "USD",
                 "funding_source_details": {"private": "do not return"}} for i in self.cabinet_ids]

    async def presets(self):
        return [{"id": PRESET, "name": "Пресет A", "version": self.preset_version, "objective": "OUTCOME_TRAFFIC",
                 "settings": {"private": "do not return"}}]

    async def prepare_launch(self, account, ad_accounts, preset_id, *, expected_template_version=None, runtime_overrides=None):
        self.prepares.append((account, ad_accounts, preset_id, expected_template_version))
        self.runtime_inputs.append(runtime_overrides)
        if self.prepare_error:
            raise self.prepare_error
        return {"success": True, "status": "planned", "would_execute": False, "valid": True,
                "delivery_status": "PAUSED", "total": len(ad_accounts), "plan_id": "plan_remote",
                "request_hash": "1" * 64}

    async def submit_launch(self, plan_id, expected_request_hash):
        self.submissions.append((plan_id, expected_request_hash))
        if self.confirm_started:
            self.confirm_started.set()
            await asyncio.to_thread(self.allow_confirm.wait, 3)
        if self.submit_error:
            raise self.submit_error
        return {"job_id": "job_remote", "plan_id": "plan_remote", "status": "queued", "type": "launch",
                "delivery_status": "PAUSED", "success": False, "unknown_outcome": False}

    async def get_launch(self, *, plan_id=None, job_id=None):
        self.lookups.append((plan_id, job_id))
        return self.job


@pytest.fixture
def api(env, monkeypatch):
    from app.main import app

    service = Service()
    for name in ("accounts", "ad_accounts", "presets", "prepare_launch", "submit_launch", "get_launch"):
        monkeypatch.setattr(bulka, name, getattr(service, name))
    monkeypatch.setattr(providers, "bulka_enabled", lambda: True)
    for u in (OWNER, BUYER, BUYER2):
        access.touch_user(u)
    for u in (BUYER, BUYER2):
        access.set_role(u["id"], "buyer", [4], OWNER["id"])
    account = providers.bulka_account_id(PROFILE)
    cabinets.claim(BUYER["id"], account, MY_CABINET)
    cabinets.claim(BUYER2["id"], account, OTHER_CABINET)
    db.set_setting("write_enabled", "1")
    with TestClient(app) as client:
        yield client, service


def spec(**changes):
    return {"request_id": "qa-bulka-click-0123", "account": PROFILE, "ad_accounts": [MY_CABINET],
            "preset_id": PRESET, "expected_template_version": 3, **changes}


def plan(client, **changes):
    response = client.post(BASE + "/launch/plan", headers=headers(BUYER), json=spec(**changes))
    assert response.status_code == 200, response.text
    return response.json()


def confirm(client, p, user=BUYER, **extra):
    return client.post(BASE + "/launch/confirm", headers=headers(user), json={"plan_id": p["plan_id"], **extra})


def test_real_telegram_gate_and_safe_discovery(api):
    client, _ = api
    assert client.get(BASE + "/accounts").status_code == 401
    account = client.get(BASE + "/accounts", headers=headers(BUYER)).json()["accounts"][0]
    assert account == {"id": PROFILE, "name": "Профиль A", "status": "1",
                       "authorization_health": {"checked_at": None, "state": "unknown"}}
    cabinets_response = client.get(BASE + "/ad-accounts", params={"account": PROFILE}, headers=headers(BUYER))
    assert cabinets_response.status_code == 200
    rows = {r["id"]: r for r in cabinets_response.json()["ad_accounts"]}
    assert set(rows) == {MY_CABINET, FREE_CABINET}
    assert rows[MY_CABINET]["mine"] and rows[MY_CABINET]["can_launch"]
    assert rows[FREE_CABINET]["available"] and not rows[FREE_CABINET]["can_launch"]
    assert "private" not in cabinets_response.text
    presets_response = client.get(BASE + "/presets", headers=headers(BUYER))
    assert "settings" not in presets_response.text and presets_response.json()["presets"][0]["id"] == PRESET


def test_claim_checks_provider_membership_global_owner_and_release(api):
    client, _ = api
    def claim(cab, user=BUYER):
        return client.post(BASE + "/cabinets/claim", headers=headers(user), json={"account": PROFILE, "ad_account": cab})
    assert claim("999").status_code == 404
    assert claim(OTHER_CABINET).status_code in (403, 409)
    cabinets.claim(BUYER2["id"], "legacy123", FREE_CABINET)
    assert claim(FREE_CABINET).status_code in (403, 409)
    assert FREE_CABINET not in [r["id"] for r in client.get(BASE+"/ad-accounts", params={"account": PROFILE}, headers=headers(BUYER)).json()["ad_accounts"]]
    db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?", ("legacy123", FREE_CABINET))
    assert claim(FREE_CABINET).status_code == 200
    assert claim(FREE_CABINET).status_code == 200
    local = providers.bulka_account_id(PROFILE)
    assert cabinets.owner_of(local, FREE_CABINET)["user_id"] == BUYER["id"]
    req = {"account": PROFILE, "ad_account": FREE_CABINET}
    assert client.post(BASE + "/cabinets/release", headers=headers(BUYER2), json=req).status_code == 403
    assert client.post(BASE + "/cabinets/release", headers=headers(BUYER), json=req).status_code == 200
    assert cabinets.owner_of(local, FREE_CABINET) is None


def test_preview_is_immutable_idempotent_and_user_bound(api):
    client, svc = api
    p = plan(client)
    assert p["status"] == "prepared" and p["can_confirm"] and p["delivery_status"] == "PAUSED"
    assert p["ad_account_names"] == {MY_CABINET: f"Кабинет {MY_CABINET}"}
    assert p["plan_id"] != "plan_remote" and not set(p) & {"provider_hash", "request_hash", "provider_plan_id"}
    assert plan(client)["plan_id"] == p["plan_id"] and len(svc.prepares) == 1
    changed = client.post(BASE + "/launch/plan", headers=headers(BUYER), json=spec(preset_id="different"))
    assert changed.status_code == 409 and len(svc.prepares) == 1
    assert client.get(BASE+"/launch/by-request/" + spec()["request_id"], headers=headers(BUYER2)).status_code == 404
    assert client.get(BASE+"/launch/" + p["plan_id"], headers=headers(BUYER2)).status_code == 404
    assert confirm(client, p, BUYER2).status_code == 404
    assert confirm(client, p, account="different").status_code == 422
    assert not svc.submissions
    q = confirm(client, p)
    assert q.status_code == 200 and q.json()["status"] == "submitted" and q.json()["job_id"] == "job_remote"
    assert confirm(client, p).json()["job_id"] == "job_remote"
    assert svc.submissions == [("plan_remote", "1" * 64)]


def test_runtime_inputs_are_sealed_shown_before_submit_and_hidden_after_release(api):
    client, svc = api
    runtime = {"destination_url":"https://qa.example/offer?campaign=321", "page_id":"987654",
               "media_ids":["img_qa", "asset-other"], "pixel_id":"876543"}
    p = plan(client, runtime_overrides=runtime)
    assert p["runtime_overrides"] == runtime and p["missing_fields"] == [] and svc.runtime_inputs == [runtime]
    same = plan(client, runtime_overrides=runtime)
    assert same["plan_id"] == p["plan_id"] and len(svc.prepares) == 1
    for key, value in (("destination_url","https://qa.example/changed"),("page_id","987655"),
                       ("media_ids",["img_qa"]),("pixel_id","876544")):
        changed = client.post(BASE+"/launch/plan", headers=headers(BUYER),
                              json=spec(runtime_overrides={**runtime, key:value}))
        assert changed.status_code == 409
    extra = confirm(client, p, runtime_overrides={"page_id":"22222"})
    assert extra.status_code == 422 and not svc.submissions
    assert confirm(client, p).json()["runtime_overrides"] == runtime and len(svc.submissions) == 1
    local = providers.bulka_account_id(PROFILE)
    db.exe("DELETE FROM fb_cabinets WHERE account=? AND ad_account=?", (local, MY_CABINET))
    limited = client.get(BASE + "/launch/" + p["plan_id"], headers=headers(BUYER))
    assert limited.status_code == 200 and limited.json()["limited"] and limited.json()["runtime_overrides"] == {}
    assert "qa.example" not in limited.text and "img_qa" not in limited.text


def test_empty_runtime_matches_a_plan_fingerprint_saved_before_the_new_fields(api):
    client, svc = api
    original = spec()
    request = {k:v for k,v in original.items() if k != "request_id"}
    old_hash = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    p = plan(client)
    row = db.one("SELECT request_fingerprint FROM bulka_launch_plans WHERE id=?", (p["plan_id"],))
    assert row["request_fingerprint"] == old_hash
    assert plan(client, runtime_overrides={})["plan_id"] == p["plan_id"]
    assert plan(client, runtime_overrides={"page_id":"", "media_ids":[]})["plan_id"] == p["plan_id"]
    assert not p["runtime_overrides"] and len(svc.prepares) == 1


def test_invalid_selections_cannot_expand_remote_scope_or_echo_credentials(api):
    client, svc = api
    for runtime in ({"account_ids":["act_99999"]}, {"connection_id":"other"}, {"status":"ACTIVE"},
                    {"destination_url":"https://buyer:fixture-private@qa.example/offer"}):
        r = client.post(BASE+"/launch/plan",headers=headers(BUYER),json=spec(runtime_overrides=runtime))
        assert r.status_code == 422 and "fixture-private" not in r.text
    assert not svc.prepares and not db.q("SELECT id FROM bulka_launch_plans")


def test_known_runtime_requirements_persist_on_rejected_receipt(api):
    client, svc = api
    svc.prepare_error = bulka.BulkaError("Требуются параметры запуска.", status_code=422,
                                         missing_fields=("destination_url","page_id","media_ids"))
    p = plan(client)
    assert p["status"] == "rejected" and set(p["missing_fields"]) == {"destination_url","page_id","media_ids"}
    assert client.get(BASE+"/launch/"+p["plan_id"],headers=headers(BUYER)).json()["missing_fields"] == p["missing_fields"]
    assert not svc.submissions


@pytest.mark.parametrize("change,status", [("write", 409), ("role", 403), ("claim", 403), ("provider", 409)])
def test_revalidation_after_provider_read_blocks_submission(api, change, status):
    client, svc = api
    p = plan(client)
    def change_permission():
        if change == "write":
            db.set_setting("write_enabled", "0")
        elif change == "role":
            access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
        elif change == "claim":
            db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?",
                   (BUYER2["id"], providers.bulka_account_id(PROFILE), MY_CABINET))
        elif change == "provider":
            svc.cabinet_ids = []
    svc.before_cabinet_reply = change_permission
    assert confirm(client, p).status_code == status and not svc.submissions


def test_mixed_foreign_cabinet_expired_plan_and_changed_preset(api):
    client, svc = api
    bad = client.post(BASE + "/launch/plan", headers=headers(BUYER), json=spec(ad_accounts=[MY_CABINET, OTHER_CABINET]))
    assert bad.status_code == 403 and not svc.prepares
    bad = client.post(BASE + "/launch/plan", headers=headers(BUYER), json=spec(expected_template_version=2))
    assert bad.status_code == 409 and not svc.prepares
    p = plan(client)
    db.exe("UPDATE bulka_launch_plans SET expires_at=? WHERE id=?", (time.time()-1, p["plan_id"]))
    r = confirm(client, p)
    assert r.json()["status"] == "expired" and not r.json()["can_confirm"] and not svc.submissions


def test_concurrent_confirm_crosses_provider_boundary_once(api):
    client, svc = api
    p = plan(client)
    svc.confirm_started, svc.allow_confirm = threading.Event(), threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(confirm, client, p)
        assert svc.confirm_started.wait(3)
        second = confirm(client, p)
        assert second.status_code == 200 and second.json()["status"] == "submitting"
        svc.allow_confirm.set()
        assert first.result(3).json()["status"] == "submitted"
    assert len(svc.submissions) == 1


def test_unknown_submission_recovers_only_with_matching_provider_job(api):
    client, svc = api
    p = plan(client)
    svc.submit_error = bulka.BulkaUnknownOutcome("Булка не подтвердила приём")
    uncertain = confirm(client, p)
    assert uncertain.status_code == 200 and uncertain.json()["status"] == "unknown"
    assert confirm(client, p).json()["status"] == "unknown" and len(svc.submissions) == 1
    assert client.get(BASE + "/launch/" + p["plan_id"], headers=headers(BUYER)).json()["status"] == "unknown"
    svc.job = {"job_id": "job_remote", "plan_id": "plan_remote", "type": "launch", "delivery_status": "PAUSED",
               "status": "completed", "success": True, "unknown_outcome": False}
    read = client.get(BASE + "/launch/" + p["plan_id"], headers=headers(BUYER)).json()
    assert read["status"] == "submitted" and read["provider_status"] == "completed" and read["job_id"] == "job_remote"
    assert svc.lookups[-1] == ("plan_remote", None) and len(svc.submissions) == 1


def test_unknown_preparation_survives_reload_without_making_another_plan(api):
    client, svc = api
    svc.prepare_error = bulka.BulkaUnknownOutcome("Ответ на подготовку потерян")
    p = plan(client)
    assert p["status"] == "unknown" and not p["can_confirm"]
    assert plan(client)["plan_id"] == p["plan_id"]
    recovered = client.get(BASE+"/launch/by-request/" + spec()["request_id"], headers=headers(BUYER)).json()
    assert recovered["status"] == "unknown" and recovered["job_id"] is None
    assert plan(client, request_id="other-browser-same-plan")["plan_id"] == p["plan_id"]
    assert len(svc.prepares) == 1 and not svc.submissions and not svc.lookups


def test_second_browser_with_lost_coalesced_response_recovers_after_first_confirms(api):
    client, svc = api
    first = plan(client)
    second_request = "separate-browser-request"
    initial = plan(client, request_id=second_request)
    assert initial["plan_id"] == first["plan_id"] and len(svc.prepares) == 1
    assert confirm(client, first).json()["status"] == "submitted"
    restored = client.get(BASE + "/launch/by-request/" + second_request, headers=headers(BUYER))
    assert restored.status_code == 200 and restored.json()["plan_id"] == first["plan_id"]
    assert plan(client, request_id=second_request)["status"] == "submitted"
    changed = client.post(BASE + "/launch/plan", headers=headers(BUYER),
                          json=spec(request_id=second_request, expected_template_version=4))
    assert changed.status_code == 409 and len(svc.prepares) == 1 and len(svc.submissions) == 1
    assert client.get(BASE + "/launch/by-request/" + second_request, headers=headers(BUYER2)).status_code == 404


def test_report_and_refresh_scope_are_bound_before_aggregation(api, monkeypatch):
    client, _ = api
    calls = []
    async def report(scope, period, level, search, only_active, limit, *, account, ad_accounts, provider):
        calls.append((scope.user_id, scope.groups, account, ad_accounts, provider))
        return {"rows": [], "total_spend": 0, "currencies": [], "quota": {"fbtool": "private"}, "count": 0,
                "period": {"from": "2026-01-01", "to": "2026-01-02"}, "level": level, "synced_at": "t"}
    monkeypatch.setattr(fbtool, "report", report)
    r = client.get(BASE + "/report", params={"account": PROFILE}, headers=headers(BUYER))
    assert r.status_code == 200 and "quota" not in r.json()
    assert calls == [(BUYER["id"], {4}, providers.bulka_account_id(PROFILE), {MY_CABINET}, "bulka")]
    assert client.post(BASE + "/refresh", headers=headers(BUYER), json={"account": PROFILE}).status_code == 403


def test_readback_after_cabinet_transfer_exposes_only_own_action_status(api):
    client, svc = api
    p = plan(client)
    svc.submit_error = bulka.BulkaUnknownOutcome("Ответ потерян")
    assert confirm(client, p).json()["status"] == "unknown"
    local = providers.bulka_account_id(PROFILE)
    db.exe("UPDATE fb_cabinets SET user_id=? WHERE account=? AND ad_account=?", (BUYER2["id"], local, MY_CABINET))
    svc.job = {"job_id": "job_remote", "plan_id": "plan_remote", "type": "launch", "delivery_status": "PAUSED",
               "status": "completed", "success": True, "unknown_outcome": False}
    response = client.get(BASE + "/launch/" + p["plan_id"], headers=headers(BUYER))
    body = response.json()
    assert response.status_code == 200 and body["limited"] and not body["can_confirm"]
    assert body["status"] == "submitted" and body["provider_status"] == "completed"
    for private in (MY_CABINET, PROFILE, PRESET, "job_remote", "Пресет A"):
        assert private not in response.text
    assert confirm(client, p).status_code == 403 and len(svc.submissions) == 1
    assert client.get(BASE + "/launch/" + p["plan_id"], headers=headers(BUYER2)).status_code == 404
    access.set_role(BUYER["id"], "pending", [], OWNER["id"])
    assert client.get(BASE + "/launch/" + p["plan_id"], headers=headers(BUYER)).status_code == 403


def test_provider_read_failure_keeps_saved_receipt(api, monkeypatch):
    client, svc = api
    p = plan(client)
    assert confirm(client, p).json()["job_id"] == "job_remote"
    async def throttled(**kwargs):
        raise bulka.BulkaError("Запросы временно ограничены", status_code=429, retry_after=12)
    monkeypatch.setattr(bulka, "get_launch", throttled)
    r = client.get(BASE + "/launch/" + p["plan_id"], headers=headers(BUYER))
    assert r.status_code == 200 and r.json()["job_id"] == "job_remote" and r.json()["retry_after"] == 12
    assert r.json()["refresh_error"] and len(svc.submissions) == 1


def test_duplicate_provider_plan_id_never_crosses_request_owners(api):
    client, svc = api
    first = plan(client)
    r = client.post(BASE + "/launch/plan", headers=headers(BUYER2),
                    json=spec(request_id="second-buyer-new-request", ad_accounts=[OTHER_CABINET]))
    second = r.json()
    assert r.status_code == 200 and second["plan_id"] != first["plan_id"] and second["status"] == "rejected"
    assert confirm(client, second, BUYER2).json()["status"] == "rejected" and not svc.submissions
    assert client.get(BASE + "/launch/" + first["plan_id"], headers=headers(BUYER2)).status_code == 404


def test_real_report_keeps_tracker_group_and_provider_profile_boundaries(api, monkeypatch):
    client, _ = api
    from app import semantics
    today = str(semantics.today())
    def metric(profile, cabinet, ad_id, campaign, spend):
        ad = {"ad_id": ad_id, "ad_account_id": cabinet, "ad_account_name": cabinet, "currency": "USD",
              "campaign_id": campaign, "campaign_name": campaign}
        metrics = {"day": today, "spend": spend, "impressions": 100, "clicks": 10, "link_clicks": 6, "leads_fb": 2}
        db.exe("INSERT INTO fb_bulka_metrics(profile,ad_id,day,cabinet,ad,metrics,updated_at) VALUES (?,?,?,?,?,?,?)",
               (profile, ad_id, today, cabinet, db.jdump(ad), db.jdump(metrics), db.now()))
    metric(PROFILE, MY_CABINET, "11111", "visible", 3)
    metric(PROFILE, MY_CABINET, "22222", "another-group", 100)
    metric(PROFILE, OTHER_CABINET, "33333", "another-group", 500)
    metric("con_other_profile", MY_CABINET, "11111", "other-provider-profile", 777)
    async def groups():
        return {"11111": 4, "22222": 5, "33333": 5}
    monkeypatch.setattr(fbtool, "ad_group_map", groups)
    access.set_role(BUYER["id"], "viewer", [4], OWNER["id"])
    db.exe("DELETE FROM fb_cabinets WHERE user_id=?", (BUYER["id"],))
    r = client.get(BASE + "/report", params={"account": PROFILE, "period": "today"}, headers=headers(BUYER))
    assert r.status_code == 200 and r.json()["total_spend"] == 3
    assert [row["name"] for row in r.json()["rows"]] == ["visible"]
    assert "another-group" not in r.text and "other-provider-profile" not in r.text
    assert client.get(BASE + "/accounts", headers=headers(BUYER)).json()["accounts"][0]["id"] == PROFILE
    assert client.get(BASE + "/ad-accounts", params={"account": PROFILE}, headers=headers(BUYER)).json()["ad_accounts"] == []
    assert client.get(BASE + "/presets", headers=headers(BUYER)).status_code == 403
    access.set_role(BUYER["id"], "viewer", [33], OWNER["id"])
    assert client.get(BASE + "/accounts", headers=headers(BUYER)).json()["accounts"] == []


def test_normal_http_flow_with_typed_provider_and_fbtool_disabled(env, monkeypatch):
    from app.main import app

    calls = []
    job = {"job_id": "job_typed", "plan_id": "plan_typed", "type": "launch", "delivery_status": "PAUSED",
           "created_objects": [], "results": [], "unknown_outcome": False}

    def upstream(request):
        assert request.url.host == "bulka.example.test" and request.headers["X-API-Key"] == "test-key-not-live"
        path = request.url.path.removeprefix("/api/")
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, path, body))
        if path == "get-accounts":
            response = {"0": {"id": PROFILE, "name": "Профиль A", "status": "1"}}
        elif path == "get-adaccounts":
            assert request.url.params["account"] == PROFILE
            response = {"data": [{"id": "act_" + MY_CABINET, "account_id": MY_CABINET, "name": "Кабинет A"}]}
        elif path == "get-presets":
            response = {"items": [{"id": PRESET, "version": 3, "name": "Готовый пресет"}]}
        elif path == "launch" and "preset_id" in body:
            assert body == {"preset_id": PRESET, "confirm": 1, "expected_template_version": 3, "runtime_overrides": {
                "status": "PAUSED", "connection_id": PROFILE, "account_ids": ["act_" + MY_CABINET]}}
            response = {"success": True, "status": "planned", "valid": True, "would_execute": False, "total": 1,
                        "delivery_status": "PAUSED", "request_hash": "d" * 64, "plan_id": "plan_typed"}
        elif path == "launch":
            assert body == {"plan_id": "plan_typed", "expected_request_hash": "d" * 64, "confirm": 1}
            response = {**job, "status": "queued", "success": False}
        elif path == "get-launches":
            assert dict(request.url.params) == {"job_id": "job_typed"}
            response = {**job, "status": "completed", "success": True}
        else:
            pytest.fail(f"unexpected provider endpoint {path}")
        return httpx.Response(200, json={**response, "requestsLeft": 50})

    def unexpected_fb(_):
        pytest.fail("the Bulka flow contacted FBTool")

    monkeypatch.setattr(config.settings, "fbtool_key", "")
    monkeypatch.setattr(config.settings, "bulka_api_key", "test-key-not-live")
    monkeypatch.setattr(fbtool, "transport", httpx.MockTransport(unexpected_fb))
    monkeypatch.setattr(bulka, "transport", httpx.MockTransport(upstream))
    db.set_setting("write_enabled", "1")
    access.touch_user(BUYER)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    with TestClient(app) as client:
        assert client.get(BASE+"/accounts", headers=headers(BUYER)).json()["accounts"][0]["id"] == PROFILE
        claim_input = {"account": PROFILE, "ad_account": MY_CABINET}
        assert client.post(BASE+"/cabinets/claim", headers=headers(BUYER), json=claim_input).status_code == 200
        p = plan(client)
        assert p["status"] == "prepared"
        queued = confirm(client, p).json()
        assert queued["status"] == "submitted" and queued["provider_status"] == "queued"
        read = client.get(BASE+"/launch/" + p["plan_id"], headers=headers(BUYER)).json()
        assert read["provider_status"] == "completed" and read["job_id"] == "job_typed"
        assert confirm(client, p).json()["provider_status"] == "completed"
    assert len([c for c in calls if c[0] == "POST"]) == 2

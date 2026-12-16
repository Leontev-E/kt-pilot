"""Exercise Mini App auth, SQLite and the FBTool bridge HTTP contract without live traffic."""
import asyncio
import json
from collections import Counter

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, autopilot, bridge, cabinets, config, db, rule_presets
from app.main import app
from tests.conftest import BUYER, OWNER, BUYER2

ROOT = "/api/fb/autorules"
STAMP = "2026-11-28T18:00:00Z"
TEMPLATE = {"id": "101", "name": "Pause after spend", "group_id": "8", "group_name": "Stop",
            "evaluation_type": "SCHEDULE", "conditions_summary": "spent > 1", "action_summary": "PAUSE"}
DETAILS = {"name": TEMPLATE["name"], "entity_type": "ADSET", "effective_status": "ACTIVE", "execution_type": "PAUSE",
           "conditions": [{"field": "spent", "operator": "GREATER_THAN", "value": "1"}]}


def attach(**changes):
    return {"action": "attach", "account": "10", "ad_accounts": ["11"], "type": "rule", "rule": "101", **changes}


def http_routes(router):
    for route in router.routes:
        if hasattr(route, "original_router"):
            yield from http_routes(route.original_router)
        elif getattr(route, "methods", None):
            yield from ((method, route.path) for method in route.methods)


@pytest.fixture
def api_client(env, monkeypatch):
    for user in (BUYER, OWNER, BUYER2):
        access.touch_user(user)
    access.set_role(BUYER["id"], "buyer", [4], OWNER["id"])
    access.set_role(BUYER2["id"], "buyer", [5], OWNER["id"])
    cabinets.claim(BUYER["id"], "10", "11", "Buyer cabinet", "Profile A")
    cabinets.claim(BUYER2["id"], "20", "22", "Other cabinet", "Profile B")
    asyncio.run(bridge.reset_client())
    monkeypatch.setattr(config.settings, "bridge_url", "http://isolated-bridge.test")
    monkeypatch.setattr(config.settings, "bridge_secret", "test-secret")
    calls, replies = [], {}

    def handler(request):
        assert request.headers["X-Internal-Secret"] == "test-secret"
        path = request.url.path
        payload = json.loads(request.content) if request.content else None
        calls.append((request.method, path, dict(request.url.params), payload))
        if request.method == "GET" and path == "/autorules":
            return httpx.Response(200, json={"templates": [TEMPLATE], "groups": [{"id": "8", "name": "Stop"}],
                                             "synced_at": STAMP, "write_enabled": True})
        if request.method == "GET" and path == "/autorules/101":
            return httpx.Response(200, json={**TEMPLATE, "details": DETAILS, "synced_at": STAMP, "write_enabled": True})
        if request.method == "GET" and path == "/autorules/cabinet":
            account, aid = (request.url.params[name] for name in ("account", "ad_account_id"))
            status, body = replies.get((account, aid), (200, {"account": account, "ad_account_id": aid,
                "synced_at": STAMP, "stale": False,
                "attached_rules": [{"id": "801", "name": "Independent instance", "summary": "PAUSE"}]}))
            return httpx.Response(status, json=body)
        if request.method == "POST" and path == "/autorules/preview":
            if "preview" in replies:
                status, body = replies["preview"]
                return httpx.Response(status, json=body)
            if payload["action"] in ("create", "edit"):
                return httpx.Response(200, json={"ok": True, "write_enabled": True, "fence_warnings": [], "preview": {
                    "action": payload["action"], "before_ids": ["101"],
                    "requests": [{"path": "/internal-form", "form": {"execution_type": "PAUSE", "entity_type": "ADSET",
                        "effective_status": "ACTIVE", "name": payload["fields"]["name"], "no_conditions": "1"}}],
                    "targets": [{"account": payload["account"], "template_id": payload.get("template_id")}]}})
            if payload["action"] == "detach":
                return httpx.Response(200, json={"ok": True, "fence_warnings": [], "preview": {
                    "action": "detach", "targets": [{"account": payload["account"],
                        "ad_account_ids": [payload["ad_account_id"]], "rule_ids": payload["rule_ids"]}]}})
            grouped = payload.get("targets") or [payload]
            return httpx.Response(200, json={"ok": True, "write_enabled": True, "fence_warnings": [], "preview": {
                "action": payload["action"], "requests": [{"path": "/internal-form", "form": {"opaque": "do not expose"}}],
                "targets": [{"account": t["account"], "ad_account_ids": t["ad_accounts"], "before": {}}
                            for t in grouped], "templates": [TEMPLATE]}})
        pytest.fail(f"Unexpected bridge request: {request.method} {path}")

    monkeypatch.setattr(bridge, "transport", httpx.MockTransport(handler))
    client = TestClient(app, headers={"X-Init-Data": access.sign_init_data(BUYER, config.settings.bot_token)})
    yield client, calls, replies
    client.close()
    asyncio.run(bridge.reset_client())


def test_only_read_and_preview_routes_exist_and_http_routes_are_unique():
    routes = Counter(http_routes(app))
    assert {key for key in routes if key[1].startswith(ROOT)} == {
        ("GET", ROOT + "/overview"), ("GET", ROOT + "/template/{template_id}"),
        ("GET", ROOT + "/cabinet"), ("POST", ROOT + "/preview"),
    }
    assert all(count == 1 for count in routes.values())


def test_buyer_cannot_inspect_or_preview_another_cabinet(api_client):
    client, calls, _ = api_client
    assert client.get(ROOT + "/cabinet?account=20&ad_account_id=22").status_code == 403
    assert client.get(ROOT + "/cabinet?ad_account_id=22").status_code == 403
    mixed = attach(account=None, ad_accounts=[], targets=[{"account": "10", "ad_accounts": ["11"]},
                                                         {"account": "20", "ad_accounts": ["22"]}])
    assert client.post(ROOT + "/preview", json=mixed).status_code == 403
    assert calls == []
    data = client.get(ROOT + "/overview").json()
    assert [(c["account"], c["ad_account_id"]) for c in data["cabinets"]] == [("10", "11")]
    assert not any(call[2].get("account") == "20" for call in calls)


def test_account_is_inferred_only_from_unique_authorized_pair(api_client):
    client, calls, _ = api_client
    cabinets.claim(BUYER["id"], "30", "11")
    assert client.get(ROOT + "/cabinet?ad_account_id=act_11").status_code == 409
    assert not calls
    assert client.get(ROOT + "/cabinet?ad_account_id=act_11&account=10").json()["account"] == "10"


@pytest.mark.parametrize("status,body", [(502, {"detail": "OAuthException: sensitive token sample"}),
    (200, {"error": {"code": 2500, "type": "OAuthException", "message": "sensitive token sample"}})])
def test_oauth_error_is_explicit_even_on_http_200(api_client, status, body):
    client, _, replies = api_client
    replies[("10", "11")] = (status, body)
    response = client.get(ROOT + "/overview")
    data = response.json()
    assert response.status_code == 200 and data["ok"] is False and data["read_only"] is True
    assert data["profile_errors"][0]["account"] == "10"
    assert data["profile_errors"][0]["error"]["code"] == "oauth"
    assert data["cabinets"][0]["identity_status"] == "error" and data["cabinets"][0]["ok"] is False
    assert "sensitive token sample" not in response.text


@pytest.mark.parametrize("rules", [[], [{"template_id": "101", "name": TEMPLATE["name"], "summary": "PAUSE"}],
    [{"id": "801"}, {"id": "801"}]])
def test_unidentifiable_attachments_do_not_become_confirmed(api_client, rules):
    client, _, replies = api_client
    replies[("10", "11")] = (200, {"account": "10", "ad_account_id": "11", "synced_at": STAMP,
                                   "stale": False, "attached_rules": rules})
    data = client.get(ROOT + "/cabinet?ad_account_id=11").json()
    assert data["identity_status"] == "unknown" and data["external_rules_label"] == "Внешние правила неизвестны"
    assert data["attached_instances"] == data["effective_rules"] == []


def test_stale_snapshot_cannot_confirm_current_attachments(api_client):
    client, _, replies = api_client
    replies[("10", "11")] = (200, {"account": "10", "ad_account_id": "11", "synced_at": STAMP,
        "stale": True, "attached_rules": [{"id": "802", "name": "Old", "summary": "PAUSE"}]})
    data = client.get(ROOT + "/cabinet?ad_account_id=11").json()
    assert data["identity_status"] == "unknown" and data["synced_at"] == STAMP
    assert not data["attached_instances"] and not data["conflicts"]


def test_instance_name_cannot_supply_action_or_template_identity(api_client):
    client, _, replies = api_client
    replies[("10", "11")] = (200, {"account": "10", "ad_account_id": "11", "synced_at": STAMP,
        "stale": False, "attached_rules": [{"id": "801", "name": TEMPLATE["name"], "summary": "1 condition"}]})
    data = client.get(ROOT + "/cabinet?ad_account_id=11").json()
    assert data["identity_status"] == "confirmed" and data["attached_instances"][0]["id"] == "801"
    assert data["effective_rules"][0]["action"] is None and data["effective_rules"][0]["template_id"] is None


def test_conflict_uses_local_managed_campaign_and_policy_mode(api_client):
    client, _, _ = api_client
    db.set_setting("fb_autopilot", "1")
    autopilot.manage("303", "10", "11", keitaro_campaign_id=2, user_id=BUYER["id"])
    rule_presets.record_context({"id": 2, "group_id": 4})
    result = client.get(ROOT + "/cabinet?ad_account_id=11").json()
    assert [row["action_family"] for row in result["conflicts"]] == ["status"]
    assert result["conflicts"][0]["instance_id"] == "801"
    preset = rule_presets.create(BUYER["id"], "Local stop policy")
    vid = preset["versions"][0]["id"]
    db.exe("UPDATE fb_campaigns SET rule_version_id=?, rule_mode='observe' WHERE campaign_id='303'", (vid,))
    data = client.get(ROOT + "/cabinet?ad_account_id=11").json()
    assert not data["conflicts"]
    assert data["local_preset"]["assignments"][0]["local_preset_version"] == vid
    assert data["local_preset"]["mappings"] == []


def test_budget_conflict_compares_authorized_copy_budget_not_thresholds(api_client):
    client, _, replies = api_client
    db.set_setting("fb_autopilot", "1")
    autopilot.manage("303", "10", "11", keitaro_campaign_id=2, user_id=BUYER["id"])
    rule_presets.record_context({"id": 2, "group_id": 4})
    db.exe("INSERT INTO fb_ads(ad_id, campaign_id, currency) VALUES ('700', '303', 'USD')")
    replies[("10", "11")] = (200, {"account": "10", "ad_account_id": "11", "synced_at": STAMP,
        "stale": False, "attached_rules": [{"id": "801", "name": "Budget", "summary": "CHANGE_BUDGET_DAY"}]})
    assert not client.get(ROOT + "/cabinet?ad_account_id=11").json()["conflicts"]
    limits = {**rule_presets.DEFAULT_LIMITS, "allow_copy": True, "max_copy_budget": 10,
              "max_copies_per_run": 1, "max_copies_24h": 1, "max_active_adsets": 10, "max_total_budget": 100}
    rule_presets.update_limits(OWNER["id"], BUYER["id"], limits)
    config_data = rule_presets.default_config()
    config_data["scaling"]["enabled"] = True
    config_data["rule_modes"]["copy"] = "auto"
    preset = rule_presets.create(BUYER["id"], "Copy budget", config_data)
    db.exe("UPDATE fb_campaigns SET rule_version_id=? WHERE campaign_id='303'", (preset["versions"][0]["id"],))
    assert [row["action_family"] for row in client.get(ROOT + "/cabinet?ad_account_id=11").json()["conflicts"]] == ["budget"]


def test_preview_works_with_global_writes_off_and_never_calls_a_mutation(api_client):
    client, calls, _ = api_client
    db.set_setting("write_enabled", "0")
    cabinets.claim(BUYER["id"], "10", "12")
    response = client.post(ROOT + "/preview", json=attach(ad_accounts=["11", "12"]))
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ok"] is True and data["read_only"] is True and data["write_disabled_reason"]
    assert data["target_cabinets"] == [{"account": "10", "ad_account_id": aid} for aid in ("11", "12")]
    assert data["effective_actions"][0]["action"] == "PAUSE"
    assert "do not expose" not in response.text and "write_enabled" not in response.text
    non_reads = [(m, p, body) for m, p, _, body in calls if m != "GET"]
    assert non_reads == [("POST", "/autorules/preview", {**attach(ad_accounts=["11", "12"]), "dry_run": True})]


def test_preview_discloses_bridge_fence_and_does_not_claim_plan(api_client):
    client, _, replies = api_client
    replies["preview"] = (200, {"ok": False, "fence_warnings": ["fenced profile"]})
    data = client.post(ROOT + "/preview", json=attach()).json()
    assert data["ok"] is False and data["read_only"] is True and data["warnings"]
    assert not data["effective_actions"]


@pytest.mark.parametrize("action", ["create", "edit"])
def test_editor_preview_is_profile_scoped_and_uses_normalized_bridge_action(api_client, action):
    client, calls, _ = api_client
    body = {"action": action, "account": "20", "fields": {"name": "New name", "no_conditions": True}}
    if action == "edit":
        body["template_id"] = "101"
    assert client.post(ROOT + "/preview", json=body).status_code == 403
    assert calls == []
    data = client.post(ROOT + "/preview", json={**body, "account": "10"}).json()
    assert data["ok"] is True and data["target_cabinets"] == []
    assert data["effective_actions"][0]["action"] == "PAUSE"
    assert data["effective_actions"][0]["details"]["no_conditions"] is True


def test_detach_preview_confirms_instance_ids_but_never_sends_the_form(api_client):
    client, calls, _ = api_client
    request = {"action": "detach", "account": "10", "ad_account_id": "11", "rule_ids": ["801"]}
    data = client.post(ROOT + "/preview", json=request).json()
    assert data["ok"] is True and data["effective_actions"][0]["instance_id"] == "801"
    assert [(method, path) for method, path, _, _ in calls if method != "GET"] == [("POST", "/autorules/preview")]


def test_preview_fails_closed_if_bridge_returns_other_cabinet(api_client):
    client, _, replies = api_client
    replies["preview"] = (200, {"ok": True, "fence_warnings": [], "preview": {"action": "attach",
        "targets": [{"account": "20", "ad_account_ids": ["22"]}], "templates": [TEMPLATE]}})
    data = client.post(ROOT + "/preview", json=attach()).json()
    assert data["ok"] is False and data["target_cabinets"] == [{"account": "10", "ad_account_id": "11"}]
    assert data["effective_actions"] == [] and data["warnings"]


def test_sqlite_cache_survives_reopen_and_mapping_needs_explicit_tuple(api_client):
    from app import autorule_api

    client, calls, _ = api_client
    assert client.get(ROOT + "/overview").json()["ok"] is True
    first = client.get(ROOT + "/template/101").json()
    assert first["mappings"] == [] and first["timezone"] is None
    preset = rule_presets.create(BUYER["id"], "Local stop policy")
    vid = preset["versions"][0]["id"]
    autorule_api.ensure_autorule_cache_tables()
    db.exe("INSERT INTO fb_autorule_mappings VALUES (?,?,?,?,?,?,?)", (BUYER["id"], "10", "11", vid, "101", "801", STAMP))
    db.exe("INSERT INTO fb_autorule_mappings VALUES (?,?,?,?,?,?,?)", (BUYER2["id"], "10", "11", vid, "101", "802", STAMP))
    count = len(calls)
    db.reset()
    assert client.get(ROOT + "/overview").json()["groups"] == [{"id": "8", "name": "Stop"}]
    detail = client.get(ROOT + "/template/101").json()
    assert detail["template"] == first["template"] and detail["synced_at"] == STAMP
    assert [row["instance_id"] for row in detail["mappings"]] == ["801"]
    cab = client.get(ROOT + "/cabinet?ad_account_id=11").json()
    assert cab["attached_instances"][0]["id"] == "801"
    assert cab["local_preset"]["mappings"] == detail["mappings"]
    assert len(calls) == count
    client.get(ROOT + "/overview?refresh=true")
    assert all(call[2].get("refresh") == "true" for call in calls[count:])

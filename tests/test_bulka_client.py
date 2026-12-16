import asyncio
import json
from datetime import date

import httpx
import pytest

from app import bulka, config, writes


API_KEY = "local-fixture-key"


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.setattr(config.settings, "bulka_api_key", API_KEY, raising=False)
    monkeypatch.setattr(config.settings, "bulka_base_url", "https://bulka.example.test/api", raising=False)
    monkeypatch.setattr(writes, "allowed", lambda: True)
    calls = []

    def install(handler):
        def guarded(request):
            calls.append(request)
            assert request.url.scheme == "https"
            assert request.url.host == "bulka.example.test"
            assert request.headers["X-API-Key"] == API_KEY
            assert API_KEY not in str(request.url)
            return handler(request)

        monkeypatch.setattr(bulka, "transport", httpx.MockTransport(guarded))
        return calls

    return install


def test_catalogs_use_separate_response_shapes_and_drop_private_fields(upstream):
    fixtures = {
        "get-accounts": {"0": {"id": "con_one", "name": "Тест", "full_name": "", "status": "1",
                                "account_id": "900", "group_id": None, "group_name": "", "token": "private"}},
        "get-adaccounts": {"data": [{"id": "act_901", "account_id": "901", "name": "Кабинет",
                                     "currency": "USD", "account_status": 1,
                                     "funding_source_details": {"display_string": "private"}}]},
        "get-presets": {"items": [{"id": "preset_one", "name": "Акция", "version": 2,
                                   "runtime_overrides": {"private": True}}]},
    }

    def handler(request):
        endpoint = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={**fixtures[endpoint], "requestsLeft": 29})

    calls = upstream(handler)
    profiles = asyncio.run(bulka.accounts())
    cabinets = asyncio.run(bulka.ad_accounts("con_one"))
    presets = asyncio.run(bulka.presets())
    assert profiles[0]["account_id"] == "900" and profiles[0]["id"] == "con_one"
    assert cabinets[0]["id"] == "act_901" and cabinets[0]["account_id"] == "901"
    assert presets[0]["version"] == 2
    assert "private" not in repr((profiles, cabinets, presets))
    assert "runtime_overrides" not in presets[0]
    assert dict(calls[1].url.params) == {"account": "con_one"}


def test_launch_forwards_only_typed_runtime_and_keeps_cabinet_binding(upstream):
    runtime = {"destination_url": "https://qa.example/offer?campaign={{campaign.id}}", "page_id": "987654",
               "media_ids": ["img_qa", "media-two"], "pixel_id": "876543"}
    def handle(request):
        body = json.loads(request.content)
        assert body["runtime_overrides"] == {**runtime, "connection_id": "con_one",
                                              "account_ids": ["act_90100"], "status": "PAUSED"}
        return httpx.Response(200, json={"success": True, "status": "planned", "valid": True, "would_execute": False,
                                        "delivery_status": "PAUSED", "total": 1, "plan_id": "plan_q", "request_hash": "1"*64})
    calls = upstream(handle)
    result = asyncio.run(bulka.prepare_launch("con_one", ["90100"], "preset_one", runtime_overrides=runtime))
    assert result["status"] == "planned" and len(calls) == 1


def test_app_preset_accepts_only_the_existing_app_parameters(upstream):
    runtime = {"application_id": "567891", "object_store_url":"https://apps.example/store?id=123",
               "media_ids":["img_qa"], "page_id":"123456"}
    def handle(request):
        body = json.loads(request.content)
        assert body["runtime_overrides"] == {**runtime, "connection_id":"con_one",
                                              "account_ids":["act_90100"], "status":"PAUSED"}
        return httpx.Response(200, json={"success": True, "status": "planned", "valid": True, "would_execute": False,
                                        "delivery_status": "PAUSED", "total": 1, "plan_id": "plan_q", "request_hash": "1"*64})
    upstream(handle)
    assert asyncio.run(bulka.prepare_launch("con_one",["90100"],"preset_app", runtime_overrides=runtime))["valid"]


def test_write_switch_is_checked_after_the_concurrent_request_limit(upstream, monkeypatch):
    calls = upstream(lambda request: pytest.fail("read-only switch was ignored while waiting"))
    allowed = True
    class WaitingSlot:
        async def __aenter__(self):
            nonlocal allowed
            allowed = False
        async def __aexit__(self, *_):
            pass
    monkeypatch.setattr(bulka, "_slots", WaitingSlot())
    monkeypatch.setattr(writes, "allowed", lambda: allowed)
    with pytest.raises(bulka.BulkaError):
        asyncio.run(bulka.submit_launch("plan_q", "1"*64))
    assert not calls


@pytest.mark.parametrize("runtime", [
    {"connection_id": "con_other"}, {"account_ids": ["act_99999"]}, {"status": "ACTIVE"}, {"targets": []},
    {"destination_url": "http://qa.example/offer"}, {"destination_url": "https://user:fixture-private@qa.example/"},
    {"destination_url": "https://127.0.0.1/offer"}, {"destination_url": "https://inside.local/offer"},
    {"destination_url": "https://qa.example:444/offer"}, {"destination_url": "https://qa.example/#fragment"},
    {"page_id": "Page 12345"}, {"pixel_id": "45"}, {"application_id": "app-name"},
    {"object_store_url": "https://user:fixture-private@store.example/app"},
    {"media_ids": ["img_qa"]*2}, {"media_ids": [str(i) for i in range(51)]}, {"media_ids": ["../media"]},
])
def test_invalid_runtime_is_rejected_locally_without_echo(upstream, runtime):
    calls = upstream(lambda request: pytest.fail("invalid runtime reached Bulka"))
    with pytest.raises(bulka.BulkaError) as error:
        asyncio.run(bulka.prepare_launch("con_one", ["90100"], "preset_one", runtime_overrides=runtime))
    assert error.value.status_code == 422 and not calls and "fixture-private" not in str(error.value)


def test_required_runtime_errors_have_only_known_field_names(upstream):
    issues = [{"field":"runtime.destination_url","code":"required","message":API_KEY},
              {"field":"runtime.media_ids","code":"required"}, {"field":"runtime.page_id","code":"required"},
              {"field":"runtime.page_id","code":"required"}, {"field":"runtime.pixel_id","code":"inactive_runtime_field"},
              {"field":"runtime.password","code":"required"}, {"field":"fixture-private","code":"required"}, "bad"]
    upstream(lambda request:httpx.Response(200,json={"success":False,"valid":False,"field_errors":issues,"message":API_KEY}))
    with pytest.raises(bulka.BulkaError) as error:
        asyncio.run(bulka.prepare_launch("con_one", ["90100"], "preset_one"))
    assert set(error.value.missing_fields) == {"destination_url","media_ids","page_id"} and error.value.status_code == 422
    assert API_KEY not in str(error.value) and "fixture-private" not in str(error.value)


def test_empty_profile_list_is_distinct_from_unexpected_payload(upstream):
    upstream(lambda _request: httpx.Response(200, json={"requestsLeft": 0}))
    assert asyncio.run(bulka.accounts()) == []
    for data in ({"data": []}, {"0": {}}, {"warning": "unexpected"}):
        upstream(lambda _request: httpx.Response(200, json=data))
        with pytest.raises(bulka.BulkaError):
            asyncio.run(bulka.accounts())


def test_daily_ad_statistics_preserve_hierarchy_dates_and_missing_fields(upstream):
    day = "2026-12-01"
    insight = {"date_start": day, "date_stop": day, "spend": "10.20", "clicks": "3", "impressions": "30",
               "actions": [{"action_type": "link_click", "value": "2", "internal": "private"}]}
    ad = {"id": "902", "name": "Объявление", "campaign": {"id": "903", "name": "Кампания"},
          "adset": {"id": "904"}, "insights": {"data": [insight]}, "private": "private"}
    cabinet = {"id": "act_901", "account_id": "901", "currency": "EUR", "ads": {"data": [ad]}}
    calls = upstream(lambda _request: httpx.Response(200, json={"data": [cabinet], "requestsLeft": 8}))
    result = asyncio.run(bulka.statistics("con_one", date(2026, 12, 1), date(2026, 12, 2)))
    assert dict(calls[0].url.params) == {"account": "con_one", "mode": "ads", "status": "all", "byDay": "1",
                                         "dates": "2026-12-01 - 2026-12-02"}
    returned = result["data"][0]["ads"]["data"][0]
    assert result["requestsLeft"] == 8
    assert returned["campaign"] == {"id": "903", "name": "Кампания"}
    assert "status" not in returned and "creative" not in returned
    assert returned["insights"]["data"][0]["spend"] == "10.20"
    assert "private" not in repr(result)
    insight["date_stop"] = "2026-12-02"
    with pytest.raises(bulka.BulkaError):
        asyncio.run(bulka.statistics("con_one", day, "2026-12-02"))


def test_quota_and_auth_errors_do_not_echo_request_or_provider_text(upstream):
    calls = upstream(lambda _request: httpx.Response(429, headers={"Retry-After": "12"},
                                                     json={"success": False, "message": API_KEY, "requestsLeft": 0}))
    with pytest.raises(bulka.BulkaError) as rejected:
        asyncio.run(bulka.accounts())
    assert rejected.value.status_code == 429 and rejected.value.requests_left == 0
    assert rejected.value.retry_after == 12 and len(calls) == 1
    assert API_KEY not in str(rejected.value)
    upstream(lambda _request: httpx.Response(401, text=API_KEY))
    with pytest.raises(bulka.BulkaError) as unauthorized:
        asyncio.run(bulka.accounts())
    assert unauthorized.value.status_code == 401 and API_KEY not in str(unauthorized.value)


def test_redirect_does_not_forward_credentials(upstream):
    calls = upstream(lambda _request: httpx.Response(307, headers={"Location": "https://elsewhere.invalid/api"}))
    with pytest.raises(bulka.BulkaError):
        asyncio.run(bulka.accounts())
    assert len(calls) == 1


def test_prepare_submit_and_poll_bind_plan_and_job(upstream):
    plan = {"success": True, "status": "planned", "valid": True, "would_execute": False, "delivery_status": "PAUSED",
            "plan_id": "plan_a", "request_hash": "a" * 64, "total": 2, "private": "omitted"}
    receipt = {"plan_id": "plan_a", "job_id": "job_a", "success": False, "type": "launch", "status": "queued",
               "unknown_outcome": False, "delivery_status": "PAUSED", "created_objects": [], "results": []}

    def handler(request):
        if request.method == "GET":
            assert dict(request.url.params) == {"job_id": "job_a"}
            return httpx.Response(200, json={**receipt, "requestsLeft": 8})
        data = json.loads(request.content)
        assert data["confirm"] == 1
        if "preset_id" in data:
            assert data["runtime_overrides"] == {"connection_id": "con_one", "account_ids": ["act_90100", "act_90200"],
                                                 "status": "PAUSED"}
            assert data["preset_id"] == "preset_one" and data["expected_template_version"] == 4
            return httpx.Response(200, json=plan)
        assert data == {"plan_id": "plan_a", "expected_request_hash": "a" * 64, "confirm": 1}
        return httpx.Response(200, json=receipt)

    calls = upstream(handler)
    prepared = asyncio.run(bulka.prepare_launch("con_one", ["90100", "act_90200"], "preset_one", expected_template_version=4))
    assert prepared["delivery_status"] == "PAUSED" and "private" not in prepared
    submitted = asyncio.run(bulka.submit_launch(prepared["plan_id"], prepared["request_hash"]))
    assert submitted["job_id"] == "job_a" and submitted["success"] is False
    assert asyncio.run(bulka.get_launch(job_id="job_a", plan_id="plan_a"))["status"] == "queued"
    assert [r.method for r in calls] == ["POST", "POST", "GET"]


@pytest.mark.parametrize("kind", ["timeout", "bad-json", "gateway", "empty-success"])
def test_ambiguous_write_is_never_replayed(upstream, kind):
    def handler(request):
        if kind == "timeout":
            raise httpx.ReadTimeout(API_KEY, request=request)
        if kind == "bad-json":
            return httpx.Response(200, text=API_KEY)
        if kind == "gateway":
            return httpx.Response(502, json={"message": API_KEY})
        return httpx.Response(200, json={"requestsLeft": 8})

    calls = upstream(handler)
    with pytest.raises(bulka.BulkaUnknownOutcome) as ambiguous:
        asyncio.run(bulka.set_status("con_one", "901", "stop"))
    assert API_KEY not in str(ambiguous.value) and len(calls) == 1
    assert json.loads(calls[0].content) == {"account": "con_one", "id": "901", "action": "stop", "confirm": 1}


def test_false_status_is_rejected_and_confirmed_receipt_is_retained(upstream):
    upstream(lambda _request: httpx.Response(200, json={"success": False, "message": API_KEY}))
    with pytest.raises(bulka.BulkaError) as caught:
        asyncio.run(bulka.set_status("con_one", "901", "start"))
    assert type(caught.value) is bulka.BulkaError and API_KEY not in str(caught.value)
    assert caught.value.status_code == 502
    upstream(lambda _request: httpx.Response(200, json={"success": True, "requestsLeft": 4, "token": API_KEY}))
    with pytest.raises(bulka.BulkaUnknownOutcome):
        asyncio.run(bulka.set_status("con_one", "901", "stop"))
    verified = {"success": True, "unknown_outcome": False, "readback_status": "verified", "job_id": "job_test",
                "readback": {"id": "901", "connection_id": "con_one", "account_id": "act_777",
                             "level": "ads", "status": "PAUSED", "effective_status": "CAMPAIGN_PAUSED"},
                "requestsLeft": 4, "token": API_KEY}
    upstream(lambda _request: httpx.Response(200, json=verified))
    assert asyncio.run(bulka.set_status("con_one", "901", "stop", level="ad", ad_account="777")) == {
        "success": True, "requestsLeft": 4, "job_id": "job_test",
        "configured_status": "PAUSED", "effective_status": "CAMPAIGN_PAUSED"}
    for level, cabinet in (("campaign", "777"), ("ad", "778")):
        with pytest.raises(bulka.BulkaUnknownOutcome):
            asyncio.run(bulka.set_status("con_one", "901", "stop", level=level, ad_account=cabinet))


def test_mismatched_receipt_is_not_attributed_to_this_launch(upstream):
    other = {"job_id": "job_other", "plan_id": "plan_b", "type": "launch", "status": "completed",
             "success": True, "delivery_status": "PAUSED", "unknown_outcome": False, "created_objects": [], "results": []}
    upstream(lambda _request: httpx.Response(200, json=other))
    with pytest.raises(bulka.BulkaUnknownOutcome):
        asyncio.run(bulka.submit_launch("plan_a", "a" * 64))
    upstream(lambda _request: httpx.Response(200, json=other))
    with pytest.raises(bulka.BulkaError):
        asyncio.run(bulka.get_launch(job_id="job_a"))
    upstream(lambda _request: httpx.Response(200, json={"status": "planned", "plan_id": "plan_a", "request_hash": "a" * 64,
                                                        "delivery_status": "PAUSED", "valid": True, "job_id": None}))
    assert asyncio.run(bulka.get_launch(plan_id="plan_a")) is None


def test_plan_only_lookup_checks_scoped_job_by_stored_id(upstream):
    summary = {"status": "submitted", "plan_id": "plan_a", "delivery_status": "PAUSED", "job_id": "job_a",
               "request_hash": "b" * 64, "job": {"job_id": "job_a", "status": "queued", "plan_id": "plan_a"}}
    receipt = {"status": "failed", "type": "launch", "delivery_status": "PAUSED", "job_id": "job_a", "plan_id": "plan_a",
               "created_objects": [], "results": [], "unknown_outcome": True, "success": False}

    def handler(request):
        return httpx.Response(200, json=summary if "plan_id" in request.url.params else receipt)

    calls = upstream(handler)
    found = asyncio.run(bulka.get_launch(plan_id="plan_a"))
    assert found["unknown_outcome"] is True and found["status"] == "failed"
    assert [dict(request.url.params) for request in calls] == [{"plan_id": "plan_a"}, {"job_id": "job_a"}]
    summary["job"]["job_id"] = "someone_else"
    with pytest.raises(bulka.BulkaError):
        asyncio.run(bulka.get_launch(plan_id="plan_a"))


def test_budget_and_duplicate_bind_object_and_return_verified_result(upstream):
    def handler(request):
        data = json.loads(request.content)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        assert data["account"] == "con_one" and data["ad_account"] == "act_90000" and data["id"] == "12345"
        assert data["confirm"] == 1 and data["level"] == "adset"
        if endpoint == "set-budget":
            assert data["budget"] == "25.20" and data["expected_budget_field"] == "daily_budget"
            row = {"object_id": "12345", "action": "budget", "budget_field": "daily_budget", "budget": "25.20"}
        else:
            assert data["copies"] == 1 and data["name"] == "Копия" and data["target_campaign_id"] == "23456"
            row = {"object_id": "12345", "action": "duplicate", "created_object_id": "34567", "copy_index": 0}
        return httpx.Response(200, json={"job_id": "job_a", "type": "actions", "status": "completed", "success": True,
                                         "unknown_outcome": False, "results": [{**row, "readback_status": "verified"}]})

    calls = upstream(handler)
    changed = asyncio.run(bulka.set_budget("con_one", "12345", "25.20", level="adset", ad_account="90000",
                                          expected_budget_field="daily_budget"))
    assert changed["results"][0]["budget"] == "25.20"
    copied = asyncio.run(bulka.duplicate("con_one", "12345", level="adset", ad_account="90000", name="Копия",
                                        target_campaign_id="23456"))
    assert copied["results"][0]["created_object_id"] == "34567" and len(calls) == 2


def test_action_result_for_another_object_requires_reconciliation(upstream):
    upstream(lambda _request: httpx.Response(200, json={"job_id": "job_a", "type": "actions", "status": "completed",
        "success": True, "results": [{"object_id": "55555", "action": "budget", "readback_status": "verified"}]}))
    with pytest.raises(bulka.BulkaUnknownOutcome):
        asyncio.run(bulka.set_budget("con_one", "12345", "10", level="adset"))


def test_read_only_and_invalid_inputs_send_no_writes(upstream, monkeypatch):
    calls = upstream(lambda _request: pytest.fail("Запрос не должен попасть в транспорт"))
    monkeypatch.setattr(writes, "allowed", lambda: False)
    with pytest.raises(bulka.BulkaError) as disabled:
        asyncio.run(bulka.submit_launch("plan_a", "a" * 64))
    assert str(disabled.value) == writes.MESSAGE
    monkeypatch.setattr(writes, "allowed", lambda: True)
    for coro in (bulka.set_status("c", "901", "pause_sync"),
                 bulka.prepare_launch("c", ["90100", "act_90100"], "p"),
                 bulka.get_launch(), bulka.statistics("c", "2026-12-02", "2026-12-01"),
                 bulka.set_budget("c", "901", "-1", level="adset"), bulka.duplicate("c", "901", level="campaign", copies=21)):
        with pytest.raises(bulka.BulkaError):
            asyncio.run(coro)
    monkeypatch.setattr(config.settings, "bulka_api_key", "")
    with pytest.raises(bulka.BulkaError):
        asyncio.run(bulka.accounts())
    assert not calls

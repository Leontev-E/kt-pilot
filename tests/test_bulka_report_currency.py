import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import access, config, db, fbtool, keitaro, providers, semantics
from tests.conftest import OWNER


PROFILE, CABINET = "con_currency_test", "123456"


@pytest.fixture
def reports(env, monkeypatch):
    from app.main import app

    monkeypatch.setattr(providers, "bulka_enabled", lambda: True)
    monkeypatch.setattr(config.settings, "keitaro_report_currency", "USD", raising=False)
    revenue = {}

    def tracker(request):
        assert request.method == "POST" and request.url.path == "/admin_api/v1/report/build"
        dimensions = json.loads(request.content)["dimensions"]
        rows = [{"sub_id_6": ad, "campaign_group_id": 1, "clicks": 10, "conversions": 2, "sales": 1,
                 "sale_revenue": amount} for ad, amount in revenue.items()]
        assert dimensions in (["sub_id_6", "campaign_group_id"], ["sub_id_6"])
        return httpx.Response(200, json={"rows": rows, "total": len(rows), "meta": {}})

    monkeypatch.setattr(keitaro, "transport", httpx.MockTransport(tracker))
    today = semantics.today()

    def observe(ad_id, currency, spend, *, group="campaign", days_ago=0, source="bulka"):
        day = str(today - timedelta(days=days_ago))
        meta = {"ad_id": ad_id, "ad_account_id": CABINET, "campaign_id": group, "campaign_name": group,
                "currency": currency, "name": ad_id, "adset_id": "1"}
        metrics = {"day": day, "spend": spend, "impressions": 100, "clicks": 10, "link_clicks": 5, "leads_fb": 1}
        if source == "bulka":
            db.exe("INSERT INTO fb_bulka_metrics(profile,ad_id,day,cabinet,ad,metrics,updated_at) VALUES (?,?,?,?,?,?,?)",
                   (PROFILE, ad_id, day, CABINET, db.jdump(meta), db.jdump(metrics), db.now()))
        else:
            db.exe("""INSERT INTO fb_ads(ad_id,account_id,ad_account_id,name,campaign_id,campaign_name,currency)
                      VALUES (?,?,?,?,?,?,?) ON CONFLICT(ad_id) DO UPDATE SET currency=excluded.currency""",
                   (ad_id, "10", CABINET, ad_id, group, group, currency))
            db.exe("""INSERT INTO fb_stats(ad_id,day,spend,impressions,clicks,link_clicks,leads_fb,currency,updated_at)
                      VALUES (?,?,?,?,?,?,?,?,?)""", (ad_id, day, spend, 100, 10, 5, 1, currency, db.now()))
        revenue[ad_id] = 100

    with TestClient(app) as client:
        def read(source="bulka"):
            path = "/api/fb/bulka/report" if source == "bulka" else "/api/fb/report"
            params = {"period": "7d", "level": "campaign"}
            if source == "bulka":
                params["account"] = PROFILE
            response = client.get(path, params=params,
                                  headers={"X-Init-Data": access.sign_init_data(OWNER, config.settings.bot_token)})
            assert response.status_code == 200, response.text
            return response.json()
        yield observe, read


@pytest.mark.parametrize("source", ["bulka", "fbtool"])
def test_spend_and_tracker_revenue_need_the_same_currency(reports, source):
    observe, read = reports
    observe("111", "EUR", 50, source=source)
    report = read(source)
    row, = report["rows"]
    assert row["profit"] is None and row["roi"] is None
    assert (row["spend"], row["currency"], row["sale_revenue"], row["revenue_currency"]) == (50, "EUR", 100, "USD")
    assert "EUR" in row["currency_note"] and "USD" in row["currency_note"]
    assert (row["cpa"], row["cps"], row["cpc"], row["cpm"], row["ctr"]) == (25, 50, 10, 500, 5)
    assert report["total_spend"] == 50 and report["spend_by_currency"] == {"EUR": 50}


@pytest.mark.parametrize("source", ["bulka", "fbtool"])
def test_confirmed_common_currency_preserves_profit_and_roi(reports, source):
    observe, read = reports
    observe("111", "USD", 50, source=source)
    report = read(source)
    row, = report["rows"]
    assert (row["profit"], row["roi"], row["cpa"], row["cps"], row["cr"]) == (50, 100, 25, 50, 20)
    assert not row["currency_note"] and report["total_spend"] == 50


@pytest.mark.parametrize("code", ["", "UNKNOWN", "XXX"])
def test_missing_tracker_unit_never_assumes_usd(reports, monkeypatch, code):
    observe, read = reports
    monkeypatch.setattr(config.settings, "keitaro_report_currency", code)
    observe("111", "USD", 50)
    row, = read()["rows"]
    assert row["revenue_currency"] is None and row["profit"] is None and row["roi"] is None
    assert row["sale_revenue"] == 100 and row["cpc"] == 10 and "Keitaro" in row["currency_note"]


@pytest.mark.parametrize("source", ["bulka", "fbtool"])
def test_two_currency_days_of_one_ad_keep_units_and_count_revenue_once(reports, source):
    observe, read = reports
    observe("111", "USD", 50, source=source, days_ago=1)
    observe("111", "EUR", 20, source=source)
    report = read(source)
    row, = report["rows"]
    assert row["spend"] is None and row["currency"] is None and row["sale_revenue"] == 100
    assert row["profit"] is None and row["roi"] is None and row["cpc"] is None and row["cpa"] is None
    assert row["spend_by_currency"] == {"EUR": 20, "USD": 50} and row["impressions"] == 200 and row["ctr"] == 5
    assert report["total_spend"] is None and report["currencies"] == ["EUR", "USD"]
    assert report["spend_by_currency"] == row["spend_by_currency"]


def test_mixed_report_total_does_not_invalidate_comparable_rows(reports):
    observe, read = reports
    observe("111", "USD", 40, group="one")
    observe("222", "EUR", 20, group="two")
    data = read()
    by_id = {r["id"]: r for r in data["rows"]}
    assert by_id["one"]["profit"] == 60 and by_id["one"]["roi"] == 150
    assert by_id["two"]["profit"] is None and by_id["two"]["roi"] is None
    assert data["total_spend"] is None and data["spend_by_currency"] == {"USD": 40, "EUR": 20}
    assert data["currency_note"]


def test_unknown_daily_spend_unit_keeps_other_currency_subtotal(reports):
    observe, read = reports
    observe("111", None, 50, source="fbtool", days_ago=1)
    observe("111", "USD", 15, source="fbtool")
    data = read("fbtool")
    row, = data["rows"]
    assert row["spend"] is None and row["profit"] is None and row["roi"] is None and row["currency_note"]
    assert row["spend_by_currency"] == {"USD": 15} and data["total_spend"] is None


def test_import_does_not_label_missing_fbtool_currency_as_usd(env):
    day = str(semantics.today())
    stats = {"data": [{"account_id": CABINET, "ads": {"data": [{"id": "111",
              "insights": {"data": [{"date_start": day, "spend": "50"}]}}]}}]}
    fbtool._store_stats("10", stats)
    assert not db.one("SELECT currency FROM fb_stats WHERE ad_id='111'")["currency"]

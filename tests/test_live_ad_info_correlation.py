"""Correlate cached FBTool rows using the verified canonical ad-info response."""
import asyncio

import httpx
import pytest

from app import autopilot, bridge, config, db, launches


ACCOUNT = "19046776"
AD_ACCOUNT = "1453011756649103"
MARKER = "292a4afc7d8f"
SPEC = {"url_tags": f"ktl={MARKER}"}
REAL_AD_INFO = {
    "name": "New image creative",
    "url_tags": f"ad={{{{ad.id}}}}&pxl=1&ktl={MARKER}",
    "link": f"https://tracker.example.test/BjKLdjHm?ktl={MARKER}",
    "message": "Image creative text",
}


def row(ad_id="120254926293700066", campaign="ours", **extra):
    return {"id": ad_id, "ad_account_id": AD_ACCOUNT, "campaign_id": campaign,
            "creative_link_url": None, **extra}


def configure(monkeypatch, rows, info):
    calls = []

    async def stats(account):
        assert account == ACCOUNT
        return {"rows": rows}

    async def ad_info(account, ad_id):
        calls.append((account, ad_id))
        result = info[ad_id] if isinstance(info, dict) and ad_id in info else info
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(bridge, "stats", stats)
    monkeypatch.setattr(bridge, "ad_info", ad_info, raising=False)
    return calls


def correlate(live=None, before=None):
    return asyncio.run(launches.correlated_campaigns(
        ACCOUNT, AD_ACCOUNT, SPEC, before or set(), live or {"ours": {"status": "ACTIVE"}}))


def test_actual_ad_info_response_correlates_when_cached_link_is_null(env, monkeypatch):
    calls = configure(monkeypatch, [row()], REAL_AD_INFO)
    ids, _ = correlate()
    assert ids == ["ours"]
    assert calls == [(ACCOUNT, "120254926293700066")]


def test_mismatched_cached_marker_is_refreshed_from_canonical_ad_info(env, monkeypatch):
    calls = configure(monkeypatch, [row(url_tags="ktl=999999999999")], REAL_AD_INFO)
    assert correlate()[0] == ["ours"]
    assert len(calls) == 1


@pytest.mark.parametrize("info", [
    {"name": "Manual", "url_tags": "ad=manual", "link": "https://tracker.test/manual"},
    {"url_tags": "ktl=999999999999", "link": "https://tracker.test/manual?ktl=999999999999"},
    {"url_tags": f"ktl={MARKER}", "link": "https://tracker.test/manual?ktl=999999999999"},
    bridge.BridgeError("ad-info temporarily unavailable"),
])
def test_manual_or_unavailable_canonical_ad_stays_unmanaged(env, monkeypatch, info):
    calls = configure(monkeypatch, [row()], info)
    ids, note = correlate()
    assert ids == [] and note
    assert len(calls) == 1


def test_candidate_scope_is_checked_before_canonical_reads_or_ambiguity(env, monkeypatch):
    autopilot.manage("known", ACCOUNT, AD_ACCOUNT, "Already known", 125, managed=False)
    rows = [row(creative_link_url=REAL_AD_INFO["link"]),
            row("foreign", "foreign", ad_account_id="999"),
            row("before", "before"), row("known", "known"),
            row("missing", "missing"), row("deleted", "deleted"), row("archived", "archived")]
    # Even exact cached tokens on excluded campaigns must not produce ambiguity.
    rows = [{**r, "url_tags": f"ktl={MARKER}"} for r in rows]
    calls = configure(monkeypatch, rows, REAL_AD_INFO)
    live = {cid: {"status": status} for cid, status in [
        ("ours", "ACTIVE"), ("foreign", "ACTIVE"), ("before", "ACTIVE"), ("known", "ACTIVE"),
        ("deleted", "DELETED"), ("archived", "ARCHIVED")]}
    assert correlate(live, {"before"})[0] == ["ours"]
    assert calls == []


def test_distinct_canonical_matching_campaigns_are_ambiguous(env, monkeypatch):
    calls = configure(monkeypatch, [row("a1"), row("a2", "other")], REAL_AD_INFO)
    ids, note = correlate({"ours": {"status": "ACTIVE"}, "other": {"status": "ACTIVE"}})
    assert ids == [] and note
    assert len(calls) == 2


@pytest.mark.parametrize("info, expected", [(REAL_AD_INFO, ["ours"]),
                                         (bridge.BridgeError("not ready"), [])])
def test_duplicate_ad_rows_share_one_canonical_read_per_call(env, monkeypatch, info, expected):
    calls = configure(monkeypatch, [row(), row()], info)
    assert correlate()[0] == expected
    assert len(calls) == 1


def test_missing_ad_id_does_not_adopt_unmarked_campaign(env, monkeypatch):
    calls = configure(monkeypatch, [row(ad_id=None)], REAL_AD_INFO)
    assert correlate()[0] == []
    assert calls == []


def test_bridge_ad_info_is_a_read_with_account_and_unprefixed_ad_id(env, monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={k: REAL_AD_INFO[k] for k in ("name", "url_tags", "link")})

    monkeypatch.setattr(config.settings, "bridge_url", "https://bridge.test")
    monkeypatch.setattr(config.settings, "bridge_secret", "test-only")
    monkeypatch.setattr(bridge, "transport", httpx.MockTransport(handler))
    db.set_setting("write_enabled", "0")

    async def read():
        await bridge.reset_client()
        try:
            return await bridge.ad_info(ACCOUNT, "120254926293700066")
        finally:
            await bridge.reset_client()

    result = asyncio.run(read())
    assert result["url_tags"] == REAL_AD_INFO["url_tags"]
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/ad-info/120254926293700066"
    assert dict(requests[0].url.params) == {"account": ACCOUNT}

import asyncio
from urllib.parse import parse_qs, urlsplit

from app import bridge, launches


def test_launch_token_is_in_tags_and_keeps_the_creative_link_unchanged():
    spec = {"link": "https://tracker.test/alias?source=FB#offer", "url_tags": "ad={{ad.id}}&pxl=123"}
    marked = launches.correlated_spec(spec)
    marker = launches.launch_marker(marked)
    assert "ktl" not in parse_qs(urlsplit(marked["link"]).query)
    assert parse_qs(marked["url_tags"])["ktl"] == [marker]
    assert parse_qs(urlsplit(marked["link"]).query)["source"] == ["FB"]
    assert urlsplit(marked["link"]).fragment == "offer"
    assert launches.correlated_spec(marked) == marked


def test_normalized_real_fbtool_creative_link_identifies_its_upload():
    assert launches.launch_marker({"creative_link_url": "https://tracker.test/a?ktl=abcdef123456"}) == "abcdef123456"
    assert not launches.launch_marker({"url_tags": "ktl=abcdef123456", "creative_link_url": "https://tracker.test/a?ktl=999999999999"})


def test_real_bridge_rows_without_url_tags_still_correlate_exactly(env, monkeypatch):
    async def stats(account):
        return {"rows": [
            {"id": "ad1", "campaign_id": "ours", "ad_account_id": "777",
             "creative_link_url": "https://tracker.test/a?ktl=abcdef123456"},
            {"id": "ad2", "campaign_id": "manual", "ad_account_id": "777",
             "creative_link_url": "https://tracker.test/a"},
        ]}

    monkeypatch.setattr(bridge, "stats", stats)
    ids, _ = asyncio.run(launches.correlated_campaigns("19046776", "777", {"url_tags": "ktl=abcdef123456"},
                                                     set(), {"ours": {"status": "ACTIVE"}, "manual": {"status": "ACTIVE"}}))
    assert ids == ["ours"]

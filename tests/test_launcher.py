from app import launcher


# ---------------------------------------------------------------- what to launch

CAMPAIGN = {
    "id": 125, "name": "UZ // DemoOffer [BUYER3] quiz", "alias": "BjKLdjHm", "domain": "https://tracker.example.test/",
    "parameters": {
        "keyword": {"name": "keyword", "placeholder": ""},
        "external_id": {"name": "external_id", "placeholder": "{{adset.id}}"},
        "source": {"name": "source", "placeholder": "FB"},
        "sub_id_4": {"name": "buyer", "placeholder": "buyer"},
        "sub_id_8": {"name": "pxl", "placeholder": "{{pixel.id}}"},
        "sub_id_10": {"name": "domonetka", "placeholder": "https://tracker.example.test/4hDKBCwG"},
    },
}


def test_link_and_params():
    assert launcher.campaign_link(CAMPAIGN) == "https://tracker.example.test/BjKLdjHm"
    q = launcher.url_params(CAMPAIGN, buyer_tag="evg")
    # FBTool adds the «?» itself; a second one makes the first parameter «?external_id» and the tracker drops it
    assert not q.startswith("?")
    assert "external_id={{adset.id}}" in q and "source=FB" in q and "pxl={{pixel.id}}" in q
    assert "buyer=evg" in q                      # the placeholder is replaced with the real tag
    assert "keyword" not in q                    # empty parameters are left out
    assert "domonetka" not in q                  # the tracker's own link is not passed by the ad


# ---------------------------------------------------------------- keeping the query short enough

FULL = {"name": "UZ // DemoOffer [BUYER3] quiz", "alias": "BjKLdjHm", "domain": "https://tracker.example.test/", "parameters": {
    "external_id": {"name": "external_id", "placeholder": "{{adset.id}}"},
    "creative_id": {"name": "creative_id", "placeholder": "{{ad.name}}"},
    "ad_campaign_id": {"name": "ad_campaign_id", "placeholder": "{{campaign.id}}"},
    "source": {"name": "source", "placeholder": "FB"},
    "sub_id_2": {"name": "acc", "placeholder": "{{campaign.name}}"},
    "sub_id_3": {"name": "placement", "placeholder": "{{placement}}"},
    "sub_id_4": {"name": "buyer", "placeholder": "buyer"},
    "sub_id_5": {"name": "adset", "placeholder": "{{adset.name}}_{{ad.name}}"},
    "sub_id_6": {"name": "ad", "placeholder": "{{ad.id}}"},
    "sub_id_7": {"name": "ev", "placeholder": "Lead"},
    "sub_id_8": {"name": "pxl", "placeholder": "{{pixel.id}}"},
    "sub_id_9": {"name": "site", "placeholder": "{{site_source_name}}"},
}}


def test_the_ad_id_and_pixel_survive_the_budget():
    """Attribution stays first, and the full tracker template remains available."""
    res = launcher.build_url_params(FULL, buyer_tag="evg", pixel="1396833012440888")
    q = res["query"]
    assert q.startswith("ad={{ad.id}}&pxl=1396833012440888")
    assert res["estimated_length"] <= res["budget"]
    assert "acc={{campaign.name}}" in q and "adset={{adset.name}}_{{ad.name}}" in q
    assert res["dropped"] == []


def test_a_generous_budget_keeps_everything():
    res = launcher.build_url_params(FULL, buyer_tag="evg", pixel="1", budget=10_000)
    assert res["dropped"] == []
    assert "acc={{campaign.name}}" in res["query"]


def test_a_tiny_budget_still_keeps_the_ad_id():
    res = launcher.build_url_params(FULL, buyer_tag="evg", pixel="1396833012440888", budget=40)
    assert res["query"].startswith("ad={{ad.id}}")
    assert res["estimated_length"] <= 40


def test_real_pixel_replaces_the_macro():
    """FBTool expands {{pixel.id}} itself, but a real id leaves nothing to go wrong."""
    q = launcher.url_params(CAMPAIGN, buyer_tag="evg", pixel="1396833012440888")
    assert "pxl=1396833012440888" in q and "{{pixel.id}}" not in q
    assert "external_id={{adset.id}}" in q          # Facebook's own macros stay


def test_geo_from_name_and_offers():
    geo = launcher.campaign_geo(CAMPAIGN, [{"country": ["Uzbekistan"]}])
    assert geo["codes"] == ["UZ"] and geo["agree"]


def test_geo_disagreement_is_reported():
    geo = launcher.campaign_geo(CAMPAIGN, [{"country": ["Poland"]}])
    assert geo["codes"] == ["UZ"] and geo["from_offers"] == ["PL"] and not geo["agree"]


def test_uk_means_gb_for_facebook():
    geo = launcher.campaign_geo({"name": "UK // Iceland Foods [TEAM_A]"}, [{"country": ["United Kingdom"]}])
    assert geo["codes"] == ["GB"] and geo["agree"]



def test_an_empty_buyer_tag_takes_the_campaigns_group(monkeypatch):
    """2026-10-08: three campaigns went out with buyer=buyer - the placeholder - and dropped out of the buyer report."""
    import asyncio
    from app import keitaro, launcher

    async def campaign(cid):
        return {"id": cid, "name": "UZ // DemoOffer [BUYER3] quiz", "group_id": 7, "state": "active",
                "parameters": {"sub_id_6": {"name": "ad", "placeholder": "{{ad.id}}"},
                               "sub_id_4": {"name": "buyer", "placeholder": "buyer"}}}

    async def streams(cid, fresh=False):
        return []

    async def offer_map():
        return {}

    async def group_names():
        return {7: "BUYER3"}
    for name, fn in (("campaign", campaign), ("streams", streams), ("offer_map", offer_map),
                     ("group_names", group_names)):
        monkeypatch.setattr(keitaro, name, fn)
    res = asyncio.run(launcher.prepare(125))
    assert "buyer=buyer3" in res["url_params"] and res["buyer"] == "buyer3" and res["buyer_from"] == "по группе кампании"
    res = asyncio.run(launcher.prepare(125, "team_a"))
    assert "buyer=team_a" in res["url_params"]

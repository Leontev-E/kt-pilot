"""Prepare the campaign link, geo, offers and URL parameters for a 1-3-1 launch."""
from __future__ import annotations

import re

from . import keitaro

GEO_IN_NAME = re.compile(r"^\s*~?\s*([A-Za-z]{2})\s*(?://|-|\|)")
COUNTRY_CODES = {
    "uzbekistan": "UZ", "poland": "PL", "czech republic": "CZ", "czechia": "CZ", "georgia": "GE", "india": "IN",
    "united kingdom": "GB", "great britain": "GB", "united states": "US", "kazakhstan": "KZ", "azerbaijan": "AZ",
    "russia": "RU", "russian federation": "RU", "turkey": "TR", "romania": "RO", "hungary": "HU", "slovakia": "SK",
    "bulgaria": "BG", "italy": "IT", "spain": "ES", "germany": "DE", "france": "FR", "portugal": "PT",
    "greece": "GR", "serbia": "RS", "croatia": "HR", "slovenia": "SI", "lithuania": "LT", "latvia": "LV",
    "estonia": "EE", "ukraine": "UA", "belarus": "BY", "kyrgyzstan": "KG", "tajikistan": "TJ",
    "turkmenistan": "TM", "armenia": "AM", "moldova": "MD", "mexico": "MX", "brazil": "BR", "chile": "CL",
    "colombia": "CO", "peru": "PE", "argentina": "AR", "indonesia": "ID", "malaysia": "MY", "thailand": "TH",
    "vietnam": "VN", "philippines": "PH", "egypt": "EG", "morocco": "MA", "saudi arabia": "SA",
    "united arab emirates": "AE", "south africa": "ZA", "nigeria": "NG", "kenya": "KE",
}
NAME_ALIASES = {"UK": "GB"}          # the team writes UK, Facebook wants GB


# ---------------------------------------------------------------- what to launch

def campaign_link(campaign: dict) -> str:
    domain = str(campaign.get("domain") or "").rstrip("/")
    alias = str(campaign.get("alias") or "")
    return f"{domain}/{alias}" if domain else alias


PIXEL_MACRO = "{{pixel.id}}"
# Keep the tracker template complete. The previous 190-character estimate silently
# dropped names and placements; it was not a limit reported by the Meta API.
# IDs stay first so a long name cannot displace attribution identifiers.
URL_TAGS_BUDGET = 2048
MACRO_SIZE = {"{{ad.id}}": 18, "{{adset.id}}": 18, "{{campaign.id}}": 18, "{{pixel.id}}": 16,
              "{{placement}}": 26, "{{site_source_name}}": 10, "{{campaign.name}}": 40,
              "{{adset.name}}": 48, "{{ad.name}}": 32}
# sub_id_6 identifies the ad in every rule of the ТЗ, sub_id_8 is the pixel: those two come before anything else
PARAM_ORDER = ["ad", "pxl", "external_id", "ad_campaign_id", "source", "buyer", "ev", "placement", "site",
               "creative_id", "acc", "adset", "keyword"]
IDENTITY_DEFAULTS = {"external_id": "{{adset.id}}", "creative_id": "{{ad.name}}",
                     "ad_campaign_id": "{{campaign.id}}"}


def _expanded_size(value: str) -> int:
    size = len(value)
    for macro, grown in MACRO_SIZE.items():
        if macro in value:
            size += (grown - len(macro)) * value.count(macro)
    return size


def url_params(campaign: dict, buyer_tag: str = "", pixel: str = "", budget: int = URL_TAGS_BUDGET) -> str:
    return build_url_params(campaign, buyer_tag, pixel, budget)["query"]


def build_url_params(campaign: dict, buyer_tag: str = "", pixel: str = "",
                     budget: int = URL_TAGS_BUDGET) -> dict:
    """The query Facebook appends to the link, built from the campaign's own parameters and kept short enough.

    The pixel goes in as the real id. The `{{pixel.id}}` macro is FBTool's own and is expanded at upload time;
    the team's earlier upload had it mistyped and lost the pixel on every click. Parameters whose value is a
    ready-made address (the `domonetka` link) belong to the tracker and are not passed by the ad. Empty or
    missing tracker identity placeholders use Meta's ID macros, so a copied Keitaro campaign cannot silently
    lose adset attribution. Configured names and nonempty values remain authoritative. Whatever does not fit
    the budget is reported in `dropped` rather than silently truncated by Facebook later.
    """
    pairs = {}
    parameters = campaign.get("parameters") or {}
    for key in dict.fromkeys([*parameters, *IDENTITY_DEFAULTS]):
        p = parameters.get(key) or {}
        name = str((p or {}).get("name") or key).strip()
        value = str((p or {}).get("placeholder") or "").strip() or IDENTITY_DEFAULTS.get(key, "")
        if not name or not value or value.lower().startswith(("http://", "https://")):
            continue
        if name == "buyer" and buyer_tag:
            value = buyer_tag
        if pixel and value == PIXEL_MACRO:
            value = pixel
        pairs[name] = value
    order = sorted(pairs, key=lambda n: (PARAM_ORDER.index(n) if n in PARAM_ORDER else len(PARAM_ORDER), n))
    kept, dropped, used = [], [], 0
    for name in order:
        cost = len(name) + 1 + _expanded_size(pairs[name]) + (1 if kept else 0)
        if used + cost > budget:
            dropped.append(name)
            continue
        kept.append(f"{name}={pairs[name]}")
        used += cost
    # no leading «?»: FBTool appends one itself, and a second turns the first parameter into «?external_id»
    return {"query": "&".join(kept), "dropped": dropped, "estimated_length": used, "budget": budget}


def campaign_geo(campaign: dict, offers: list[dict] | None = None) -> dict:
    """Country for the ad set, taken from the campaign name and cross-checked against its offers."""
    from_name = ""
    m = GEO_IN_NAME.match(str(campaign.get("name") or ""))
    if m:
        code = m.group(1).upper()
        from_name = NAME_ALIASES.get(code, code)
    from_offers = []
    for o in offers or []:
        for c in (o.get("country") or []):
            code = COUNTRY_CODES.get(str(c).strip().lower())
            if code and code not in from_offers:
                from_offers.append(code)
    codes = [from_name] if from_name else list(from_offers)
    return {"codes": codes, "from_name": from_name, "from_offers": from_offers,
            "agree": bool(from_name) and (not from_offers or from_name in from_offers)}


async def prepare(campaign_id: int, buyer_tag: str = "", pixel: str = "") -> dict:
    """Campaign metadata for the launch screen; stream configuration is not validated."""
    campaign = await keitaro.campaign(int(campaign_id))
    streams = await keitaro.streams(int(campaign_id), fresh=True)
    offer_ids = {int(o["offer_id"]) for s in streams for o in (s.get("offers") or []) if o.get("offer_id")}
    offers = [o for oid, o in (await keitaro.offer_map()).items() if oid in offer_ids]
    # «buyer» left empty went out as buyer=buyer (the placeholder Keitaro holds), and the buyer
    # report lost those clicks: the campaign's group (BUYER1, TEAM_A ...) is the buyer's tag unless someone typed another
    buyer_from = "введена"
    if not buyer_tag:
        group = (await keitaro.group_names()).get(int(campaign.get("group_id") or 0)) or ""
        buyer_tag, buyer_from = re.sub(r"[^a-z0-9_]", "", group.lower()), "по группе кампании"
    tags = build_url_params(campaign, buyer_tag, pixel)
    return {
        "buyer": buyer_tag, "buyer_from": buyer_from if buyer_tag else "",
        "creative_name_param": str(((campaign.get("parameters") or {}).get("creative_id") or {}).get("name") or "creative_id"),
        "campaign": {"id": campaign.get("id"), "name": campaign.get("name"), "alias": campaign.get("alias"),
                     "state": campaign.get("state"), "group_id": campaign.get("group_id")},
        "link": campaign_link(campaign),
        "tracking_url": campaign_link(campaign) + ("?" + tags["query"] if tags["query"] else ""),
        "url_params": tags["query"],
        "url_params_dropped": tags["dropped"],
        "geo": campaign_geo(campaign, offers),
        "offers": [{"id": o.get("id"), "name": o.get("name"), "country": o.get("country")} for o in offers],
        "can_launch": True,  # compatibility with already-open Mini App clients
    }

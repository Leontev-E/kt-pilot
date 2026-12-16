"""Cache the Bulka view separately when both providers can see the same Meta ad."""
from __future__ import annotations

import math
from datetime import date, datetime

from . import db, providers


class InvalidStatistics(ValueError):
    pass


def _number(value, *, integer=False):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise InvalidStatistics("В ответе Булки пропущено числовое значение") from None
    if isinstance(value, bool) or not math.isfinite(number) or not 0 <= number < 2**53:
        raise InvalidStatistics("Булка вернула некорректное значение метрики")
    if integer and not number.is_integer():
        raise InvalidStatistics("Булка вернула дробное значение счётчика")
    return int(number) if integer else number


def _id(value) -> str:
    value = str(value or "")
    if not value.isascii() or not value.isdecimal():
        raise InvalidStatistics("Булка вернула строку без идентификатора Meta")
    return value


def _metrics(insight, first: date, last: date) -> dict:
    try:
        day = date.fromisoformat(insight["date_start"])
    except (KeyError, TypeError, ValueError):
        raise InvalidStatistics("Булка вернула строку без даты") from None
    if not first <= day <= last or insight.get("date_stop") != day.isoformat():
        raise InvalidStatistics("Булка вернула статистику за другой период")
    values = {"day": day.isoformat(), "spend": _number(insight.get("spend")),
              "clicks": _number(insight.get("clicks"), integer=True),
              "impressions": _number(insight.get("impressions"), integer=True),
              "link_clicks": 0, "leads_fb": 0}
    for action in insight.get("actions") or []:
        kind = action.get("action_type")
        if kind == "link_click":
            values["link_clicks"] += _number(action.get("value"), integer=True)
        if kind in ("lead", "offsite_conversion.fb_pixel_lead", "onsite_web_lead"):
            values["leads_fb"] += _number(action.get("value"), integer=True)
    return values


def store(external_id: str, response: dict, first: date, last: date, allowed_cabinets=None) -> dict:
    from . import fbtool

    account = providers.bulka_account_id(external_id)
    allowed = None if allowed_cabinets is None else set(allowed_cabinets)
    now = db.now()
    seen = set()
    seen_ads = set()
    canonical = []
    data = response.get("data")
    if not isinstance(data, list):
        raise InvalidStatistics("Булка не вернула список кабинетов")
    with db.transaction():
        if allowed is None:
            db.exe("DELETE FROM fb_bulka_metrics WHERE profile=? AND day BETWEEN ? AND ?",
                   (external_id, str(first), str(last)))
        else:
            for cabinet in allowed:
                db.exe("DELETE FROM fb_bulka_metrics WHERE profile=? AND cabinet=? AND day BETWEEN ? AND ?",
                       (external_id, cabinet, str(first), str(last)))
        for item in data:
            cabinet = _id(item.get("account_id"))
            if allowed is not None and cabinet not in allowed:
                continue
            currency = str(item.get("currency") or "")
            rows = (item.get("ads") or {}).get("data")
            if not isinstance(rows, list) or not (len(currency) == 3 and currency.isascii() and currency.isalpha()):
                raise InvalidStatistics("В статистике Булки отсутствуют объявления или валюта кабинета")
            currency = currency.upper()
            canonical_ads = []
            for ad in rows:
                ad_id = _id(ad.get("id"))
                if ad_id in seen_ads:
                    raise InvalidStatistics("Булка повторила объявление в ответе")
                seen_ads.add(ad_id)
                previous = db.one("SELECT * FROM fb_ads WHERE ad_id=?", (ad_id,)) or {}
                if previous.get("ad_account_id") and previous["ad_account_id"] != cabinet:
                    raise InvalidStatistics("Кабинет объявления расходится с историей KT Pilot")
                parents = {}
                for key in ("adset", "campaign"):
                    parent = ad.get(key) or {}
                    parent_id = parent.get("id")
                    if parent_id and previous.get(key + "_id") and str(parent_id) != previous[key + "_id"]:
                        raise InvalidStatistics("Иерархия объявления расходится с историей KT Pilot")
                    parents[key] = {"id": _id(parent_id) if parent_id else previous.get(key + "_id"),
                                    "name": parent.get("name") or previous.get(key + "_name"),
                                    "effective_status": parent.get("effective_status") or parent.get("status")
                                                        or previous.get(key + "_status")}
                meta = {
                    "ad_id": ad_id, "account_id": account, "ad_account_id": cabinet,
                    "ad_account_name": item.get("name"), "currency": currency,
                    "name": ad.get("name"), "status": ad.get("status"), "effective_status": ad.get("effective_status"),
                    "buyer_tag": previous.get("buyer_tag"),
                }
                for key, parent in parents.items():
                    meta.update({key + "_id": parent["id"], key + "_name": parent["name"],
                                 key + "_status": parent["effective_status"]})
                observations = (ad.get("insights") or {}).get("data")
                if not isinstance(observations, list):
                    raise InvalidStatistics("Булка не вернула дневную статистику объявления")
                for observation in observations:
                    metrics = _metrics(observation, first, last)
                    identity = (ad_id, metrics["day"])
                    if identity in seen:
                        raise InvalidStatistics("Булка повторила дневную статистику объявления")
                    seen.add(identity)
                    db.exe("INSERT INTO fb_bulka_metrics(profile,ad_id,day,cabinet,ad,metrics,updated_at) "
                           "VALUES(?,?,?,?,?,?,?)", (external_id, ad_id, metrics["day"], cabinet,
                                                    db.jdump(meta), db.jdump(metrics), now))
                if not previous or previous.get("account_id") == account:
                    canonical_ads.append({**ad, **parents, "name": ad.get("name") or previous.get("name"),
                                          "status": ad.get("status") or previous.get("status"),
                                          "effective_status": ad.get("effective_status") or previous.get("effective_status"),
                                          "creative": {"thumbnail_url": previous.get("thumbnail")}})
            if canonical_ads:
                canonical.append({**item, "currency": currency, "ads": {"data": canonical_ads}})
        fbtool._store_stats(account, {"data": canonical}, source_is_bridge=True, source_is_bulka=True)
        db.set_setting("bulka_stats_synced_at:" + external_id, now)
    return {"accounts": 1, "ads": len(seen_ads), "days_with_data": len({day for _, day in seen}),
            "synced_at": now, "requests_left": response.get("requestsLeft")}


def report_data(external_id: str, first: date, last: date, cabinets=None):
    from . import semantics

    ads, stats = {}, []
    allowed = None if cabinets is None else set(cabinets)
    for row in db.q("SELECT ad_id,cabinet,ad,metrics FROM fb_bulka_metrics "
                    "WHERE profile=? AND day BETWEEN ? AND ? ORDER BY day", (external_id, str(first), str(last))):
        if allowed is None or row["cabinet"] in allowed:
            ad = db.jload(row["ad"], {})
            ads[row["ad_id"]] = ad
            stats.append({"ad_id": row["ad_id"], "currency": ad.get("currency"), **db.jload(row["metrics"], {})})
    binding = db.one("SELECT account,bound_at FROM fb_bulka_bindings WHERE external_id=?", (external_id,))
    if binding:
        cutover = datetime.fromisoformat(binding["bound_at"].replace("Z", "+00:00")).astimezone(semantics.tz()).date()
        observed = {(row["ad_id"], row["day"]) for row in stats}
        history = db.q("SELECT a.*,s.day,s.spend,s.impressions,s.clicks,s.link_clicks,s.leads_fb,s.currency AS observed_currency "
                       "FROM fb_ads a JOIN fb_stats s ON s.ad_id=a.ad_id "
                       "WHERE a.account_id=? AND s.day BETWEEN ? AND ?", (binding["account"], str(first), str(min(last, cutover))))
        for row in history:
            if (row["ad_id"], row["day"]) in observed or (allowed is not None and row["ad_account_id"] not in allowed):
                continue
            ads.setdefault(row["ad_id"], row)
            stats.append({**row, "currency": row["observed_currency"]})
    return ads, stats

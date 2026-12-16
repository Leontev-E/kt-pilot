"""FBTool.pro API: FB accounts, ad accounts, ads and daily stats; pause/start. Quota-aware (100 requests/day).

Access tokens and cookies from FBTool responses are dropped immediately and never stored or logged.
"""
from __future__ import annotations

import asyncio
import math
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit

import httpx

from . import bridge, bulka, bulka_stats, config, db, keitaro, providers
from . import semantics as sem

BASE = "https://fbtool.pro/api/"
SECRET_FIELDS = {"access_token", "token", "cookie", "cookies", "proxy", "password"}
RESERVE_ON_DEMAND = 25          # requests kept for buyers' questions and pause/start
transport: httpx.AsyncBaseTransport | None = None
_lock = asyncio.Lock()


class FBToolError(Exception):
    pass


def enabled() -> bool:
    return bool(config.settings.fbtool_key) and db.setting_bool("fbtool_enabled")


def _scrub(o):
    if isinstance(o, dict):
        return {k: _scrub(v) for k, v in o.items() if k not in SECRET_FIELDS}
    if isinstance(o, list):
        return [_scrub(x) for x in o]
    return o


def _quota_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def quota() -> dict:
    r = db.one("SELECT * FROM fb_quota WHERE day=?", (_quota_day(),)) or {}
    used = int(r.get("used") or 0)
    left = r.get("left_reported")
    limit = config.settings.fbtool_daily_limit
    left = int(left) if left is not None else max(0, limit - used)
    return {"day": _quota_day(), "used": used, "left": left, "limit": limit}


def _note_request(left_reported) -> None:
    db.exe("INSERT INTO fb_quota(day, used, left_reported) VALUES (?, 1, ?) "
           "ON CONFLICT(day) DO UPDATE SET used=used+1, left_reported=COALESCE(excluded.left_reported, left_reported)",
           (_quota_day(), left_reported))


def can_spend(n: int, on_demand: bool) -> bool:
    left = quota()["left"]
    return left - n >= (0 if on_demand else RESERVE_ON_DEMAND)


async def _call(method: str, http: str = "GET", params: dict | None = None, data: dict | None = None,
                on_demand: bool = False):
    profile = (params or {}).get("account") or (data or {}).get("account")
    if profile and providers.bulka_external_id(str(profile)):
        raise FBToolError("Для этого профиля выбран сервис Булка")
    if not config.settings.fbtool_key:
        raise FBToolError("FBTool не подключён")
    if not can_spend(1, on_demand):
        raise FBToolError("Дневной лимит запросов FBTool почти исчерпан, данные обновятся завтра")
    base = (config.settings.fbtool_base_url or BASE).rstrip("/") + "/"
    q = {"key": config.settings.fbtool_key, **(params or {})}
    async with httpx.AsyncClient(timeout=120, transport=transport, headers={"User-Agent": "kt-pilot/1.0"}) as c:
        try:
            r = await c.request(http, base + method, params=q, data=data)
        except httpx.HTTPError as e:
            raise FBToolError(f"FBTool недоступен: {type(e).__name__}") from None
    try:
        js = r.json()
    except ValueError:
        _note_request(None)
        raise FBToolError(f"FBTool ответил {r.status_code}") from None
    left = js.get("requestsLeft") if isinstance(js, dict) else None
    if (isinstance(js, dict) and js.get("success") is False
            and str(js.get("message") or "").strip().rstrip(".!").casefold() == "daily request limit exceeded"):
        left = 0
    _note_request(left)
    if isinstance(js, dict) and js.get("success") is False:
        raise FBToolError(str(js.get("message") or "FBTool отказал")[:300])
    return _scrub(js)


def _items(js) -> list:
    if isinstance(js, dict):
        if isinstance(js.get("data"), list):
            return js["data"]
        return [v for k, v in js.items() if k not in ("requestsLeft", "success", "message") and isinstance(v, dict)]
    return js if isinstance(js, list) else []


# ---------------------------------------------------------------- sync

async def sync_accounts(on_demand: bool = False) -> list[dict]:
    js = await _call("get-accounts", on_demand=on_demand)
    changes = []
    now = db.now()
    for a in providers.fbtool_accounts(_items(js)):
        aid = str(a.get("id"))
        status = str(a.get("status") or "")
        old = db.one("SELECT status FROM fb_accounts WHERE id=?", (aid,))
        if old and old["status"] != status:
            change = {"id": aid, "name": a.get("name"), "from": old["status"], "to": status}
            changes.append(change)
            record_account_transition(change)
        db.exe("INSERT INTO fb_accounts(id, name, status, prev_status, updated_at) VALUES (?, ?, ?, ?, ?) "
               "ON CONFLICT(id) DO UPDATE SET prev_status=fb_accounts.status, name=excluded.name, "
               "status=excluded.status, updated_at=excluded.updated_at",
               (aid, a.get("name"), status, old["status"] if old else None, now))
    db.set_setting("fb_accounts_synced_at", now)
    return changes


def record_account_transition(change: dict) -> None:
    from . import notifications
    old, new = change['from'], change['to']
    if not old or not new or (old == '1') == (new == '1'):
        return
    key = f"fb_account:{change['id']}"
    payload = new == '1'
    existing = db.one("SELECT payload_hash FROM alert_incidents WHERE incident_key=?", (key,))
    if not existing or existing['payload_hash'] != notifications.signature(payload):
        notifications.observe(key, 'fb_account', payload, replace=True)


def active_accounts() -> list[dict]:
    return db.q("SELECT * FROM fb_accounts WHERE status='1' ORDER BY id")


def _tags(url_tags: str) -> dict:
    if not url_tags:
        return {}
    try:
        qs = urlsplit(url_tags if url_tags.startswith("http") else "http://x/" + url_tags.lstrip("/")).query
    except ValueError:
        return {}
    return dict(parse_qsl(qs, keep_blank_values=True))


def _actions_value(actions, kinds: tuple) -> int:
    total = 0
    for a in actions or []:
        if a.get("action_type") in kinds:
            try:
                total += int(float(a.get("value") or 0))
            except (TypeError, ValueError):
                pass
    return total


async def _bridge_daily_stats(account: str, first: date, last: date) -> dict:
    cabinets: dict[str, dict] = {}
    ads: dict[str, dict] = {}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        dates = f"{day} - {day}"
        try:
            snapshot = await asyncio.wait_for(bridge.stats(account, dates=dates, strict=True), timeout=45)
        except TimeoutError:
            raise FBToolError("FBTool не ответил на запрос дневной статистики") from None
        rows = snapshot.get("rows") if isinstance(snapshot, dict) else None
        if (not isinstance(rows, list) or not rows or snapshot.get("validated_metrics") is not True
                or snapshot.get("count") != len(rows)
                or str(snapshot.get("account")) != account or snapshot.get("dates") != dates):
            raise FBToolError(f"FBTool вернул неполную статистику за {day}")

        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise FBToolError(f"FBTool вернул некорректное объявление за {day}")
            ad_id, cabinet_id, campaign_id, adset_id = (
                str(row.get(key) or "") for key in ("id", "ad_account_id", "campaign_id", "adset_id")
            )
            currency = str(row.get("currency") or "").upper()
            if (str(row.get("account")) != account or ad_id in seen
                    or not all(value.isascii() and value.isdecimal()
                               for value in (ad_id, cabinet_id, campaign_id, adset_id))
                    or len(currency) != 3 or not currency.isascii() or not currency.isalpha()):
                raise FBToolError(f"FBTool не подтвердил кабинет, объявление или валюту за {day}")
            seen.add(ad_id)
            cabinet = cabinets.setdefault(cabinet_id, {
                "account_id": cabinet_id, "name": row.get("ad_account_name"),
                "currency": currency, "ads": {"data": []},
            })
            if cabinet["currency"] != currency:
                raise FBToolError(f"FBTool вернул разные валюты для кабинета {cabinet_id}")
            metrics = [row.get(key) for key in ("spend", "impressions", "clicks", "link_click", "leads")]
            if not all(type(value) in (float, int) and 0 <= value < 2**53 and math.isfinite(value) for value in metrics):
                raise FBToolError(f"FBTool вернул некорректные метрики за {day}")
            spend, impressions, clicks, link_clicks, leads = metrics
            raw_status = row.get("effective_status")
            status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
            if status in ("", "UNKNOWN"):
                raise FBToolError(f"FBTool не подтвердил статус объявления {ad_id}")
            if ad_id not in ads:
                ads[ad_id] = {"id": ad_id, "insights": {"data": []}, "account_id": cabinet_id,
                              "adset": {"id": adset_id}, "campaign": {"id": campaign_id}}
                cabinet["ads"]["data"].append(ads[ad_id])
            ad = ads[ad_id]
            if (ad["account_id"], ad["adset"]["id"], ad["campaign"]["id"]) != (cabinet_id, adset_id, campaign_id):
                raise FBToolError(f"FBTool вернул разные связи для объявления {ad_id}")
            link = row.get("creative_link_url")
            ad.update(
                name=row.get("name"), status=row.get("status"), effective_status=status,
                creative={"url_tags": link if isinstance(link, str) else "", "thumbnail_url": row.get("thumbnail")},
                adset={"id": adset_id, "name": row.get("adset_name"),
                       "effective_status": row.get("adset_effective_status"), "status": row.get("adset_status")},
                campaign={"id": campaign_id, "name": row.get("campaign_name"),
                          "effective_status": row.get("campaign_effective_status"), "status": row.get("campaign_status")},
            )
            ad["insights"]["data"].append({
                "date_start": str(day), "spend": spend, "impressions": impressions,
                "clicks": clicks, "actions": [
                    {"action_type": "link_click", "value": link_clicks},
                    {"action_type": "lead", "value": leads},
                ],
            })
    return {"data": list(cabinets.values())}


async def sync_bulka_account(external_id: str, first: date, last: date, allowed_cabinets=None) -> dict:
    if not providers.bulka_enabled():
        raise FBToolError("Булка не подключена")
    canonical = providers.bulka_account_id(external_id)
    response = await bulka.statistics(external_id, first, last)
    if providers.bulka_account_id(external_id) != canonical:
        raise FBToolError("Привязка профиля изменилась во время обновления. Обновите отчёт повторно")
    try:
        return bulka_stats.store(external_id, response, first, last, allowed_cabinets)
    except bulka_stats.InvalidStatistics as error:
        raise FBToolError(str(error)) from None


async def sync_stats(days: int = 2, on_demand: bool = False, accounts: list[str] | None = None,
                     *, provider: str | None = None) -> dict:
    """Refresh ads and daily insights for active FB profiles."""
    async with _lock:
        t = sem.today()
        f = t - timedelta(days=max(1, days) - 1)
        use_bridge = bridge.enabled()
        accs = list(accounts) if accounts is not None else [a["id"] for a in active_accounts()]
        if use_bridge and accounts is None:
            unlisted = db.q("""SELECT DISTINCT c.account FROM fb_campaigns c LEFT JOIN fb_accounts a ON a.id=c.account
                               WHERE c.managed=1 AND c.deleted_at IS NULL AND a.id IS NULL AND c.account<>''""")
            accs = sorted(set(accs) | {row["account"] for row in unlisted})
        if accounts is None and providers.bulka_enabled() and provider != "fbtool":
            linked = db.q("SELECT account FROM fb_bulka_bindings UNION "
                          "SELECT account FROM fb_cabinets WHERE account LIKE 'bulka:%'")
            accs = sorted(set(accs) | {row["account"] for row in linked})
        done, errors, ads_seen = 0, [], 0
        failed_profiles = []
        transitions = []
        exhausted = False
        db.set_setting("fb_stats_attempted_at", db.now())
        for acc in accs:
            external_id = providers.bulka_external_id(acc)
            if provider and provider != ("bulka" if external_id else "fbtool"):
                continue
            if not external_id and not (use_bridge or enabled()):
                continue
            if not external_id and exhausted:
                continue
            try:
                if external_id:
                    summary = await sync_bulka_account(external_id, f, t)
                    ads_seen += summary["ads"]
                    done += 1
                    continue
                if use_bridge:
                    js = await _bridge_daily_stats(acc, f, t)
                else:
                    js = await _call("get-statistics", params={"account": acc, "mode": "ads", "status": "all",
                                                             "dates": f"{f} - {t}", "byDay": 1}, on_demand=on_demand)
                with db.transaction():
                    profile_transitions = []
                    ads_seen += _store_stats(acc, js, profile_transitions, source_is_bridge=use_bridge)
                transitions.extend(profile_transitions)
            except (FBToolError, bridge.BridgeError, bulka.BulkaError) as e:
                errors.append(f"{acc}: {e}")
                failed_profiles.append(acc)
                if not external_id and not use_bridge and ("лимит" in str(e) or "Daily request limit exceeded" in str(e)):
                    exhausted = True
                continue
            done += 1
        if done and not errors:
            db.set_setting("fb_stats_synced_at", db.now())
        if failed_profiles:
            db.audit(None, "fbtool_stats_incomplete", {"profiles_synced": done, "failed_profiles": failed_profiles})
        return {"accounts": done, "errors": errors, "ads": ads_seen, "quota": quota(), "transitions": transitions}


async def refresh() -> dict:
    if not bridge.enabled():
        await sync_accounts(on_demand=True)
    return await sync_stats(days=2, on_demand=True, provider="fbtool")


FB_AD_PROBLEMS = ('DISAPPROVED', 'WITH_ISSUES')


def _store_stats(account: str, js, transitions: list | None = None, *, source_is_bridge: bool = False,
                 source_is_bulka: bool = False) -> int:
    from . import notifications
    now = db.now()
    n = 0
    seen = set()
    for adacc in _items(js):
        ad_acc_id = str(adacc.get("account_id") or "")
        ad_acc_name = adacc.get("name")
        currency = _currency_code(adacc.get("currency"))
        for ad in ((adacc.get("ads") or {}).get("data") or []):
            n += 1
            ad_id = str(ad.get("id") or '')
            if not ad_id:
                continue
            seen.add(ad_id)
            cr = ad.get("creative") or {}
            tags = _tags(cr.get("url_tags") or "")
            adset = ad.get("adset") or {}
            camp = ad.get("campaign") or {}
            old = db.one("SELECT effective_status,buyer_tag,pixel,account_id,ad_account_id,adset_id,campaign_id,currency "
                         "FROM fb_ads WHERE ad_id=?", (ad_id,))
            if (not source_is_bulka and old and old["account_id"] != account
                    and providers.bulka_external_id(str(old["account_id"] or ""))):
                if old["ad_account_id"] and old["ad_account_id"] != ad_acc_id:
                    raise FBToolError("Кабинет объявления расходится с историей KT Pilot")
                meta = {"ad_id": ad_id, "account_id": account, "ad_account_id": ad_acc_id,
                        "ad_account_name": ad_acc_name, "currency": currency, "name": ad.get("name"),
                        "status": ad.get("status"), "effective_status": ad.get("effective_status"),
                        "buyer_tag": tags.get("buyer") or old["buyer_tag"],
                        "adset_id": str(adset.get("id") or ""), "adset_name": adset.get("name"),
                        "adset_status": adset.get("effective_status") or adset.get("status"),
                        "campaign_id": str(camp.get("id") or ""), "campaign_name": camp.get("name"),
                        "campaign_status": camp.get("effective_status") or camp.get("status")}
                for insight in (ad.get("insights") or {}).get("data") or []:
                    day = str(insight.get("date_start") or "")[:10]
                    if day:
                        metrics = _daily_metrics(insight, currency)
                        db.exe("INSERT INTO fbtool_shared_metrics(profile,ad_id,day,ad,metrics) VALUES(?,?,?,?,?) "
                               "ON CONFLICT(profile,day,ad_id) DO UPDATE SET ad=excluded.ad,metrics=excluded.metrics",
                               (account, ad_id, day, db.jdump(meta), db.jdump(metrics)))
                continue
            ad_profile = account
            if source_is_bridge and old:
                context = {"ad_account_id": ad_acc_id, "adset_id": str(adset.get("id") or ""),
                           "campaign_id": str(camp.get("id") or ""), "currency": currency}
                if any(old[key] and str(old[key]).upper() != value for key, value in context.items()):
                    raise FBToolError(f"Статистика FBTool расходится с привязкой объявления {ad_id}")
                tags = {"buyer": old["buyer_tag"], "pxl": old["pixel"], **tags}
                ad_profile = old["account_id"] or account
            db.exe("""INSERT INTO fb_ads(ad_id, account_id, ad_account_id, ad_account_name, currency, name, status,
                      effective_status, prev_effective_status, adset_id, adset_name, adset_status, campaign_id,
                      campaign_name, campaign_status, buyer_tag, pixel, thumbnail, updated_at)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(ad_id) DO UPDATE SET account_id=excluded.account_id,
                      ad_account_id=excluded.ad_account_id, ad_account_name=excluded.ad_account_name,
                      currency=excluded.currency, name=excluded.name, status=excluded.status,
                      prev_effective_status=fb_ads.effective_status, effective_status=excluded.effective_status,
                      adset_id=excluded.adset_id, adset_name=excluded.adset_name, adset_status=excluded.adset_status,
                      campaign_id=excluded.campaign_id, campaign_name=excluded.campaign_name,
                      campaign_status=excluded.campaign_status, buyer_tag=excluded.buyer_tag, pixel=excluded.pixel,
                      thumbnail=excluded.thumbnail, updated_at=excluded.updated_at""",
                   (ad_id, ad_profile, ad_acc_id, ad_acc_name, currency, ad.get("name"), ad.get("status"),
                    ad.get("effective_status"), old["effective_status"] if old else None,
                    str(adset.get("id") or ""), adset.get("name"), adset.get("effective_status") or adset.get("status"),
                    str(camp.get("id") or ""), camp.get("name"), camp.get("effective_status") or camp.get("status"),
                    tags.get("buyer"), tags.get("pxl"), cr.get("thumbnail_url"), now))
            status = ad.get('effective_status')
            previous = (old or {}).get('effective_status')
            if status and status != previous and transitions is not None:
                transitions.append({'ad_id': ad_id, 'from': previous, 'to': status})
            if status == 'ACTIVE':
                for problem in FB_AD_PROBLEMS:
                    notifications.resolve(f'fb_ad:{ad_id}:{problem}')
            elif status in FB_AD_PROBLEMS:
                key = f'fb_ad:{ad_id}:{status}'
                other = next(problem for problem in FB_AD_PROBLEMS if problem != status)
                notifications.resolve(f'fb_ad:{ad_id}:{other}')
                existing = notifications.incident(key)
                if source_is_bridge:
                    # First sightings are actionable in managed campaigns or claimed cabinets.
                    tracked = not previous and db.one(
                        """SELECT 1 FROM fb_campaigns WHERE campaign_id=? AND account=? AND ad_account=?
                           AND managed=1 AND deleted_at IS NULL
                           UNION ALL SELECT 1 FROM fb_cabinets WHERE account=? AND ad_account=? LIMIT 1""",
                        (str(camp.get("id") or ""), ad_profile, ad_acc_id, ad_profile, ad_acc_id),
                    )
                    new_incident = previous != status and bool(previous or tracked)
                else:
                    new_incident = previous != status or not existing or existing['state'] == 'resolved'
                if new_incident:
                    notifications.observe(key, 'fb_ad', status)
                elif existing and existing['state'] == 'open':
                    db.exe("UPDATE alert_incidents SET last_seen_at=? WHERE incident_key=? AND state='open'",
                           (now, key))
            else:
                for problem in FB_AD_PROBLEMS:
                    notifications.resolve(f'fb_ad:{ad_id}:{problem}')
            for ins in ((ad.get("insights") or {}).get("data") or []):
                day = str(ins.get("date_start") or "")[:10]
                if not day:
                    continue
                metrics = _daily_metrics(ins, currency)
                db.exe("""INSERT INTO fb_stats(ad_id, day, spend, impressions, clicks, link_clicks, leads_fb, currency,
                          updated_at) VALUES (?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(ad_id, day) DO UPDATE SET spend=excluded.spend,
                          impressions=excluded.impressions, clicks=excluded.clicks, link_clicks=excluded.link_clicks,
                          leads_fb=excluded.leads_fb, currency=excluded.currency, updated_at=excluded.updated_at""",
                       (ad_id, day, metrics["spend"], metrics["impressions"], metrics["clicks"],
                        metrics["link_clicks"], metrics["leads_fb"], currency, now))
    if not source_is_bridge:
        # This function runs only after a successful profile response. Skipped and failed fetches never reach it.
        for row in db.q("""SELECT a.ad_id, i.incident_key FROM fb_ads a JOIN alert_incidents i
                           ON i.incident_key IN ('fb_ad:' || a.ad_id || ':DISAPPROVED',
                                                 'fb_ad:' || a.ad_id || ':WITH_ISSUES')
                           WHERE a.account_id=? AND i.state='open' AND a.updated_at <= ?""",
                        (account, notifications.utc_before(hours=48))):
            if row['ad_id'] not in seen:
                notifications.resolve(row['incident_key'])
    return n


def _daily_metrics(insight: dict, currency) -> dict:
    actions = insight.get("actions") or []
    return {"spend": float(insight.get("spend") or 0), "impressions": int(float(insight.get("impressions") or 0)),
            "clicks": int(float(insight.get("clicks") or 0)), "link_clicks": _actions_value(actions, ("link_click",)),
            "leads_fb": _actions_value(actions, ("lead", "offsite_conversion.fb_pixel_lead", "onsite_web_lead")),
            "currency": currency}


async def set_status(account: str, fb_id: str, action: str, *, level=None, ad_account=None) -> dict | None:
    from . import writes
    if not writes.allowed():
        raise FBToolError(writes.MESSAGE)
    if action not in ("start", "stop"):
        raise FBToolError("Неизвестное действие")
    external_id = providers.bulka_external_id(account)
    if external_id:
        try:
            return await bulka.set_status(external_id, fb_id, action, level=level, ad_account=ad_account)
        except bulka.BulkaUnknownOutcome:
            raise
        except bulka.BulkaError as error:
            raise FBToolError(str(error)) from None
    await _call("status", http="POST", params={"account": account}, data={"id": fb_id, "action": action},
                on_demand=True)


# ---------------------------------------------------------------- lookups

def find_entity(level: str, fb_id: str) -> dict | None:
    fb_id = str(fb_id)
    if level == "ad":
        r = db.one("SELECT * FROM fb_ads WHERE ad_id=?", (fb_id,))
        return r and {"name": r["name"], "status": r["effective_status"], "account_id": r["account_id"]}
    col = {"adset": "adset", "campaign": "campaign"}.get(level)
    if col not in {"adset", "campaign"}:
        return None
    r = db.one(f"SELECT * FROM fb_ads WHERE {col}_id=? ORDER BY updated_at DESC LIMIT 1", (fb_id,))
    return r and {"name": r[f"{col}_name"], "status": r[f"{col}_status"], "account_id": r["account_id"]}


def fbtool_entity_rows(level: str, fb_id: str, account: str | None = None) -> list[dict]:
    column = {"ad": "ad_id", "adset": "adset_id", "campaign": "campaign_id"}[level]
    if column not in {"ad_id", "adset_id", "campaign_id"}:
        raise ValueError("Invalid FBTool column")
    canonical = db.q(f"SELECT * FROM fb_ads WHERE {column}=? ORDER BY updated_at DESC", (str(fb_id),))
    rows = providers.fbtool_accounts(canonical, key="account_id")
    shared = db.q(f"SELECT profile,ad FROM fbtool_shared_metrics WHERE json_extract(ad,'$.{column}')=? "
                  "ORDER BY day DESC", (str(fb_id),))
    rows.extend(db.jload(row["ad"], {}) for row in providers.fbtool_accounts(shared, key="profile"))
    return [row for row in rows if account is None or row.get("account_id") == account]


def remember_status(level: str, fb_id: str, status: str, *, fbtool_account: str | None = None) -> None:
    if level not in {"ad", "adset", "campaign"}:
        raise ValueError("Invalid entity level")
    if fbtool_account is not None:
        column = {"ad": "ad_id", "adset": "adset_id", "campaign": "campaign_id"}[level]
        status_column = "effective_status" if level == "ad" else level + "_status"
        with db.transaction():
            assignments = "effective_status=?, status=?" if level == "ad" else f"{status_column}=?"
            args = (status, status) if level == "ad" else (status,)
            db.exe(f"UPDATE fb_ads SET {assignments} WHERE account_id=? AND {column}=?",
                   (*args, fbtool_account, str(fb_id)))
            db.exe(f"UPDATE fbtool_shared_metrics SET ad=json_set(ad,'$.{status_column}',?) "
                   f"WHERE profile=? AND json_extract(ad,'$.{column}')=?", (status, fbtool_account, str(fb_id)))
        return
    if level == "ad":
        db.exe("UPDATE fb_ads SET effective_status=?, status=? WHERE ad_id=?", (status, status, str(fb_id)))
    elif level in ("adset", "campaign"):
        db.exe(f"UPDATE fb_ads SET {level}_status=? WHERE {level}_id=?", (status, str(fb_id)))


def remember_bulka_status(account: str, external: str, cabinet: str, level: str, fb_id: str, receipt: dict) -> None:
    if level not in {"ad", "adset", "campaign"}:
        raise ValueError("Invalid entity level")
    column = {"ad": "ad_id", "adset": "adset_id", "campaign": "campaign_id"}[level]
    target = (account, cabinet, str(fb_id))
    with db.transaction():
        if level == "ad":
            db.exe("UPDATE fb_ads SET status=?,effective_status=COALESCE(?,effective_status) "
                   "WHERE account_id=? AND ad_account_id=? AND ad_id=?",
                   (receipt["configured_status"], receipt["effective_status"], *target))
            db.exe("UPDATE fb_bulka_metrics SET ad=json_set(ad,'$.status',?,'$.effective_status',"
                   "COALESCE(?,json_extract(ad,'$.effective_status'))) "
                   "WHERE profile=? AND cabinet=? AND ad_id=?",
                   (receipt["configured_status"], receipt["effective_status"], external, cabinet, str(fb_id)))
        elif receipt["effective_status"] is not None:
            db.exe(f"UPDATE fb_ads SET {level}_status=? WHERE account_id=? AND ad_account_id=? AND {column}=?",
                   (receipt["effective_status"], *target))
            db.exe(f"UPDATE fb_bulka_metrics SET ad=json_set(ad,'$.{level}_status',?) "
                   f"WHERE profile=? AND cabinet=? AND json_extract(ad,'$.{column}')=?",
                   (receipt["effective_status"], external, cabinet, str(fb_id)))


async def ad_group_map() -> dict[str, int]:
    """FB ad id -> Keitaro campaign group (buyer), from tracker clicks for 30 days."""
    async def build():
        t = sem.today()
        rows = (await keitaro.report(["sub_id_6", "campaign_group_id"], t - timedelta(days=29), t, [],
                                     measures=["clicks"], limit=20000, ttl=1800)).get("rows", [])
        best: dict[str, tuple[float, int]] = {}
        for r in rows:
            ad = str(r.get("sub_id_6") or "")
            if not ad or "{{" in ad:
                continue
            c = float(r.get("clicks") or 0)
            if c > best.get(ad, (0, 0))[0]:
                best[ad] = (c, int(r.get("campaign_group_id") or 0))
        return {k: v[1] for k, v in best.items()}
    return await keitaro.cached("fb:adgroup", 1800, build)


async def group_for_entity(level: str, fb_id: str) -> int | None:
    m = await ad_group_map()
    if level == "ad":
        return m.get(str(fb_id))
    col = {"adset": "adset_id", "campaign": "campaign_id"}[level]
    ads = {r["ad_id"] for r in db.q(f"SELECT ad_id FROM fb_ads WHERE {col}=?", (str(fb_id),))}
    ads.update(r["ad_id"] for r in db.q(f"SELECT DISTINCT ad_id FROM fbtool_shared_metrics "
                                        f"WHERE json_extract(ad,'$.{col}')=?", (str(fb_id),)))
    groups = {m[a] for a in ads if a in m}
    return groups.pop() if len(groups) == 1 else None


# ---------------------------------------------------------------- report: FB spend joined with the tracker

LEVEL_COLS = {"ad": ("ad_id", "name"), "adset": ("adset_id", "adset_name"),
              "campaign": ("campaign_id", "campaign_name"), "account": ("ad_account_id", "ad_account_name"),
              "buyer_tag": ("buyer_tag", "buyer_tag")}


def _currency_code(value) -> str | None:
    if isinstance(value, str):
        code = value.strip().upper()
        if len(code) == 3 and code.isascii() and code.isalpha() and code not in {"XXX", "UNK"}:
            return code
    return None


def _spend_note(amounts, missing: bool) -> str | None:
    details = []
    if len(amounts) > 1:
        details.append(f"Расход в нескольких валютах ({', '.join(sorted(amounts))}).")
    if missing:
        details.append("Для части расхода неизвестна валюта.")
    return " ".join(details) or None


async def report(scope, period="7d", level: str = "campaign", search: str = "", only_active: bool = False,
                 limit: int = 40, *, account: str | None = None, ad_accounts=None, provider: str | None = None) -> dict:
    from .analytics import derive
    f, to, _ = sem.period_range(period)
    idcol, namecol = LEVEL_COLS.get(level, LEVEL_COLS["campaign"])
    if provider == "bulka":
        external_id = providers.bulka_external_id(account or "")
        if not external_id:
            raise FBToolError("Профиль не подключён к Булке")
        ads, stats = bulka_stats.report_data(external_id, f, to, ad_accounts)
    else:
        rows = db.q("SELECT * FROM fb_ads")
        if provider == "fbtool":
            rows = providers.fbtool_accounts(rows, key="account_id")
        ads = {r["ad_id"]: r for r in rows if (account is None or r["account_id"] == account)
               and (ad_accounts is None or r["ad_account_id"] in ad_accounts)}
        stats = [r for r in db.q("SELECT * FROM fb_stats WHERE day BETWEEN ? AND ?", (str(f), str(to)))
                 if r["ad_id"] in ads]
        observed = {(row["ad_id"], row["day"]) for row in stats}
        shared = db.q("""SELECT observation.profile,observation.ad_id,observation.day,latest.ad,observation.metrics
                         FROM fbtool_shared_metrics observation JOIN fbtool_shared_metrics latest
                           ON latest.profile=observation.profile AND latest.ad_id=observation.ad_id
                          AND latest.day=(SELECT MAX(s.day) FROM fbtool_shared_metrics s
                                          WHERE s.profile=observation.profile AND s.ad_id=observation.ad_id)
                         WHERE observation.day BETWEEN ? AND ? ORDER BY observation.day DESC,observation.profile""",
                      (str(f), str(to)))
        for row in providers.fbtool_accounts(shared, key="profile"):
            identity = (row["ad_id"], row["day"])
            shared_ad = db.jload(row["ad"], {})
            if (identity in observed or (account and account != row["profile"])
                    or (ad_accounts is not None and shared_ad.get("ad_account_id") not in ad_accounts)):
                continue
            observed.add(identity)
            ads.setdefault(row["ad_id"], shared_ad)
            stats.append({"ad_id": row["ad_id"], "day": row["day"], **db.jload(row["metrics"], {})})
        if provider is None:
            for row in db.q("SELECT profile,ad_id,day,ad,metrics FROM fb_bulka_metrics "
                            "WHERE day BETWEEN ? AND ? ORDER BY day,profile", (str(f), str(to))):
                identity = (row["ad_id"], row["day"])
                if identity in observed:
                    continue
                bulka_ad = db.jload(row["ad"], {})
                if ((account and account != providers.bulka_account_id(row["profile"]))
                        or (ad_accounts is not None and bulka_ad.get("ad_account_id") not in ad_accounts)):
                    continue
                observed.add(identity)
                ads.setdefault(row["ad_id"], bulka_ad)
                stats.append({"ad_id": row["ad_id"], "day": row["day"], "currency": bulka_ad.get("currency"),
                              **db.jload(row["metrics"], {})})
    gm = await ad_group_map()
    kf = scope.report_filters()
    tr = (await keitaro.report(["sub_id_6"], f, to, kf, limit=20000)).get("rows", [])
    tracker = {str(r.get("sub_id_6")): r for r in tr}
    revenue_currency = _currency_code(config.settings.keitaro_report_currency)
    agg: dict[str, dict] = {}
    for s in stats:
        ad = ads.get(s["ad_id"])
        if not ad:
            continue
        gid = gm.get(s["ad_id"])
        if not scope.all and (gid is None or not scope.allows_group(gid)):
            continue
        if only_active and ad.get("effective_status") != "ACTIVE":
            continue
        key = str(ad.get(idcol) or "")
        name = ad.get(namecol) or key
        if search and search.lower() not in f"{name} {key} {ad.get('campaign_name')}".lower():
            continue
        g = agg.setdefault(key, {"id": key, "name": name, "amounts": {}, "missing_currency": False,
                                 "impressions": 0, "fb_clicks": 0, "link_clicks": 0, "leads_fb": 0,
                                 "ads": set(), "routes": set(),
                                 "status": ad.get("effective_status") if level == "ad" else
                                 ad.get(f"{level}_status") if level in ("adset", "campaign") else None,
                                 "account": ad.get("ad_account_name"), "buyer_tag": ad.get("buyer_tag")})
        # The unit belongs to the daily observation. A later cabinet snapshot cannot relabel earlier spend.
        currency = _currency_code(s.get("currency"))
        if currency:
            g["amounts"][currency] = g["amounts"].get(currency, 0.0) + float(s["spend"] or 0)
        else:
            g["missing_currency"] = True
        g["impressions"] += int(s["impressions"] or 0)
        g["fb_clicks"] += int(s["clicks"] or 0)
        g["link_clicks"] += int(s["link_clicks"] or 0)
        g["leads_fb"] += int(s["leads_fb"] or 0)
        g["ads"].add(s["ad_id"])
        g["routes"].add((ad.get("account_id") or "", ad.get("ad_account_id") or ""))
    rows = []
    total_by_currency: dict[str, float] = {}
    any_missing_currency = False
    for g in agg.values():
        routes = g.pop("routes")
        if provider == "fbtool" and len(routes) == 1 and level in ("ad", "adset", "campaign"):
            g["source_profile"], g["source_cabinet"] = next(iter(routes))
        t = {m: 0.0 for m in sem.RAW_MEASURES}
        for a in g.pop("ads"):
            for m in sem.RAW_MEASURES:
                t[m] += float((tracker.get(a) or {}).get(m) or 0)
        amounts = g.pop("amounts")
        missing_currency = g.pop("missing_currency")
        any_missing_currency |= missing_currency
        for code, amount in amounts.items():
            total_by_currency[code] = total_by_currency.get(code, 0.0) + amount
        currency = next(iter(amounts)) if not missing_currency and len(amounts) == 1 else None
        spend = amounts[currency] if currency else None
        comparable = currency is not None and currency == revenue_currency
        note = _spend_note(amounts, missing_currency)
        if not note and not comparable:
            note = (f"Расход в {currency}, доход Keitaro в {revenue_currency}."
                    if revenue_currency else "Валюта отчёта Keitaro не указана.")
        d = derive({**t, "sale_revenue": t["sale_revenue"] if comparable else None, "cost": spend})
        imp = g["impressions"]
        rows.append({**g, "spend": spend, "currency": currency, "revenue_currency": revenue_currency,
                     "spend_by_currency": {code: round(amount, 2) for code, amount in sorted(amounts.items())},
                     "currency_note": note,
                     "cpm": round(spend / imp * 1000, 2) if spend is not None and imp else None,
                     "ctr": round(g["link_clicks"] / imp * 100, 2) if imp else None,
                     "cpc": round(spend / g["link_clicks"], 3) if spend is not None and g["link_clicks"] else None,
                     "tracker_clicks": int(t["clicks"]), "tracker_uniques": int(t["campaign_unique_clicks"]),
                     "click_loss": round((1 - t["campaign_unique_clicks"] / g["link_clicks"]) * 100, 1)
                     if g["link_clicks"] >= 50 else None,
                     "conversions": int(t["conversions"]), "sales": int(t["sales"]),
                     "sale_revenue": round(t["sale_revenue"], 2), "profit": d["profit"] if comparable else None,
                     "roi": d["roi"] if comparable else None,
                     "cpa": d["cpa"], "cps": d["cps"], "cr": d["cr"]})
    rows.sort(key=lambda r: (r["currency"] is None, r["currency"] or "", -(r["spend"] or 0)))
    total_spend = None
    if not any_missing_currency and len(total_by_currency) <= 1:
        total_spend = round(next(iter(total_by_currency.values()), 0.0), 2)
    return {"period": {"from": str(f), "to": str(to), "label": sem.range_label(f, to)}, "level": level,
            "rows": rows[:limit], "count": len(rows), "total_spend": total_spend, "currencies": sorted(total_by_currency),
            "spend_by_currency": {code: round(amount, 2) for code, amount in sorted(total_by_currency.items())},
            "revenue_currency": revenue_currency, "currency_note": _spend_note(total_by_currency, any_missing_currency),
            "synced_at": db.get_setting("bulka_stats_synced_at:" + external_id if provider == "bulka"
                                        else "fb_stats_synced_at", ""),
            "quota": None if provider == "bulka" else quota(),
            "notes": ["ROI рассчитан по расходу на рекламу."]}


def account_overview() -> dict:
    accs = providers.fbtool_accounts(db.q(
        "SELECT id, name, status, prev_status, updated_at FROM fb_accounts ORDER BY status='1' DESC, name"))
    issues = db.q("SELECT account_id, ad_id, name, effective_status, adset_name, campaign_name, ad_account_name, buyer_tag "
                  "FROM fb_ads WHERE effective_status IN ('DISAPPROVED','WITH_ISSUES','PENDING_REVIEW') "
                  "ORDER BY updated_at DESC, ad_id")
    issues = [{k: v for k, v in row.items() if k != "account_id"}
              for row in providers.fbtool_accounts(issues, key="account_id")]
    return {"accounts": [{**a, "active": a["status"] == "1",
                          "status_label": "работает" if a["status"] == "1" else _status_label(a["status"])}
                         for a in accs],
            "active": sum(1 for a in accs if a["status"] == "1"), "total": len(accs),
            "ad_issues": issues, "synced_at": db.get_setting("fb_accounts_synced_at", ""), "quota": quota()}


def _status_label(s: str) -> str:
    s = s or ""
    if s.lower().startswith("checkpoint"):
        return "чекпоинт"
    if "log in to www.facebook.com" in s:
        return "нужен вход в FB"
    if "session has been invalidated" in s or "access token" in s.lower():
        return "сессия слетела"
    return s[:60] or "неизвестно"


def status_label(s: str) -> str:
    return "работает" if s == "1" else _status_label(s)

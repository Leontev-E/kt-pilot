"""The Mini App's Facebook screen: what can be launched, launching it, and watching what was launched.

Launching spends money, so it goes the way every other change in this app goes - a person sees the whole plan and
presses the button. Stream configuration does not restrict preparation or launching.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import secrets
import time
from collections import Counter
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, StrictBool

from . import access, autopilot, bridge, cabinets, db, keitaro, launcher, launches, rule_presets, scheduler, writes
from .api import Who, who
from .telegram import esc

router = APIRouter(prefix="/api/fb")
MEDIA_TYPES = {"video/mp4", "video/quicktime", "image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_MEDIA = 50 * 1024 * 1024
_ad_names: dict[str, tuple[float, dict]] = {}
_daily_budget_rows: dict[str, tuple[float, list[dict]]] = {}
PLAN_TTL_SECONDS = 20 * 60


def _on() -> None:
    if not bridge.enabled():
        raise HTTPException(404, "FBTool-мост не подключён")


def _can_launch(w: Who) -> None:
    # owner, 2026-10-16: launching is open to everyone in the bot who works (баер, тимлид, овнер), each from their
    # own cabinets (`cabinets`); a viewer only watches
    w.scope = access.scope_for(w.user["tg_id"])
    if not w.scope.can_write:
        raise HTTPException(403, "Запускать рекламу могут баер, тимлид и овнер")
    if not writes.allowed():
        raise HTTPException(409, "Включён режим «только чтение»")


def _cabinet_access(w: Who, account: str, ad_accounts: list[str]) -> None:
    _can_launch(w)
    for ad in ad_accounts:
        why = cabinets.may_launch(w.scope, account, ad)
        if why:
            raise HTTPException(403, why)


async def _campaign_access(w: Who, campaign_id: int) -> dict:
    campaign = await keitaro.campaign(campaign_id)
    _can_launch(w)
    if not campaign:
        raise HTTPException(404, "Кампания не найдена")
    if not w.scope.all and not w.scope.allows_group(int(campaign.get("group_id") or 0)):
        raise HTTPException(403, "Эта кампания не в вашей группе")
    return campaign


async def _object_access(w: Who, account: str, ids: list[str], kind: str = "adset",
                         ad_account: str = "") -> None:
    """Resolve every object into its cabinet before any member of a batch is changed."""
    if not account or not ids:
        raise HTTPException(400, "Нужны аккаунт FBTool и объекты")
    try:
        rows = (await bridge.stats(account)).get("rows") or []
    except bridge.BridgeError as e:
        raise _err(e) from None
    _can_launch(w)
    fields = {"adset": ("adset_id",), "any": ("id", "ad_id", "adset_id", "campaign_id")}[kind]
    resolved: dict[str, set[str]] = {}
    for row in rows:
        cabinet = str(row.get("ad_account_id") or row.get("ad_account") or "").removeprefix("act_")
        if not cabinet:
            continue
        for field in fields:
            if row.get(field):
                resolved.setdefault(str(row[field]), set()).add(cabinet)
    for object_id in ids:
        candidates = resolved.get(str(object_id), set())
        if not candidates:
            raise HTTPException(404, "Объект Facebook не найден. Обновите данные и повторите")
        if len(candidates) != 1:
            raise HTTPException(409, "Не удалось однозначно определить кабинет объекта")
        cabinet = next(iter(candidates))
        if ad_account and cabinet != str(ad_account).removeprefix("act_"):
            raise HTTPException(403, "Объект не принадлежит выбранному кабинету")
        why = cabinets.may_launch(w.scope, account, cabinet)
        if why:
            raise HTTPException(403, why)


def _request_hash(body: dict) -> str:
    request = {k: v for k, v in body.items() if k not in ("preview", "plan_id")}
    try:
        encoded = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise HTTPException(400, "Некорректные параметры запуска") from None
    return hashlib.sha256(encoded.encode()).hexdigest()


def _err(e: Exception) -> HTTPException:
    if isinstance(e, bridge.NeedSession):
        return HTTPException(409, str(e))
    return HTTPException(502, str(e))


# ---------------------------------------------------------------- what we can launch into

@router.get("/state")
async def state(w: Who = Depends(who)):
    """Whether the bridge is alive, whose session it holds and how many uploads are left."""
    _on()
    try:
        st = await bridge.state()
    except bridge.BridgeError as e:
        return {"ok": False, "reason": str(e), "need_session": isinstance(e, bridge.NeedSession)}
    return {**st, "can_launch": bool(w.scope.can_write), "is_owner": bool(w.scope.all),
            "write_enabled": db.setting_bool("write_enabled")}


@router.get("/accounts")
async def accounts(all: bool = False, w: Who = Depends(who)):
    """With `all`: every FBTool account of the session, to pick one's own cabinets from."""
    _on()
    try:
        return {"accounts": await bridge.accounts(everything=all)}
    except bridge.BridgeError as e:
        raise _err(e) from None


# ---------------------------------------------------------------- whose cabinets

@router.get("/cabinets")
async def my_cabinets(w: Who = Depends(who)):
    from . import providers
    return {"mine": providers.fbtool_accounts(cabinets.mine(w.user["tg_id"]), "account"),
            "all": providers.fbtool_accounts(cabinets.everyone(), "account") if w.scope.all else None}


@router.post("/cabinets/add")
async def add_cabinet(body: dict, w: Who = Depends(who)):
    """Take an ad account of the FBTool login as one's own: launches go into it, and only its owner (or the owner of
    the bot) may use it."""
    _on()
    _can_launch(w)
    account, ad = str(body.get("account") or ""), str(body.get("ad_account") or "")
    if not account.isdigit() or not ad.isdigit():
        raise HTTPException(400, "Нужны аккаунт FBTool и кабинет")
    try:
        known = {str(r.get("id")): r for r in await bridge.ad_accounts(account)}
    except bridge.BridgeError as e:
        raise _err(e) from None
    if ad not in known:
        raise HTTPException(404, f"В этом аккаунте FBTool нет кабинета {ad}")
    try:
        row = cabinets.claim(w.user["tg_id"], account, ad, str(body.get("name") or known[ad].get("name") or ""),
                             str(body.get("account_name") or ""))
    except cabinets.CabinetError as e:
        raise HTTPException(409, str(e)) from None
    try:
        await cabinets.sync()
    except bridge.BridgeError as e:
        raise _err(e) from None
    from . import bot, notifications
    who_ = access.display_name(w.user)
    await notifications.send([w.user['tg_id']],
                             f"🗂 {esc(who_)} - новый кабинет для заливов: {esc(row.get('name') or ad)} ({ad}), "
                             f"аккаунт FBTool {esc(row.get('account_name') or account)}.")
    return {"cabinet": row, "mine": cabinets.mine(w.user["tg_id"])}


@router.post("/cabinets/remove")
async def remove_cabinet(body: dict, w: Who = Depends(who)):
    from . import providers
    account = str(body.get("account") or "")
    try:
        with db.transaction():
            _can_launch(w)
            if providers.bulka_external_id(account):
                raise HTTPException(409, "Этот кабинет закреплён через Булку")
            cabinets.release(w.scope, account, str(body.get("ad_account") or ""))
    except cabinets.CabinetError as e:
        raise HTTPException(403, str(e)) from None
    try:
        await cabinets.sync()
    except bridge.BridgeError:
        pass                     # narrowing can wait for the next sync; the cabinet is no longer anyone's here
    return {"mine": providers.fbtool_accounts(cabinets.mine(w.user["tg_id"]), "account")}



class DailyLimitSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_from_fbtool: StrictBool


class DailyLimitRefresh(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str | None = None


def _daily_limit_cabinets(w: Who, account: str | None = None) -> dict[str, list[dict]]:
    from . import providers
    w.scope = access.scope_for(w.user["tg_id"])
    if not w.scope.can_write:
        raise HTTPException(403, "Нет доступа к дневным лимитам кабинетов")
    if w.scope.all:
        rows = db.q("SELECT account,ad_account,name FROM fb_cabinets ORDER BY account,ad_account")
    else:
        rows = db.q("SELECT account,ad_account,name FROM fb_cabinets WHERE user_id=? ORDER BY account,ad_account",
                    (w.scope.user_id,))
    targets = {}
    for row in providers.fbtool_accounts(rows, "account"):
        targets.setdefault(row["account"], []).append(row)
    if account is not None:
        if account not in targets:
            raise HTTPException(403, "Нет доступа к кабинетам этого профиля FBTool")
        return {account: targets[account]}
    return targets


def _daily_limit_cache(account: str) -> dict[str, dict]:
    return {row["ad_account_id"]: row for row in db.q(
        "SELECT * FROM fb_ad_account_limits WHERE fb_profile=?", (account,))}


def _daily_limit(row: dict, now: float, auto: bool, planned: Decimal | None = None) -> dict:
    status = row.get("dsl_status") or "unknown"
    stale = scheduler.daily_limit_is_stale(row, now)
    if status == "error":
        freshness = "error"
    elif status == "unknown":
        freshness = "unknown"
    else:
        freshness = "stale" if stale else "fresh"
    return {"daily_spend_limit": row.get("daily_spend_limit") if status == "known" else None,
            "daily_spend_remaining": row.get("daily_spend_remaining"), "spend_cap": row.get("spend_cap"),
            "currency": row.get("currency"), "dsl_status": status, "synced_at": row.get("source_synced_at"),
            "stale": stale, "freshness": freshness, "source_error": row.get("source_error"),
            "planned_queue_budget": format(planned, "f") if planned is not None else None,
            "auto_from_fbtool": auto}


def _daily_limits_response(targets: dict[str, list[dict]], errors: dict[str, str] | None = None) -> dict:
    auto, now = db.setting_bool("fb_dsl_auto_sync"), time.time()
    items, profiles = [], []
    for account, cabinets_in in targets.items():
        cached = _daily_limit_cache(account)
        ids = {row["ad_account"] for row in cabinets_in}
        planned = _planned_daily_budgets(account, ids, cached, _cached_daily_budget_rows(account) or [])
        limits = [{"account": account, "ad_account_id": row["ad_account"], "name": row["name"] or "",
                   **_daily_limit(cached.get(row["ad_account"], {}), now, auto, planned.get(row["ad_account"]))}
                  for row in cabinets_in]
        items.extend(limits)
        synced = [row["synced_at"] for row in limits if row["synced_at"] is not None]
        stale = any(row["stale"] for row in limits)
        source_error = next((row["source_error"] for row in limits if row["source_error"]), None)
        error = (errors or {}).get(account) or source_error
        freshness = (("stale" if stale else "fresh") if synced else ("error" if error else "unknown"))
        profiles.append({"account": account, "synced_at": min(synced) if synced else None,
                         "stale": stale, "freshness": freshness, "error": error})
    return {"ok": not errors, "auto_from_fbtool": auto, "items": items, "profiles": profiles,
            "stale_after_seconds": scheduler.DAILY_LIMIT_STALE_SECONDS}


@router.get("/daily-limits")
async def daily_limits(account: str | None = None, w: Who = Depends(who)):
    return _daily_limits_response(_daily_limit_cabinets(w, account))


@router.post("/daily-limits/settings")
async def daily_limit_settings(body: DailyLimitSettings, w: Who = Depends(who)):
    targets = _daily_limit_cabinets(w)
    if not w.scope.can_approve and not targets:
        raise HTTPException(403, "Сначала добавьте свой рекламный кабинет")
    with db.transaction():
        db.set_setting("fb_dsl_auto_sync", "1" if body.auto_from_fbtool else "0")
        db.audit(w.scope.user_id, "fb_daily_limit_settings", {"auto_from_fbtool": body.auto_from_fbtool})
    return {"ok": True, "auto_from_fbtool": body.auto_from_fbtool}


@router.post("/daily-limits/refresh")
async def refresh_daily_limits(body: DailyLimitRefresh | None = None, account: str | None = None,
                               w: Who = Depends(who)):
    if body is not None and body.account is not None:
        if account is not None and account != body.account:
            raise HTTPException(400, "Укажите один профиль FBTool")
        account = body.account
    targets = _daily_limit_cabinets(w, account)
    if not targets:
        raise HTTPException(403, "Нет доступных кабинетов для обновления")
    errors = await scheduler.sync_daily_limits(
        {profile: {row["ad_account"] for row in rows} for profile, rows in targets.items()}, manual=True)
    current = {profile: rows for profile, rows in _daily_limit_cabinets(w, account).items() if profile in targets}
    return _daily_limits_response(current, {profile: error for profile, error in errors.items() if profile in current})


def _positive_budget(value) -> Decimal | None:
    amount = db.daily_limit_amount(value)
    return amount if amount else None


def _daily_campaign_budget(preset: dict, budget, adsets: int) -> Decimal | None:
    if str(preset.get("budget_type") or "").lower() != "daily":
        return None
    kind = str(preset.get("budget_object") or "").lower()
    amount = _positive_budget(budget)
    if amount is None and budget is None:
        low, high = (_positive_budget(preset.get(field)) for field in ("budget_from", "budget_to"))
        amount = low if low == high else None
    if amount is None or kind not in ("campaign", "adset") or not 1 <= adsets <= 10:
        return None
    return amount * (adsets if kind == "adset" else 1)


def _usd_campaign_cents(value, adsets: int) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,2})?", value):
        raise HTTPException(422, "Укажите дневной бюджет кампании от $10 до $15 с точностью до цента.")
    cents = int(Decimal(value) * 100)
    if not 1000 <= cents <= 1500:
        raise HTTPException(422, "Дневной бюджет кампании должен быть от $10 до $15.")
    if cents % adsets:
        raise HTTPException(422, "Выберите сумму, которая делится поровну между адсетами без округления.")
    return cents


def _active_daily_budgets(account: str, ads: set[str], rows: list[dict], cached: dict) -> dict[str, dict[str, Decimal]]:
    campaigns = {}
    for row in rows:
        if not isinstance(row, dict) or str(row.get("account") or account) != account:
            continue
        ad = str(row.get("ad_account_id") or "").removeprefix("act_")
        campaign = str(row.get("campaign_id") or "")
        currency = cached.get(ad, {}).get("currency")
        if ad in ads and campaign and (not currency or row.get("currency") in (None, "", currency)):
            campaigns.setdefault((ad, campaign), []).append(row)
    totals: dict[str, dict[str, Decimal]] = {}
    for (ad, cid), group in campaigns.items():
        def active(row, key):
            return str(row.get(f"{key}_effective_status") or row.get(f"{key}_status") or "").upper() == "ACTIVE"

        if not all(active(row, "campaign") for row in group):
            continue
        if any(_positive_budget(row.get("campaign_lifetime_budget")) for row in group):
            continue
        cbo = {amount for row in group if (amount := _positive_budget(row.get("campaign_daily_budget"))) is not None}
        if cbo:
            if len(cbo) == 1:
                totals.setdefault(ad, {})[cid] = cbo.pop()
            continue
        children = {}
        for row in group:
            sid = row.get("adset_id")
            if sid:
                children.setdefault(sid, []).append(row)
        budgets = []
        for child in children.values():
            if not all(active(row, "adset") for row in child) or any(
                    _positive_budget(row.get("adset_lifetime_budget")) for row in child):
                continue
            abo = {amount for row in child if (amount := _positive_budget(row.get("adset_daily_budget"))) is not None}
            if len(abo) == 1:
                budgets.append(abo.pop())
        if budgets:
            totals.setdefault(ad, {})[cid] = sum(budgets)
    return totals


def _planned_daily_budgets(account: str, ads: set[str], cached: dict, rows: list[dict],
                           preview: dict[str, Decimal] | None = None) -> dict[str, Decimal]:
    active = _active_daily_budgets(account, ads, rows, cached)
    planned = {ad: sum(campaigns.values()) for ad, campaigns in active.items()}
    for row in db.q("""SELECT b.jobs,p.plan FROM fb_batches b LEFT JOIN fb_launch_plans p ON p.id=b.parent_plan_id
                        WHERE b.account=? AND b.status IN ('queued','running')""", (account,)):
        per_ad = (db.jload(row["plan"], {}) or {}).get("per_ad") or {}
        for job in db.jload(row["jobs"], []) or []:
            ad = job.get("ad_account")
            if ad not in ads or launches._stage(job) not in launches.OPEN:
                continue
            if set(map(str, job.get("campaign_ids") or ())).intersection(active.get(ad, {})):
                continue
            amount = _positive_budget((per_ad.get(ad) or {}).get("daily_budget_per_campaign"))
            if amount is None:
                spec = job.get("spec") or {}
                adsets = spec.get("adsets")
                if type(adsets) is int:
                    amount = _daily_campaign_budget(spec, spec.get("budget"), adsets)
            if amount is not None:
                planned[ad] = planned.get(ad, Decimal(0)) + amount
    for ad, amount in (preview or {}).items():
        planned[ad] = planned.get(ad, Decimal(0)) + amount
    return planned


def _remember_daily_budget_rows(account: str, response: dict) -> list[dict]:
    rows = response.get("rows")
    if not isinstance(rows, list):
        return []
    _daily_budget_rows[account] = (time.monotonic(), rows)
    return rows


def _cached_daily_budget_rows(account: str) -> list[dict] | None:
    hit = _daily_budget_rows.get(account)
    return hit[1] if hit and time.monotonic() - hit[0] < 60 else None


async def _read_daily_budget_rows(account: str) -> list[dict]:
    cached = _cached_daily_budget_rows(account)
    if cached is not None:
        return cached
    try:
        async with asyncio.timeout(8):
            return _remember_daily_budget_rows(account, await bridge.stats(account))
    except (bridge.BridgeError, TimeoutError):
        return []


@router.get("/ad-accounts")
async def ad_accounts(account: str, w: Who = Depends(who)):
    """Ad accounts of one FBTool account. Only the usable ones reach the upload wizard, and we say which."""
    _on()
    try:
        rows = await bridge.ad_accounts(account)
    except bridge.BridgeError as e:
        raise _err(e) from None
    # FBTool's ad account page has ids only; the statistics know the names of the ones that ever ran. Names change
    # rarely and the statistics take FBTool ~6 s, so they are kept for ten minutes
    hit = _ad_names.get(account)
    if hit and time.monotonic() - hit[0] < 600:
        names = hit[1]
    else:
        try:
            stats = await bridge.stats(account)
            names = {str(r.get("ad_account_id")): r.get("ad_account_name")
                     for r in stats["rows"] if r.get("ad_account_name")}
            _remember_daily_budget_rows(account, stats)
            _ad_names[account] = (time.monotonic(), names)
        except (bridge.BridgeError, KeyError, TypeError):
            names = {}
    w.scope = access.scope_for(w.user["tg_id"])
    taken = {r["ad_account"]: r for r in cabinets.everyone() if r["account"] == str(account)}
    eligible = {ad for ad, row in taken.items() if w.scope.can_write and (w.scope.all or row["user_id"] == w.scope.user_id)}
    cached = _daily_limit_cache(account) if eligible else {}
    planned = _planned_daily_budgets(account, eligible, cached, _cached_daily_budget_rows(account) or []) if eligible else {}
    auto, now = db.setting_bool("fb_dsl_auto_sync"), time.time()
    public_rows = []
    for source in rows:
        r = {k: v for k, v in source.items() if k not in {
            "daily_limit", "daily_spend_limit", "daily_spend_remaining", "spend_cap", "dsl_status", "currency"}}
        r.setdefault("name", names.get(str(r.get("id")), ""))
        ad = str(r.get("id"))
        t = taken.get(ad)
        r["owner_name"] = t["owner_name"] if t else ""
        r["mine"] = bool(t) and int(t["user_id"]) == int(w.user["tg_id"])
        r["taken"] = bool(t)
        if ad in eligible:
            r["daily_limit"] = _daily_limit(cached.get(ad, {}), now, auto, planned.get(ad))
        public_rows.append(r)
    return {"ad_accounts": public_rows, "usable": sum(1 for r in public_rows if r.get("usable"))}


@router.get("/presets")
async def presets(fresh: bool = False, w: Who = Depends(who)):
    """FBTool bundles: geo, age, budget and bid live there, not in the upload."""
    _on()
    try:
        return {"presets": await bridge.presets(fresh=True) if fresh else await bridge.presets()}
    except bridge.BridgeError as e:
        raise _err(e) from None


def _selected_ad_accounts(value: str) -> list[str]:
    selected = list(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))
    if not selected or len(selected) > launches.MAX_PLAN_CAMPAIGNS or any(not ad.isdigit() for ad in selected):
        raise HTTPException(400, "Выберите рекламные кабинеты")
    return selected


def _page_choices(data: dict, selected: list[str]) -> dict:
    """An internal response cannot broaden the caller's cabinet scope."""
    source = data.get("by_ad_account") or {}
    by_ad = {ad: [{"id": str(row["id"]), "name": str(row.get("name") or row["id"])}
                  for row in (source.get(ad) or [])
                  if isinstance(row, dict) and str(row.get("id") or "").isdigit()]
             for ad in selected}
    common = set.intersection(*(set(row["id"] for row in rows) for rows in by_ad.values()))
    pages = {row["id"]: row for row in by_ad[selected[0]] if row["id"] in common}
    return {"pages": sorted(pages.values(), key=lambda row: (row["name"].casefold(), row["id"])),
            "by_ad_account": by_ad}


@router.get("/pages")
async def pages(account: str, ad_accounts: str, preset: str, w: Who = Depends(who)):
    _on()
    selected = _selected_ad_accounts(ad_accounts)
    _cabinet_access(w, account, selected)
    if not preset.isdigit():
        raise HTTPException(400, "Выберите связку FBTool")
    try:
        return await _read_pages(account, preset, selected)
    except bridge.BridgeError as error:
        raise _err(error) from None


async def _read_pages(account: str, preset: str, selected: list[str]) -> dict:
    by_ad = {}
    # The bridge's read-only pages endpoint accepts at most 20 cabinets per request.
    for offset in range(0, len(selected), 20):
        part = selected[offset:offset + 20]
        rows = (await bridge.pages(account, preset, part)).get("by_ad_account") or {}
        by_ad.update({ad: rows.get(ad, []) for ad in part})
    return _page_choices({"by_ad_account": by_ad}, selected)


@router.get("/launch-rule-options")
async def launch_rule_options(campaign_id: int, account: str, ad_accounts: str, w: Who = Depends(who)):
    """Explain incompatibilities before media uploads, pixel creation or advertising writes."""
    selected = _selected_ad_accounts(ad_accounts)
    _cabinet_access(w, account, selected)
    campaign = await _campaign_access(w, campaign_id)
    rule_presets.record_context(campaign)
    default = rule_presets.select_default(w.user["tg_id"], campaign_id,
                                         {"geos": launcher.campaign_geo(campaign)["codes"]},
                                         include_incompatible=True)

    def eligibility(version_id):
        errors, warnings = [], []
        for ad in selected:
            try:
                policy = rule_presets.validate_launch(w.user["tg_id"], version_id, campaign, account, ad)
                warnings.extend(policy.get("warnings") or [])
            except rule_presets.PolicyError as error:
                errors.append(str(error))
        alternative = None
        if errors:
            try:
                alternative = rule_presets.launch_alternative(w.user["tg_id"], version_id, campaign, account, selected)
            except rule_presets.PolicyError:
                pass
        return {"launch_eligible": not errors, "launch_errors": list(dict.fromkeys(errors)),
                "launch_warnings": list(dict.fromkeys(warnings)), "launch_alternative": alternative}

    choices = []
    for preset in rule_presets.list_presets(w.user["tg_id"]):
        latest = preset.get("latest_version")
        if latest and not preset.get("archived_at"):
            choices.append({**preset, **eligibility(latest["id"])})
    return {"presets": choices,
            "rule_default": {**default, **eligibility(default["version_id"])} if default else None}


@router.get("/campaigns")
async def campaigns(w: Who = Depends(who)):
    """Keitaro campaigns this person may launch for, newest first."""
    names = await keitaro.group_names()
    out = []
    for c in await keitaro.campaigns() or []:
        gid = int(c.get("group_id") or 0)
        if not w.scope.all and not w.scope.allows_group(gid):
            continue
        if str(c.get("state")) != "active":
            continue
        out.append({"id": c.get("id"), "name": c.get("name"), "alias": c.get("alias"),
                    "group_id": gid, "group": names.get(gid, ""), "created_at": c.get("created_at")})
    out.sort(key=lambda c: str(c.get("created_at") or ""), reverse=True)
    return {"campaigns": out}


@router.get("/campaign/{campaign_id}")
async def campaign(campaign_id: int, pixel: str = "", buyer: str = "", fresh: bool = False, w: Who = Depends(who)):
    """The campaign link, geo, offers and URL parameters for the launch screen."""
    res = await launcher.prepare(campaign_id, buyer, pixel)
    if not w.scope.all and not w.scope.allows_group(int(res["campaign"].get("group_id") or 0)):
        raise HTTPException(403, "Эта кампания не в вашей группе")
    rule_presets.record_context(res['campaign'])
    default_rule = rule_presets.select_default(w.user['tg_id'], campaign_id,
                                               {'geos': (res.get('geo') or {}).get('codes') or []})
    res['rule_default'] = ({'version_id': default_rule['version_id'], 'name': default_rule['name'],
                            'number': default_rule['number']} if default_rule else None)
    # the FBTool bundle the launch will use unless the person picks another one
    res["preset"], res["preset_why"] = None, ""
    res['preset_ids'], res['preset_options'], res['preset_error'] = [], [], ''
    if bridge.enabled():
        try:
            presets = await bridge.presets(fresh=True) if fresh else await bridge.presets()
            options = eligible_presets(presets, res)
            if not options and not fresh:
                presets = await bridge.presets(fresh=True)
                options = eligible_presets(presets, res)
            res['preset_options'] = options
            res["preset_ids"] = [str(p["id"]) for p in options]
            pid, res["preset_why"] = choose_preset(presets, res)
            res["preset"] = next((p for p in presets if str(p["id"]) == pid), None)
        except bridge.BridgeError as error:
            res['preset_error'] = str(error)
    return res


# ---------------------------------------------------------------- launching

@router.get("/launch-plan/{plan_id}")
async def launch_plan(plan_id: str, w: Who = Depends(who)):
    saved = db.one("SELECT * FROM fb_launch_plans WHERE id=?", (plan_id,))
    if not saved or saved["user_id"] != w.user["tg_id"]:
        raise HTTPException(404, "План запуска не найден")
    if saved["status"] == "prepared" and saved["expires_at"] < time.time():
        saved["status"] = "expired"
    return launches.plan_progress(saved, db.jload(saved["plan"], {}))


@router.post("/media")
async def media(files: list[UploadFile] = File(...), w: Who = Depends(who)):
    """Creatives go to the bridge first and are referred to by path when launching."""
    _on()
    _can_launch(w)
    payload = []
    for f in files:
        if f.content_type not in MEDIA_TYPES:
            raise HTTPException(400, f"«{f.filename}»: такой формат не принимается")
        data = await f.read()
        if len(data) > MAX_MEDIA:
            raise HTTPException(400, f"«{f.filename}» больше 50 МБ")
        payload.append((f.filename or "creative", data, f.content_type))
    if not payload:
        raise HTTPException(400, "Не выбран ни один файл")
    try:
        rows = await bridge.add_media(payload)
        return {"files": [{**row, "id": launches.creative_id(row["path"])} for row in rows]}
    except bridge.BridgeError as e:
        raise _err(e) from None


def _launch_inputs(body: dict) -> tuple[str, list[str], int, list[dict]]:
    account = str(body.get("account") or "")
    raw_ads, raw_creatives = body.get("ad_accounts"), body.get("creatives")
    if not isinstance(raw_ads, list) or not isinstance(raw_creatives, list):
        raise HTTPException(400, "Выберите кабинеты и креативы")
    if max(len(raw_ads), len(raw_creatives)) > launches.MAX_PLAN_CAMPAIGNS:
        raise HTTPException(409, f"В одном плане не больше {launches.MAX_PLAN_CAMPAIGNS} кампаний")
    ad_accounts = list(dict.fromkeys(str(ad).removeprefix("act_") for ad in raw_ads))
    try:
        campaign_id = int(body.get("campaign_id") or 0)
        if body.get("budget") is not None and (not math.isfinite(float(body["budget"])) or float(body["budget"]) <= 0):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "Проверьте номер кампании и положительный бюджет") from None
    creatives = []
    for row in raw_creatives:
        item = row if isinstance(row, dict) else {"path": row if isinstance(row, str) else ""}
        path = str(item.get("path") or "")
        if not path:
            raise HTTPException(400, "Загрузите файлы выбранных креативов")
        creatives.append({"id": str(item.get("id") or item.get("creative_id") or launches.creative_id(path)), "path": path,
                          "name": str(item.get("name") or launches.creative_filename(path))})
    if not account.isdigit() or not ad_accounts or any(not ad.isdigit() for ad in ad_accounts) or campaign_id <= 0 or not creatives:
        raise HTTPException(400, "Нужны кабинет, кампания и хотя бы один креатив")
    if len({c["id"] for c in creatives}) != len(creatives):
        raise HTTPException(400, "У креативов должны быть разные идентификаторы")
    return account, ad_accounts, campaign_id, creatives


def _resolve_pairs(w: Who, account: str, ads: list[str], creatives: list[dict], body: dict):
    _cabinet_access(w, account, ads)
    manual = body.get("pairs")
    mode = body.get("mode") or "each"
    if manual is not None:
        if not isinstance(manual, list) or not manual:
            raise HTTPException(400, "Укажите хотя бы одну пару: кабинет и креатив")
        if len(manual) > launches.MAX_PLAN_CAMPAIGNS:
            raise HTTPException(409, f"В одном плане не больше {launches.MAX_PLAN_CAMPAIGNS} кампаний")
        creative_by_id = {c["id"]: c for c in creatives}
        resolved = []
        for entry in manual:
            if not isinstance(entry, dict):
                raise HTTPException(400, "Проверьте формат пар: кабинет и креатив")
            ad = str(entry.get("ad_account_id") or "").removeprefix("act_")
            creative_id = str(entry.get("creative_id") or "")
            if ad not in ads:
                raise HTTPException(403, "Кабинет из пары не входит в выбранный список")
            if creative_id not in creative_by_id:
                raise HTTPException(400, "Креатив из пары не входит в выбранный список")
            resolved.append((ad, creative_by_id[creative_id]))
        if len({(ad, c["id"]) for ad, c in resolved}) != len(resolved):
            raise HTTPException(400, "В списке есть повторяющиеся пары")
        return "pairs", resolved
    if mode not in ("each", "spread"):
        raise HTTPException(400, "Выберите режим распределения креативов")
    total = len(ads) * len(creatives) if mode == "each" else max(len(ads), len(creatives))
    if total > launches.MAX_PLAN_CAMPAIGNS:
        raise HTTPException(409, f"Получилось {total} кампаний. В одном плане не больше {launches.MAX_PLAN_CAMPAIGNS}")
    return mode, launches.pairs(ads, creatives, mode)


def _conflict(code: str, message: str, severity: str = "warning") -> dict:
    return {"code": code, "severity": severity, "message": message}


@router.post("/launch")
async def launch(body: dict, w: Who = Depends(who)):
    """Store the exact preview, then enqueue it once on confirmation."""
    _on()
    if body.get("preview") is True:
        try:
            request_hash = _request_hash(body)
            account, ad_accounts_in, campaign_id, creatives = _launch_inputs(body)
            plan = await build_plan(w, account, ad_accounts_in, campaign_id, body, creatives)
        except HTTPException as e:
            raise HTTPException(e.status_code, {"message": e.detail, "conflicts": [
                _conflict("preflight_rejected", str(e.detail), "error")]}) from None
        by_creative = {c["id"]: c for c in creatives}
        jobs = [{"ad_account": p["ad_account_id"], "creative": by_creative[p["creative_id"]], "pixel_pending": True,
                 "spec": {**plan["per_ad"][p["ad_account_id"]]["spec"], "link": p["link"], "url_tags": p["url_params"]},
                 **({"rule_version_id": plan["rule_version_id"],
                     "rule_policy": plan["per_ad"][p["ad_account_id"]].get("rule_policy")}
                    if "rule_version_id" in plan else {})} for p in plan["pairs"]]
        with db.transaction():
            db.exe("DELETE FROM fb_launch_plans WHERE expires_at<? AND batch_id IS NULL AND status='prepared'",
                   (time.time() - 86400,))
            db.exe("INSERT INTO fb_launch_plans(id,user_id,request_hash,plan,jobs,expires_at,created_at) "
                   "VALUES (?,?,?,?,?,?,?)", (plan["plan_id"], w.user["tg_id"], request_hash, db.jdump(plan),
                                             db.jdump(jobs), plan["expires_at"], db.now()))
        return plan

    _can_launch(w)
    saved = db.one("SELECT * FROM fb_launch_plans WHERE id=?", (str(body.get("plan_id") or ""),))
    if not saved:
        raise HTTPException(409, "Сначала проверьте план запуска. При необходимости обновите мини-апп")
    if saved["user_id"] != w.user["tg_id"]:
        raise HTTPException(403, "План запуска принадлежит другому пользователю")
    if saved["request_hash"] != _request_hash(body):
        raise HTTPException(409, "Параметры изменились после проверки. Проверьте план заново")
    plan = db.jload(saved["plan"], {})
    if saved.get("batch_id"):
        return _confirmed(saved, plan)
    if saved["expires_at"] < time.time():
        raise HTTPException(409, "План запуска устарел. Проверьте его заново")
    account, ad_accounts_in, campaign_id, creatives = _launch_inputs(body)
    _cabinet_access(w, account, ad_accounts_in)
    current = await _campaign_access(w, campaign_id)
    if launcher.campaign_link(current) != plan["link"]:
        raise HTTPException(409, "Ссылка кампании изменилась. Проверьте план заново")
    await require_preset(plan.get("preset") or "", current)
    _cabinet_access(w, account, ad_accounts_in)
    jobs = db.jload(saved["jobs"], [])
    for job in jobs:
        if job.get("rule_version_id") is not None:
            try:
                rule_presets.validate_launch(w.user["tg_id"], job["rule_version_id"], current, account, job["ad_account"])
            except rule_presets.PolicyError as e:
                raise HTTPException(e.status, str(e)) from None
    try:
        with db.transaction():
            saved = db.one("SELECT * FROM fb_launch_plans WHERE id=?", (saved["id"],))
            if saved.get("batch_id"):
                return _confirmed(saved, plan)
            if saved["status"] != "prepared" or saved["expires_at"] < time.time():
                raise HTTPException(409, "План больше нельзя подтвердить. Проверьте его заново")
            batch = launches.start(account, campaign_id, plan["campaign"].get("name") or "", jobs, w.user["tg_id"],
                                   saved["id"])
            db.exe("UPDATE fb_launch_plans SET status='queued',batch_id=? WHERE id=?", (batch["id"], saved["id"]))
            saved.update(status="queued", batch_id=batch["id"])
            remember_offer_preset(plan.get("offers") or [], plan.get("preset") or "", plan)
            db.audit(w.user["tg_id"], "fb_launch", {"campaign": campaign_id, "account": account, "batch": batch["id"],
                                                    "ad_accounts": ad_accounts_in, "creatives": [c["name"] for c in creatives]})
    except launches.LaunchError as e:
        raise HTTPException(409, str(e)) from None
    if batch.get("status") == "running":
        launches.dispatch(batch["id"])
    return _confirmed(saved, plan, batch)


def _confirmed(saved: dict, plan: dict, first: dict | None = None) -> dict:
    progress = launches.plan_progress(saved, plan)
    batch = first or progress["batch"]
    if not batch:
        raise HTTPException(409, "Этот план уже был отправлен. Проверьте историю запусков")
    return {"batch": batch, "plan": plan, "progress": progress}


def _preview_rules(w: Who, current: dict, account: str, ads: list[str], body: dict) -> tuple:
    # Policy validation refreshes local context; previews must not commit that refresh.
    with db.transaction(rollback=True):
        rule_presets.record_context(current)
        selected, explicit = body.get("rule_version_id"), "rule_version_id" in body
        if not explicit:
            default = rule_presets.select_default(w.user["tg_id"], int(current["id"]),
                                                  {"geos": launcher.campaign_geo(current)["codes"]},
                                                  include_incompatible=True)
            if default:
                selected, explicit = default["version_id"], True
        policies = {}
        if selected is not None:
            for ad in ads:
                try:
                    policies[ad] = rule_presets.validate_launch(w.user["tg_id"], selected, current, account, ad)
                except rule_presets.PolicyError as e:
                    raise HTTPException(e.status, str(e)) from None
    return selected, explicit, policies


async def build_plan(w: Who, account: str, ad_accounts_in: list[str], campaign_id: int, body: dict,
                     creatives: list[dict] | None = None, *, provider=None) -> dict:
    """Resolve pairs and limits locally before reading campaign and bridge metadata. Never ensure a pixel here."""
    if creatives is None:
        _, _, _, creatives = _launch_inputs(body)
    mode, resolved = _resolve_pairs(w, account, ad_accounts_in, creatives, body)
    ads = list(dict.fromkeys(ad for ad, _ in resolved))
    try:
        adsets = max(1, min(int(body.get("adsets") or 3), 10))
        budget = float(body["budget"]) if body.get("budget") is not None else None
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "Проверьте бюджет и число адсетов") from None
    per_campaign_budget = round(budget * adsets, 2) if budget is not None else None
    total_budget = round(per_campaign_budget * len(resolved), 2) if per_campaign_budget is not None else None
    if total_budget is not None and not math.isfinite(total_budget):
        raise HTTPException(400, "Бюджет слишком большой")
    start = str(body.get("start") or "now")
    page = str(body.get("page") or "")
    if start not in ("now", "tonight") or (page and not page.isdigit()):
        raise HTTPException(400, "Проверьте время старта и фан-страницу")
    try:
        for creative in {c["id"]: c for _, c in resolved}.values():
            launches.creative_spec({}, creative["name"])
    except launches.LaunchError as e:
        raise HTTPException(400, str(e)) from None
    current = await _campaign_access(w, campaign_id)
    selected, rule_selected, policies = _preview_rules(w, current, account, ads, body)
    explicit_preset = str(body.get("preset") or "")
    preset_info = await (provider.preset(explicit_preset) if provider else require_preset(explicit_preset, current)) if explicit_preset else None
    prepared = await launcher.prepare(campaign_id, str(body.get("buyer") or ""), str(body.get("pixel") or "") if provider else "")
    _cabinet_access(w, account, ad_accounts_in)
    if not w.scope.all and not w.scope.allows_group(int(prepared["campaign"].get("group_id") or 0)):
        raise HTTPException(403, "Эта кампания не в вашей группе")
    if preset_info is None:
        preset_info = await (provider.default_preset(prepared) if provider else _default_preset(prepared))
    preset = str(preset_info["id"])
    budget_type = str(preset_info.get("budget_type") or "").lower()
    budget_object = str(preset_info.get("budget_object") or "").lower()
    budget_currency = preset_info.get("currency") if provider else "USD"
    daily_per_campaign = _daily_campaign_budget(preset_info, body.get("budget"), adsets)
    campaign_budgets = await provider.campaign_budgets(preset_info, adsets, len(resolved)) if provider else None
    if campaign_budgets:
        total_budget = float(sum(Decimal(row["daily_budget_per_campaign"]) for row in campaign_budgets))
    elif budget_type == "lifetime":
        per_campaign_budget = total_budget = None
    elif daily_per_campaign is not None:
        per_campaign_budget = round(float(daily_per_campaign), 2)
        total_budget = round(per_campaign_budget * len(resolved), 2)
    if page:
        try:
            choices = await (provider.options(preset) if provider else _read_pages(account, preset, ads))
        except bridge.BridgeError as error:
            raise _err(error) from None
        if page not in {row["id"] for row in choices["pages"]}:
            raise HTTPException(409, "Фан-страница недоступна во всех выбранных кабинетах. Обновите список")
    plan_id = secrets.token_hex(16)
    cyclic = mode == "spread" and len(ads) != len(creatives)
    cyclic_note = ""
    if cyclic:
        cyclic_note = ("Креативы повторяются по кругу: кабинетов больше, чем креативов" if len(ads) > len(creatives)
                       else "Кабинеты повторяются по кругу: креативов больше, чем кабинетов")
    conflicts = []
    if cyclic:
        conflicts.append(_conflict("cyclic_reuse", cyclic_note))
    if budget_type == "lifetime":
        conflicts.append(_conflict("preset_budget_lifetime", "Бюджет связки на весь срок не входит в дневной расчёт"))
    elif total_budget is None:
        message = "Булка не сообщила точный бюджет связки" if provider else "FBTool не сообщает бюджет связки. Укажите бюджет вручную для расчёта"
        conflicts.append(_conflict("preset_budget_unknown", message))
    elif budget_object != "campaign" and not campaign_budgets:
        conflicts.append(_conflict("budget_estimate_abo", "Оценка для бюджета на адсет: бюджет умножен на число адсетов"))
    if prepared.get("url_params_dropped"):
        conflicts.append(_conflict("tracking_parameters_omitted", "Часть параметров ссылки не вошла в лимит Facebook"))
    for message in dict.fromkeys(msg for p in policies.values() for msg in p.get("warnings", [])):
        conflicts.append(_conflict("rule_warning", message))

    if daily_per_campaign is None and budget_type != "lifetime" and not campaign_budgets:
        source = "Булка не подтвердила" if provider else "FBTool не подтвердил"
        conflicts.append(_conflict("planned_daily_budget_unknown", source+" дневной бюджет новой очереди"))
    stats = await (provider.budget_rows() if provider else _read_daily_budget_rows(account))
    _cabinet_access(w, account, ad_accounts_in)
    cached = provider.limit_cache if provider else _daily_limit_cache(account)
    planned_preview = {}
    if campaign_budgets:
        for (ad, _), allocation in zip(resolved, campaign_budgets):
            planned_preview[ad] = planned_preview.get(ad, Decimal(0)) + Decimal(allocation["daily_budget_per_campaign"])
    elif daily_per_campaign is not None:
        planned_preview = {ad: daily_per_campaign * count for ad, count in Counter(ad for ad, _ in resolved).items()}
    planned = _planned_daily_budgets(account, set(ads), cached, stats, planned_preview) if stats is not None else {}
    if provider:
        mixed = [ad for ad in planned_preview if cached.get(ad, {}).get("currency") != budget_currency]
        for ad in mixed:
            planned.pop(ad, None)
        if mixed:
            conflicts.append(_conflict("queue_budget_currency", "Бюджет пресета и лимит кабинета в разных валютах. Сумма очереди с этим запуском неизвестна."))
    if stats is None:
        conflicts.append(_conflict("current_budgets_unknown", "Не удалось сверить дневные бюджеты действующих кампаний Булки"))
    auto, now = (False if provider else db.setting_bool("fb_dsl_auto_sync")), time.time()
    per_ad = {}
    for ad in ads:
        limit = _daily_limit(cached.get(ad, {}), now, auto, planned.get(ad))
        if limit["freshness"] in ("unknown", "error", "stale"):
            warning = {"unknown": ("daily_limit_unknown", "Дневной лимит неизвестен"),
                       "error": ("daily_limit_error", "Не удалось получить дневной лимит"),
                       "stale": ("daily_limit_stale", "Данные о дневном лимите устарели")}
            code, message = warning[limit["freshness"]]
            if not any(conflict["code"] == code for conflict in conflicts):
                conflicts.append(_conflict(code, message))
        spec = {"preset": preset, "account": account, "ad_accounts": [ad], "link": prepared["link"],
                "url_tags": prepared["url_params"], "body": str(body.get("text") or ""),
                "title": str(body.get("title") or ""), "description": str(body.get("description") or ""),
                "call_to_action": str(body.get("call_to_action") or "LEARN_MORE"),
                "ad_status": "ACTIVE" if body.get("start_active", True) else "PAUSED", "page_id": page,
                "pixel": "", "budget": budget, "adsets": adsets, "creo_per_cab": 1, "start": start,
                "note": str(body.get("note") or prepared["campaign"]["name"])[:120]}
        per_ad[ad] = {"pixel": "", "pixel_pending": True, "url_params": prepared["url_params"],
                      "url_params_dropped": prepared.get("url_params_dropped") or [], "spec": spec,
                      "daily_limit": limit,
                      "daily_budget_per_campaign": format(daily_per_campaign, "f") if daily_per_campaign is not None and not campaign_budgets else None,
                      **({"rule_policy": policies.get(ad)} if rule_selected else {})}
    names = {ad: ((cached.get(ad) or {}).get("name") if provider else None) or
                  (cabinets.owner_of(account, ad) or {}).get("name") or ad for ad in ads}
    pairs = []
    for slot, (ad, creative) in enumerate(resolved, 1):
        try:
            marker = launches.job_key(plan_id, ad, creative["id"], slot)[:12]
            spec = per_ad[ad]["spec"]
            tags = "&".join(p for p in spec["url_tags"].split("&") if p and p.split("=", 1)[0] != "ktl")
            spec = launches.creative_spec({**spec, "url_tags": "&".join(filter(None, (tags, f"ktl={marker}")))},
                                          creative["name"], prepared.get("creative_name_param") or "creative_id")
        except launches.LaunchError as e:
            raise HTTPException(400, str(e)) from None
        sep = "&" if "?" in spec["link"] else "?"
        pairs.append({"slot_index": slot, "ad_account": ad, "ad_account_id": ad, "ad_account_name": names[ad],
                      "creative": creative["name"], "creative_id": creative["id"],
                      "creative_filename": launches.creative_filename(creative["name"]), "pixel": "",
                      "pixel_pending": True, "url_params": spec["url_tags"], "link": spec["link"],
                      "tracking_url": spec["link"] + sep + spec["url_tags"],
                      "daily_limit": per_ad[ad]["daily_limit"],
                      "estimated_daily_budget": per_campaign_budget, "budget_currency": budget_currency,
                      **(campaign_budgets[slot - 1] if campaign_budgets else {})})
    return {**prepared, "plan_id": plan_id, "expires_at": time.time() + PLAN_TTL_SECONDS,
            "pixels": dict.fromkeys(ads, ""), "per_ad": per_ad, "preset": preset, "mode": mode,
            "preset_name": preset_info.get("name"), "preset_version": preset_info.get("version"),
            "budget_type": budget_type, "budget_object": budget_object,
            "pairs": pairs, "adsets": adsets, "spec": per_ad[ads[0]]["spec"],
            "structure": f"1 кампания · {adsets} адсета · по 1 объявлению",
            "total_campaigns": len(pairs), "chunk_size": launches.MAX_CAMPAIGNS, "budget_currency": budget_currency,
            "chunk_count": math.ceil(len(pairs) / launches.MAX_CAMPAIGNS), "estimated_total_budget": total_budget,
            "conflicts": conflicts, "cyclic_reuse": cyclic, "cyclic_note": cyclic_note,
            **({"campaign_budget_policy": 1} if campaign_budgets else {}),
            **({"rule_version_id": selected, "rule_policy": policies.get(ads[0])} if rule_selected else {})}


async def _default_preset(prepared: dict) -> dict:
    """The FBTool bundle for this geo when the person did not pick one: geo, age, budget and bid live there."""
    try:
        presets = await bridge.presets()
    except bridge.BridgeError as e:
        raise _err(e) from None
    choice, _ = choose_preset(presets, prepared)
    if choice:
        return next(preset for preset in presets if str(preset["id"]) == choice)
    raise HTTPException(409, "Не нашёл однозначную связку FBTool для этой кампании - выберите её в «Дополнительно»")


PRESET_BY_OFFER = "fb_preset_by_offer"     # setting: Keitaro offer id -> the FBTool bundle it was last launched with


def buyer_marker(name: str) -> str:
    markers = re.findall(r"\[([a-zA-Z0-9_-]{1,32})\]", str(name))
    return markers[-1].upper() if markers else ""


PRESET_GENERIC_WORDS = {
    'pilot', 'пилот', 'quiz', 'квиз', 'main', 'основная', 'campaign', 'кампания', 'fbtool',
    'copy', 'копия', 'test', 'тест', 'new', 'новый', 'lead', 'leads', 'leadbit', 'kma',
    'revshare', 'club', 'foods', 'clean', 'placements', 'бест', 'best',
}


def _preset_name(name: str) -> str:
    return ' '.join(re.findall(r'[a-zа-яё0-9]+', str(name or '').casefold()))


def _product_words(name: str) -> set[str]:
    name = re.sub(r'\[[^\]]*\]', ' ', str(name or ''))
    return set(re.findall(r'[a-zа-яё]{3,}', name.casefold())) - PRESET_GENERIC_WORDS


def _product_offers(offers: list[dict]) -> list[dict]:
    """Shared fallback/technical offers cannot identify a product, even when they have a saved preset."""
    return [o for o in offers if o.get('id') and not ('country' in o and not o.get('country'))
            and not re.search(r'замыкаш|заглуш|техническ|fallback|domonet|домонет', str(o.get('name') or '').casefold())]


def _matching_presets(presets: list[dict], prepared: dict) -> list[dict]:
    name = (prepared.get('campaign') or {}).get('name') or ''
    exact = [p for p in presets if _preset_name(p.get('name')) == _preset_name(name)] if name else []
    if exact:
        return exact
    words = _product_words(name)
    scores = [(len(words & _product_words(p.get('name'))), p) for p in presets]
    best = max((score for score, _ in scores), default=0)
    if best:
        return [p for score, p in scores if score == best]
    offer_words = set().union(*(_product_words(o.get('name')) for o in _product_offers(prepared.get('offers') or [])))
    scores = [(len(offer_words & _product_words(p.get('name'))), p) for p in presets]
    best = max((score for score, _ in scores), default=0)
    return [p for score, p in scores if score == best] if best else []


def eligible_presets(presets: list[dict], prepared: dict) -> list[dict]:
    campaign = prepared.get("campaign") or {}
    owner = buyer_marker(campaign.get("name") or "")
    codes = set((prepared.get("geo") or {}).get("codes") or [])
    available = [p for p in presets
            if (not p.get("objective") or p["objective"] == "OUTCOME_LEADS")
            and (not codes or (str(p.get("geo") or "").upper().split() or [""])[-1] in codes)
            and (not owner or not buyer_marker(p.get("name") or "") or buyer_marker(p["name"]) == owner)]
    # A named template belongs to that campaign/variant. Old manual selections and historical mistakes
    # must not remain eligible merely because their country is the same.
    return _matching_presets(available, prepared) or available


async def require_preset(preset_id: str, campaign: dict) -> dict:
    try:
        presets = await bridge.presets()
    except bridge.BridgeError as e:
        raise _err(e) from None
    prepared = {"campaign": campaign, "geo": launcher.campaign_geo(campaign)}
    found = next((p for p in eligible_presets(presets, prepared) if str(p["id"]) == str(preset_id)), None)
    if not found:
        raise HTTPException(409, "Связка FBTool не подходит выбранной кампании, продукту, баеру, гео или цели. Выберите связку этой кампании заново")
    return found


def _offer_key(prepared: dict | None, offer: str) -> str:
    prepared = prepared or {}
    owner = buyer_marker((prepared.get("campaign") or {}).get("name") or "")
    geo = ",".join(sorted((prepared.get("geo") or {}).get("codes") or []))
    return f"{owner}:{geo}:{offer}" if owner else offer


def choose_preset(presets: list[dict], prepared: dict) -> tuple[str, str]:
    """Exact campaign/variant first. History and offer memory may break a product-compatible tie only."""
    presets = _matching_presets(eligible_presets(presets, prepared), prepared)
    have = {str(p["id"]) for p in presets}
    exact = [p for p in presets if _preset_name(p.get('name')) == _preset_name((prepared.get('campaign') or {}).get('name'))]
    if len(exact) == 1:
        return str(exact[0]['id']), 'по точному названию кампании'
    cid = int((prepared.get("campaign") or {}).get("id") or 0)
    offers = [str(o['id']) for o in _product_offers(prepared.get('offers') or [])]
    last = last_campaign_preset(cid)
    if last in have:
        return last, "как в прошлом запуске этой кампании"
    by_offer = db.jload(db.get_setting(PRESET_BY_OFFER), {}) or {}
    found = {str(by_offer.get(_offer_key(prepared, o), by_offer.get(o, ""))) for o in offers} & have
    if len(found) == 1:
        return found.pop(), "как в прошлых запусках этого оффера"
    if len(presets) == 1:
        return str(presets[0]['id']), 'по продукту кампании и офферам'
    pid = pick_preset(presets, (prepared.get("geo") or {}).get("codes") or [],
                      (prepared.get("campaign") or {}).get("name") or "")
    return pid, "по гео и названию кампании" if pid else ""


def last_campaign_preset(campaign_id: int) -> str:
    """The bundle of this Keitaro campaign's latest launch that put at least one campaign up."""
    for b in db.q("SELECT jobs FROM fb_batches WHERE keitaro_campaign_id=? AND status IN ('done','partial') "
                  "ORDER BY created_at DESC LIMIT 5", (int(campaign_id),)):
        for j in db.jload(b["jobs"], []) or []:
            if j.get("status") == "done" and (j.get("spec") or {}).get("preset"):
                return str(j["spec"]["preset"])
    return ""


def remember_offer_preset(offers: list[dict], preset: str, prepared: dict | None = None) -> None:
    if not preset:
        return
    by_offer = db.jload(db.get_setting(PRESET_BY_OFFER), {}) or {}
    for o in _product_offers(offers or []):
        if o.get("id"):
            by_offer[_offer_key(prepared, str(o["id"]))] = str(preset)
    db.set_setting(PRESET_BY_OFFER, db.jdump(by_offer))


def pick_preset(presets: list[dict], codes: list[str], campaign_name: str) -> str:
    """A lead bundle for the campaign's geo whose name shares the product with the campaign («UZ // DemoOffer [BUYER1]»
    for «UZ // DemoOffer...»). Several UZ bundles sell different products, so the geo alone is not enough."""
    codes = {str(c).upper() for c in codes}
    scored = []
    presets = eligible_presets(presets, {"campaign": {"name": campaign_name}, "geo": {"codes": list(codes)}})
    owner = buyer_marker(campaign_name)
    owned = [p for p in presets if owner and buyer_marker(p.get("name") or "") == owner]
    for p in owned or presets:
        if p.get("objective") and p["objective"] != "OUTCOME_LEADS":
            continue
        if codes and (str(p.get("geo") or "").upper().split() or [""])[-1] not in codes:
            continue
        scored.append((len(_product_words(campaign_name) & _product_words(p.get("name"))), str(p["id"])))
    scored.sort(reverse=True)
    if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        return scored[0][1]
    return ""


@router.get("/batches")
async def batches(limit: int = 5, w: Who = Depends(who)):
    rows = launches.recent(max(1, min(limit, 20)), None if w.scope.all else w.user["tg_id"])
    parents = dict.fromkeys(b["parent_plan_id"] for b in rows if b["parent_plan_id"])
    return {"batches": rows, "plans": [p for parent in parents if (p := _parent_progress(parent, w)) is not None]}


@router.get("/batch/{batch_id}")
async def batch(batch_id: str, w: Who = Depends(who)):
    b = launches.public(launches.get(batch_id))
    if not b or (not w.scope.all and b["created_by"] != w.user["tg_id"]):
        raise HTTPException(404, "Запуск не найден")
    return {**b, "parent": _parent_progress(b["parent_plan_id"], w)}


def _parent_progress(plan_id: str | None, w: Who) -> dict | None:
    if plan_id:
        saved = db.one("SELECT * FROM fb_launch_plans WHERE id=?", (plan_id,))
        if saved and (w.scope.all or saved["user_id"] == w.user["tg_id"]):
            return launches.plan_progress(saved, db.jload(saved["plan"], {}))
    return None


# ---------------------------------------------------------------- watching

@router.get("/upload/{upload_id}")
async def upload(upload_id: str, w: Who = Depends(who)):
    _on()
    try:
        return await bridge.upload_info(upload_id)
    except bridge.BridgeError as e:
        raise _err(e) from None


@router.get("/stats")
async def stats(account: str, dates: str = "", ad_account: str = "all", level: str = "adset",
                w: Who = Depends(who)):
    _on()
    try:
        return await bridge.stats(account, dates=dates, ad_account=ad_account, level=level)
    except bridge.BridgeError as e:
        raise _err(e) from None


@router.get("/journal")
async def journal(limit: int = 40, op: str = "", w: Who = Depends(who)):
    _on()
    try:
        return {"actions": await bridge.journal(limit, op)}
    except bridge.BridgeError as e:
        raise _err(e) from None


# ---------------------------------------------------------------- changing what is running

@router.post("/status")
async def set_status(body: dict, w: Who = Depends(who)):
    from . import bulka_autopilot, bulka_pilot_operations, providers
    account=str(body.get("account") or "");external=providers.bulka_external_id(account)
    if not external:_on()
    _can_launch(w)
    ids = [str(i) for i in (body.get("ids") or []) if i]
    action = str(body.get("action") or "")
    if not ids or action not in ("start", "stop"):
        raise HTTPException(400, "Нужны объекты и действие start или stop")
    if external:
        alias=providers.bulka_account_id(external);cabinet=str(body.get('ad_account') or '').removeprefix('act_')
        _cabinet_access(w,alias,[cabinet])
        request_id=body.get("request_id")
        if not isinstance(request_id,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,70}",request_id):
            raise HTTPException(422,"Укажите постоянный request_id для подтверждённого изменения статуса.")
    else:
        await _object_access(w,account,ids,"any")
    try:
        async with autopilot._lock:
            if action == 'start':
                from . import profit_hold
                reason = profit_hold.start_block_reason(str(body.get('account') or ''), ids)
                if reason:
                    raise HTTPException(409, reason)
            if external:
                scope=bulka_autopilot.Scope.resolve(alias,cabinet)
                def guard():
                    _cabinet_access(w,alias,[cabinet])
                    if action=='start':
                        from . import profit_hold
                        blocked=profit_hold.start_block_reason(alias,ids)
                        if blocked:raise HTTPException(409,blocked)
                result=await bulka_pilot_operations.member_status(scope,"user-status:"+str(w.user["tg_id"])+":"+request_id,
                    body.get("level","adsets"),ids,"PAUSED" if action=="stop" else "ACTIVE",guard)
                res={**result,"provider":"bulka","status":"applied","success":True}
            else:
                res = await bridge.set_status(account, ids, action, f"tg:{w.user['tg_id']}")
    except bridge.BridgeError as e:
        raise _err(e) from None
    db.audit(w.user["tg_id"], "fb_status", {"ids": ids, "action": action})
    # п. 21: a hand on a managed ad set is part of its history too
    from . import access
    for s in db.q(f"SELECT * FROM fb_adsets WHERE adset_id IN ({','.join('?' for _ in ids)})", tuple(ids)):
        autopilot.journal("manual", None, adset_id=s["adset_id"], adset_name=s["name"], campaign_id=s["campaign_id"],
                          proposed="остановить адсет" if action == "stop" else "включить адсет",
                          needs_confirmation=0, reply=access.display_name(w.user),
                          executed=("Статус подтверждён Булкой" if external else "сухой режим" if res.get("dry_run") else "команда отправлена в FBTool"))
    return res


@router.post("/budget")
async def set_budget(body: dict, w: Who = Depends(who)):
    from . import bulka_autopilot, bulka_pilot_operations, providers
    account=str(body.get("account") or "")
    external=providers.bulka_external_id(account)
    if external:
        alias=providers.bulka_account_id(external)
        cabinet=str(body.get("ad_account") or "").removeprefix("act_")
        _cabinet_access(w,alias,[cabinet])
        request_id=body.get("request_id")
        if not isinstance(request_id,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,70}",request_id):
            raise HTTPException(422,"Укажите постоянный request_id для подтверждённого изменения бюджета.")
        ids=body.get("ids")
        if not isinstance(ids,list) or not ids or not all(isinstance(v,str) for v in ids):
            raise HTTPException(422,"Укажите ID выбранных адсетов.")
        action=body.get("action") or "set"
        def guard():_cabinet_access(w,alias,[cabinet])
        try:
            scope=bulka_autopilot.Scope.resolve(alias,cabinet)
            result=await bulka_pilot_operations.member_budget(scope,"user-budget:"+str(w.user["tg_id"])+":"+request_id,
                ids,action,body.get("param"),guard)
        except bridge.BridgeError as e:
            raise _err(e) from None
        db.audit(w.user["tg_id"],"fb_budget",{"provider":"bulka","plan_id":result["plan_id"],"ids":ids,"action":action})
        return {**result,"provider":"bulka","status":"applied","success":True}
    _on()
    _can_launch(w)
    ids = [str(i) for i in (body.get("ids") or []) if i]
    if not ids:
        raise HTTPException(400, "Не выбрано ни одного адсета")
    await _object_access(w, str(body.get("account") or ""), ids, "adset", str(body.get("ad_account") or ""))
    try:
        param = float(body.get("param") or 0)
        if not math.isfinite(param) or param <= 0:
            raise ValueError
    except (TypeError, ValueError):
        raise HTTPException(400, "Укажите положительное изменение бюджета") from None
    try:
        res = await bridge.set_budget(str(body.get("account") or ""), str(body.get("ad_account") or ""), ids,
                                      str(body.get("action") or "set"), param,
                                      f"tg:{w.user['tg_id']}")
    except bridge.BridgeError as e:
        raise _err(e) from None
    db.audit(w.user["tg_id"], "fb_budget", {"ids": ids, "action": body.get("action"), "param": body.get("param")})
    return res


# ---------------------------------------------------------------- the autopilot (zaliv.md)

def _lead(w: Who) -> None:
    if not (w.scope.can_approve or w.scope.all):
        raise HTTPException(403, "Автопилотом управляет тимлид или овнер")


@router.get("/autopilot")
async def autopilot_view(w: Who = Depends(who)):
    result = autopilot.overview()
    if not w.scope.all:
        from . import rule_presets
        allowed = set()
        for row in db.q('SELECT * FROM fb_campaigns'):
            if w.scope.role == 'buyer':
                visible = rule_presets.can_manage(w.user['tg_id'],row['campaign_id'])
            else:
                context = rule_presets.campaign_context(row)
                visible = w.scope.allows_group(context.get('group_id'))
            if visible:
                allowed.add(row['campaign_id'])
        for key in ('campaigns','adsets','proposals','journal','checks','issues'):
            result[key] = [row for row in result.get(key,[]) if row.get('campaign_id') in allowed]
    return result


@router.post("/autopilot/manage")
async def autopilot_manage(body: dict, w: Who = Depends(who)):
    """Hand a running campaign to the autopilot, or take it back. Only campaigns handed over are ever touched."""
    _on()
    _lead(w)
    cid = str(body.get("campaign_id") or "")
    if not cid:
        raise HTTPException(400, "Не выбрана кампания")
    row = autopilot.manage(cid, str(body.get("account") or ""), str(body.get("ad_account") or ""),
                           str(body.get("name") or ""), int(body.get("keitaro_campaign_id") or 0) or None,
                           w.user["tg_id"], managed=bool(body.get("managed", True)))
    from . import access
    autopilot.journal("managed" if row.get("managed") else "unmanaged", None, campaign_id=cid,
                      campaign_name=row.get("name"), reply=access.display_name(w.user),
                      executed="взята в управление" if row.get("managed") else "снята с управления")
    return row


@router.post("/autopilot/duplication")
async def autopilot_duplication(body: dict, w: Who = Depends(who)):
    """п. 4: daily copies only after a person asks for them on this bundle."""
    _lead(w)
    return autopilot.set_duplication(str(body.get("campaign_id") or ""), bool(body.get("on")),
                                     int(body.get("copies_per_day") or 1), w.user["tg_id"])


@router.post("/autopilot/answer")
async def autopilot_answer(body: dict, w: Who = Depends(who)):
    """The same four answers as in Telegram, from the Mini App."""
    try:
        line = await autopilot.answer(str(body.get("id") or ""), str(body.get("op") or ""), w.user["tg_id"])
    except autopilot.AutopilotError as e:
        raise HTTPException(409, str(e)) from None
    from . import telegram
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (str(body.get("id")),)) or {}
    if p.get("chat_id") and p.get("message_id"):
        try:
            await telegram.edit(p["chat_id"], p["message_id"], autopilot._message(p, line))
        except telegram.TelegramError:
            pass
    return {"ok": True, "line": telegram.strip_tags(line)}


@router.post("/autopilot/check")
async def autopilot_check(w: Who = Depends(who)):
    _on()
    _lead(w)
    try:
        return await autopilot.check()
    except bridge.BridgeError as e:
        raise _err(e) from None


@router.post("/autopilot/copy-now")
async def autopilot_copy_now(body: dict, w: Who = Depends(who)):
    """Copies of every ad set that passes п. 14 today, paused until 00:00. Runs in the background, reports in Telegram."""
    _on()
    _lead(w)
    if not db.setting_bool("write_enabled"):
        raise HTTPException(409, "Включён режим «только чтение»")
    from . import bot
    bot.spawn(autopilot.copy_now_task(w.user["tg_id"], int(body.get("per_adset") or 1)))
    db.audit(w.user["tg_id"], "fb_copy_now", {"per_adset": body.get("per_adset") or 1})
    return {"ok": True}


@router.post("/autopilot/settings")
async def autopilot_settings(body: dict, w: Who = Depends(who)):
    """Owner only: switch the autopilot on or off and change the thresholds of the brief."""
    if not w.scope.all:
        raise HTTPException(403, "Только для овнера")
    if "on" in body:
        db.set_setting("fb_autopilot", "1" if body["on"] else "0")
    if "rules" in body:
        from . import rules
        clean = {}
        for k, v in (body.get("rules") or {}).items():
            if k == "auto_actions":
                clean[k] = [a for a in (v or []) if a in rules.ACTION_TITLES and a not in rules.NEVER_AUTO]
            elif k in rules.DEFAULTS:
                clean[k] = float(v)
        db.set_setting("fb_rules", db.jdump(clean))
    db.audit(w.user["tg_id"], "fb_autopilot_settings", body)
    return autopilot.overview()


@router.post("/copy")
async def copy(body: dict, w: Who = Depends(who)):
    _on()
    _can_launch(w)
    adset = str(body.get("adset_id") or "")
    if not adset:
        raise HTTPException(400, "Не выбран адсет")
    await _object_access(w, str(body.get("account") or ""), [adset])
    try:
        async with autopilot._lock:
            from . import profit_hold
            reason = profit_hold.start_block_reason(str(body.get('account') or ''), [adset])
            if reason:
                raise HTTPException(409, reason)
            res = await bridge.copy_adset(str(body.get("account") or ""), adset, int(body.get("count") or 1),
                                          f"tg:{w.user['tg_id']}")
    except bridge.BridgeError as e:
        raise _err(e) from None
    db.audit(w.user["tg_id"], "fb_copy", {"adset": adset, "count": body.get("count")})
    return res

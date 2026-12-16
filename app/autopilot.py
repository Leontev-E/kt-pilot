"""The FB autopilot: the brief in `zaliv.md`, run on a schedule against Facebook (through the FBTool bridge) and
Keitaro, with people answering its proposals in Telegram.

What it touches. Only campaigns launched through our launcher, or handed over in the Mini App. The same FBTool
accounts carry other people's campaigns, and nothing here ever looks at those.

What it decides alone (п. 4): the checks, restarting ad-set-level pauses at 00:00, starting copies made the day
before, choosing what to copy at 14:00, making the copies of a bundle whose duplication a person has switched on,
and the actions listed in the rules' `auto_actions` - since 2026-10-10 stopping and starting ad sets and ads and
pausing a campaign. Deleting is not automatic: it is asked at 23:00 in the exact format of п. 5 and done at 03:00
after «Да», as is any action taken out of `auto_actions`. Every check, proposal, answer and action lands in
`fb_journal` with the fields of п. 21.

What it tells people. The owner asked for fewer messages (2026-10-10): instead of a report per action, a digest every
`fb_digest_hours` (6) built from the journal. Only a failed action is sent at once, once per thing per digest period,
and proposals that still need an answer. Setting `fb_notify_mode` = «each» brings back a message per action.

The bridge's own DRY_RUN still applies: in a dry run an approved action is journalled as not sent, and the ad
set's stage is left where it was, so a dry run never pretends something happened.
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from . import bridge, bulka_autopilot as bulka_ap, db, keitaro, telegram, writes, profit_hold, policy, meta_graph, providers
from . import rules as R
from . import semantics as sem
from .tg_format import details_block, esc, header, human_error, kv_block, redact_text, section

HOLD_HOURS = 6            # «Подожди»: keep things as they are and stay quiet about this ad set for a while
LATER_MINUTES = 45        # «Проверь позже»: п. 5, re-check in 30-60 minutes
DECLINE_QUIET_HOURS = 12  # «Нет»: the same proposal does not come back for half a day unless the figures move
PROPOSAL_TTL_HOURS = 24
JOBS = {"midnight": (0, 0), "deletions": (3, 0), "copies": (14, 0), "review": (23, 0)}
DONE_QUIET_HOURS = 3      # a proposal just carried out is not raised again while the data catches up
SOON_CHECK_MINUTES = 10   # the next check when an ad set is close to a stop (rules.near_stop)
MAX_ACTION_ATTEMPTS = 3
RETRY_MINUTES = 15
DIGEST_HOURS = 6          # the digest instead of a message per action: slots from 00:00 МСК
DIGEST_DELAY_MIN = 10     # sent a little after the slot, so the 00:00 starts are in it
MIN_AD_PREFIX_LENGTH = 14
OPEN = ("pending",)
_lock = asyncio.Lock()
NL = chr(10)


class AutopilotError(Exception):
    pass


def enabled() -> bool:
    return db.setting_bool("fb_autopilot") and (bridge.enabled() or (bulka_ap.configured() and bool(db.one("SELECT 1 FROM fb_bulka_bindings LIMIT 1"))))


def cfg() -> dict:
    return {**R.DEFAULTS, **(db.jload(db.get_setting("fb_rules"), {}) or {})}


def rule_overrides() -> dict:
    """Per-Keitaro-campaign rule overrides, keyed by campaign id as a string. Setting `fb_rules_overrides`."""
    return db.jload(db.get_setting("fb_rules_overrides"), {}) or {}


def cfg_for(v: R.AdsetView, base: dict | None = None) -> dict:
    """Global rules with this campaign's overrides on top. UK Iceland (Keitaro 131) sells straight to a sale with no
    lead step, so it runs on its own thresholds ($1 stop without a sale, keep while cost per sale <= $3) - Keitaro
    counts each sale as a conversion, so `v.leads` already is the sale count and the brief's CPL logic fits it."""
    base = base if base is not None else cfg()
    ov = rule_overrides()
    if not ov:
        return policy.resolve(v, base)
    row = db.one("SELECT keitaro_campaign_id FROM fb_campaigns WHERE campaign_id=?", (getattr(v, "campaign_id", ""),))
    extra = ov.get(str((row or {}).get("keitaro_campaign_id") or "")) if row else None
    return policy.resolve(v, {**base, **extra} if extra else base)


def _check_every() -> int:
    every = int(db.get_setting("fb_check_every_min") or 30)
    return min(every, SOON_CHECK_MINUTES) if db.setting_bool("fb_check_soon") else every


def _now_msk() -> datetime:
    return datetime.now(sem.tz()).replace(tzinfo=None)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


# ---------------------------------------------------------------- what is ours

def manage(campaign_id: str, account: str, ad_account: str, name: str = "", keitaro_campaign_id: int | None = None,
           user_id: int | None = None, launch_id: int | None = None, managed: bool = True) -> dict:
    """Hand a campaign to the autopilot (or take it back). Nothing outside this table is ever touched."""
    now = _iso(_now_msk())
    db.exe("""INSERT INTO fb_campaigns(campaign_id, account, ad_account, name, keitaro_campaign_id, launch_id, managed,
              created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(campaign_id) DO UPDATE SET managed=excluded.managed,
              name=COALESCE(NULLIF(excluded.name,''), fb_campaigns.name),
              keitaro_campaign_id=COALESCE(excluded.keitaro_campaign_id, fb_campaigns.keitaro_campaign_id),
              updated_at=excluded.updated_at""",
           (str(campaign_id), str(account), str(ad_account), name, keitaro_campaign_id, launch_id,
            1 if managed else 0, user_id, now, now))
    return db.one("SELECT * FROM fb_campaigns WHERE campaign_id=?", (str(campaign_id),))


def set_duplication(campaign_id: str, on: bool, copies_per_day: int = 1, user_id: int | None = None,
                    why: str = "") -> dict:
    """п. 4: daily copies start only after a person asks for them on this bundle, and stop when they say so."""
    copies_per_day = max(1, min(int(copies_per_day or 1), 5))
    db.exe("UPDATE fb_campaigns SET dup_enabled=?, copies_per_day=?, updated_at=? WHERE campaign_id=?",
           (1 if on else 0, copies_per_day, _iso(_now_msk()), str(campaign_id)))
    row = db.one("SELECT * FROM fb_campaigns WHERE campaign_id=?", (str(campaign_id),))
    from . import access
    who = access.display_name(access.get_user(user_id) or {"tg_id": user_id}) if user_id else ""
    journal("duplication_on" if on else "duplication_off", campaign_id=campaign_id,
            campaign_name=(row or {}).get("name"), executed="дублирование " + ("включено" if on else "выключено"),
            reason=why or (f"копий в день: {copies_per_day}" if on else "по просьбе пользователя"), reply=who)
    return row or {}


AUTO_DUP = "автоматически: кампания в плюсе"


def auto_duplication(views: list[R.AdsetView], c: dict | None = None) -> list[str]:
    """Owner, 2026-10-16: a campaign with an ad set in profit (an approve, money made) gets its 14:00 copies without
    anyone switching them on - a profitable campaign had sat there with duplication off since its launch, because
    п. 4 left it to a person. Switched off by a person, it stays off; a campaign stopped by п. 18 is left alone."""
    base = c or cfg()
    camps = {x["campaign_id"]: x for x in managed_campaigns()}
    on = []
    for cid in sorted({v.campaign_id for v in views if R.in_profit(v) and not v.parent_blocked}):
        camp = camps.get(cid)
        if policy.mode(cid, 'copy') not in ('auto', 'confirm', 'notify', 'legacy'):
            continue
        binding = policy.binding(cid)
        if (not binding or binding['legacy']) and not base.get('auto_duplication'):
            continue
        if binding and not binding['legacy'] and not binding['config']['scaling']['enabled']:
            continue
        if not camp or camp.get("dup_enabled") or camp.get("stopped_reason"):
            continue
        last = db.one("SELECT event FROM fb_journal WHERE campaign_id=? AND event IN ('duplication_on','duplication_off') "
                      "ORDER BY id DESC LIMIT 1", (cid,))
        if (last or {}).get("event") == "duplication_off":
            continue
        set_duplication(cid, True, int(camp.get("copies_per_day") or 1), why=AUTO_DUP)
        on.append(cid)
    for v in views:
        if v.campaign_id in on:
            v.dup_enabled = True
    return on


def managed_campaigns() -> list[dict]:
    return db.q("SELECT * FROM fb_campaigns WHERE managed=1 ORDER BY created_at")


async def campaigns_in(account: str, ad_accounts: list[str]) -> dict[str, list[str]]:
    """Campaign ids per ad account right now - taken before a launch so the new one can be recognised after."""
    if providers.bulka_external_id(account):
        return {cab:sorted((await _read_live(account,cab))["campaigns"]) for cab in ad_accounts}
    res = await bridge.stats(account)
    out: dict[str, set] = {str(a): set() for a in ad_accounts}
    for r in res.get("rows", []):
        ad = str(r.get("ad_account_id") or "")
        if ad in out and r.get("campaign_id"):
            out[ad].add(str(r["campaign_id"]))
    return {k: sorted(v) for k, v in out.items()}


def record_launch(upload_id: str, account: str, ad_accounts: list[str], keitaro_campaign_id: int,
                  before: dict, user_id: int | None, dry_run: bool) -> int:
    return db.exe("""INSERT INTO fb_launches(upload_id, account, ad_accounts, keitaro_campaign_id, campaigns_before,
                     created_by, created_at, dry_run) VALUES (?,?,?,?,?,?,?,?)""",
                  (str(upload_id or ""), str(account), db.jdump(ad_accounts), int(keitaro_campaign_id or 0),
                   db.jdump(before), user_id, _iso(_now_msk()), 1 if dry_run else 0))


def _batch_job(upload_id: str):
    """The launch batch job that sent this upload, if one did: (batch, job)."""
    for b in db.q("SELECT * FROM fb_batches WHERE jobs LIKE ? ORDER BY created_at DESC LIMIT 5", (f'%"{upload_id}"%',)):
        jobs = db.jload(b["jobs"], [])
        for j in jobs:
            if str(j.get("upload_id")) == str(upload_id):
                b["jobs"] = jobs
                return b, j
    return None


RESOLVE_AFTER_MIN = 20     # a launch batch takes its own campaign within 15 minutes; this is only the fallback


async def resolve_launches() -> list[str]:
    """Resolve a successful upload only by its exact per-job URL tag and a live, previously unknown campaign."""
    from . import launches
    found = []
    now = _now_msk()
    pending = db.q("SELECT * FROM fb_launches WHERE resolved_at IS NULL AND dry_run=0 AND created_at > ? "
                   "AND created_at < ?", (_iso(now - timedelta(days=3)), _iso(now - timedelta(minutes=RESOLVE_AFTER_MIN))))
    for ln in pending:
        if providers.bulka_external_id(ln["account"]):
            continue  # Historical FB Tool upload receipts cannot authorize work on a Bulka profile.
        pair = _batch_job(ln["upload_id"])
        if not pair:
            continue                        # legacy upload without correlation is a manual recovery
        b, job = pair
        if job.get("status") in ("failed", "interrupted"):
            db.exe("UPDATE fb_launches SET resolved_at=?, campaigns='[]' WHERE id=?", (_iso(now), ln["id"]))
            continue
        if not launches.launch_marker(job.get("spec") or {}):
            job["note"] = "Нет метки конкретного залива - свяжите кампанию с автопилотом вручную"
            db.exe("UPDATE fb_batches SET jobs=? WHERE id=?", (db.jdump(b["jobs"]), b["id"]))
            continue
        try:
            info = await bridge.upload_info(ln["upload_id"])
        except bridge.BridgeError:
            continue
        if info.get("failed"):
            error = next((t.get("status") for t in info.get("tasks", []) if t.get("failed")), None)
            job.update(status="failed", error=error or "FBTool: залив завершился ошибкой")
            db.exe("UPDATE fb_batches SET jobs=? WHERE id=?", (db.jdump(b["jobs"]), b["id"]))
            db.exe("UPDATE fb_launches SET resolved_at=?, campaigns='[]' WHERE id=?", (_iso(now), ln["id"]))
            continue
        if not info.get("finished"):
            continue
        before = db.jload(ln["campaigns_before"], {})
        for ad in db.jload(ln["ad_accounts"], []):
            if str(ad) not in before:
                continue
            try:
                live = (await bridge.live(ln["account"], ad)).get("campaigns") or {}
                ids, note = await launches.correlated_campaigns(ln["account"], ad, job["spec"],
                                                               set(before[str(ad)]), live)
            except bridge.BridgeError:
                continue
            if ids:
                launches._take(b, job, ln["id"], ids, live)
                found += ids
            else:
                job["note"] = note
            db.exe("UPDATE fb_batches SET jobs=? WHERE id=?", (db.jdump(b["jobs"]), b["id"]))
    return found


# ---------------------------------------------------------------- the two systems, side by side

def _range(start: datetime | None) -> str:
    end = sem.today()
    first = (start.date() if start else end) - timedelta(days=1)
    return f"{first:%Y-%m-%d} - {end:%Y-%m-%d}"


async def collect() -> list[R.AdsetView]:
    """Every managed ad set with its lifetime figures: spend and statuses from Facebook, the rest from Keitaro."""
    from . import rule_presets
    try:
        rule_presets.refresh_context(list((await keitaro.campaign_map()).values()))
    except keitaro.KeitaroError:
        pass  # API assignment requires fresh context; transient read outage cannot change permissions.
    camps = managed_campaigns()
    if not camps:
        return []
    by_account: dict[str, list[dict]] = {}
    for c in camps:
        by_account.setdefault(c["account"], []).append(c)
    views: list[R.AdsetView] = []
    for account, cs in by_account.items():
        if providers.bulka_external_id(account):
            by_cabinet = {}
            for campaign in cs:
                by_cabinet.setdefault(str(campaign["ad_account"]),[]).append(campaign)
            for cabinet,cohort in by_cabinet.items():
                try:
                    scope=bulka_ap.Scope.resolve(account,cabinet)
                    observed,gaps=await _bulka_views(scope,cohort)
                    views.extend(observed)
                    _monitor(account,cabinet,not gaps,gaps)
                except (bulka_ap.Unavailable,keitaro.KeitaroError) as error:
                    _monitor(account,cabinet,False,str(error))
                    journal("collection_unavailable",campaign_id=cohort[0]["campaign_id"],
                            executed=f"Булка: нет подтверждённых наблюдений кабинета {cabinet}",error=str(error)[:250])
            continue
        ids = {c["campaign_id"] for c in cs}
        start = min((_parse(c["created_at"]) or _now_msk()) for c in cs)
        try:
            res = await bridge.stats(account, dates=_range(start))
            rows = [r for r in res.get("rows", []) if str(r.get("campaign_id")) in ids]
            covered = {str(r.get("ad_account_id")) for r in rows}
            for missing in {str(c["ad_account"]) for c in cs} - covered:
                _monitor(account,missing,False,"В статистике нет строк управляемых кампаний кабинета.")
                journal("collection_unavailable",executed=f"Профиль {account}, кабинет {missing}: нет строк управляемых кампаний")
            cs = [c for c in cs if str(c["ad_account"]) in covered]
            if not cs:
                continue
            tracker = await _tracker(cs, [str(r["id"]) for r in rows], start, strict=True)
        except (bridge.BridgeError, keitaro.KeitaroError) as error:
            for cab in {str(c['ad_account']) for c in cs}:
                _monitor(account,cab,False,str(error))
            journal('collection_unavailable', executed=f'Профиль {account}: статистика не получена',error=str(error)[:300])
            continue
        views += _views(rows, tracker, {c["campaign_id"]: c for c in cs}, await _live(account, cs))
    return views


async def _bulka_views(scope, campaigns, observation=None):
    start=min((_parse(c.get("created_at")) or _now_msk()) for c in campaigns)
    by_id={str(c["campaign_id"]):c for c in campaigns}
    all_rows,missing=observation if observation is not None else await bulka_ap.stats(scope,_range(start))
    owned_rows=[r for r in all_rows if r["campaign_id"] in by_id]
    rows=[r for r in owned_rows if r["adset_id"] not in missing]
    if not rows or any(row["currency"]!="USD" for row in rows):
        raise bulka_ap.Unavailable("Булка не подтвердила измеренные расходы в USD выбранных кампаний.")
    tracker=await _tracker(campaigns,[r["id"] for r in rows],start,strict=True)
    live=await bulka_ap.live(scope)
    for row in rows:
        for kind,identity in (("campaigns",row["campaign_id"]),("adsets",row["adset_id"]),("ads",row["id"])):
            current=live[kind].get(identity) or {}
            if (current.get("status") not in {"ACTIVE","PAUSED","DELETED","ARCHIVED"} or current.get("currency")!=row["currency"]
                    or (kind in {"ads","adsets"} and current.get("campaign_id")!=row["campaign_id"])
                    or (kind=="ads" and current.get("adset_id")!=row["adset_id"])):
                raise bulka_ap.Unavailable("Булка не подтвердила текущие переключатели всей выбранной иерархии.")
    missing_campaigns=set(by_id)-{r["campaign_id"] for r in rows}
    known=db.q("SELECT adset_id,campaign_id FROM fb_adsets WHERE account=? AND ad_account=?",(scope.alias,scope.cabinet))
    adset_campaigns={r["adset_id"]:r["campaign_id"] for r in known}
    adset_campaigns.update((r["adset_id"],r["campaign_id"]) for r in owned_rows)
    for identity, row in live["adsets"].items():
        parent=row.get("campaign_id")
        adset_campaigns[identity]=parent if bulka_ap.identifier(parent) and parent in live["campaigns"] else None
    missing_sets={identity for identity in missing if adset_campaigns.get(identity) in by_id}
    gaps=(f"Частичные наблюдения Булки: адсетов без измерений - {len(missing_sets)}, кампаний без строк - {len(missing_campaigns)}."
          if missing_campaigns or missing_sets else "")
    values=_views(rows,tracker,by_id,live,exact_spend=True)
    for v in values:
        v.bulka_scope=scope
        v.bulka_live=live
        v.effective=live["adsets"][v.adset_id].get("shown") or v.status
    scope.check()
    return values,gaps


def _monitor(account: str, ad_account: str, available: bool, error: str = '') -> None:
    key=f'fb_monitor:{account}:{ad_account}'
    old=db.jload(db.get_setting(key),{}) or {}
    value={**old,'available':available,'last_attempt_at':_iso(_now_msk()),'error':error[:300]}
    if available:value['last_success_at']=value['last_attempt_at']
    db.set_setting(key,db.jdump(value))


async def _read_live(account: str, ad_account: str) -> dict:
    """Delivery labels such as WITH_ISSUES do not reveal the configured switch."""
    if providers.bulka_external_id(account):
        return await bulka_ap.live(bulka_ap.Scope.resolve(account,ad_account))
    got=await bridge.live(account,ad_account)
    pending={str(oid) for kind in ('adsets','ads','campaigns') for oid,row in (got.get(kind) or {}).items()
             if str(oid).isdigit() and str(row.get('status') or '').upper() not in ('ACTIVE','PAUSED','DELETED','ARCHIVED')}
    if pending:
        try:
            async with meta_graph.profile(account) as graph:
                ids=sorted(pending)
                for offset in range(0,len(ids),50):
                    result=await graph.call('',ids=','.join(ids[offset:offset+50]),fields='id,status,effective_status')
                    for kind in ('adsets','ads','campaigns'):
                        for oid,row in (got.get(kind) or {}).items():
                            actual=result.get(str(oid)) or {}
                            if actual.get('id')==str(oid) and actual.get('status') in ('ACTIVE','PAUSED','DELETED','ARCHIVED'):
                                row.update(status=actual['status'],effective_status=actual.get('effective_status'),status_source='meta')
                                pending.discard(str(oid))
        except meta_graph.GraphError as error:
            got['status_error']=str(error)[:300]
        if pending:got.setdefault('status_error','Meta не подтвердила переключатели части объектов рекламы')
    return got


async def _live(account: str, camps: list[dict]) -> dict:
    """Statuses from the FBTool console, which reads Facebook as it is. The statistics give the money and the
    counts, but their statuses lag by tens of minutes: an ad set paused at 16:50 still read ACTIVE at 17:05."""
    out: dict[str, dict] = {"adsets": {}, "ads": {}, "campaigns": {}}
    profile_error=''
    for ad in sorted({str(c["ad_account"]) for c in camps if c.get("ad_account")}):
        if profile_error:
            _monitor(account,ad,False,profile_error)
            continue
        try:
            got = await _read_live(account, ad)
        except bridge.BridgeError as e:
            _monitor(account,ad,False,str(e))
            if isinstance(e,bridge.NeedSession) or str(e).startswith((
                    f'Meta не подтверждает пользователя аккаунта FBTool #{account}.',
                    f'Meta требует повторный вход для аккаунта FBTool #{account}.')):
                profile_error=str(e)
            journal("live_unavailable", None, executed="статусы из консоли не получены, взяты из статистики",
                    error=str(e)[:200])
            continue
        _monitor(account,ad,not bool(got.get('status_error')),got.get('status_error') or '')
        for kind in out:
            out[kind].update(got.get(kind) or {})
    _remember_parents(out.get("campaigns") or {})
    return out


def _remember_parents(campaigns: dict) -> None:
    """Keep the last observed parent switch for the synchronous overview; this does not change Facebook."""
    known = db.jload(db.get_setting("fb_parent_status"), {}) or {}
    for cid, row in campaigns.items():
        if (row or {}).get("status"):
            known[str(cid)] = {"status": str(row["status"]).upper(), "at": _iso(_now_msk())}
    db.set_setting("fb_parent_status", db.jdump(known))


async def _parent_block_reason(v: R.AdsetView, live: dict | None = None, *, starting: bool = True) -> str:
    """Recheck the parent before enabling a child; a paused campaign belongs to its operator."""
    pending=_native_pending_reason(v)
    if pending:return pending
    planned=db.one('SELECT * FROM fb_adsets WHERE adset_id=?',(v.adset_id,)) or {}
    at=_parse(planned.get('launch_at'))
    if starting and planned.get('launch_at') and (at is None or at>_now_msk()):
        return f"Запуск адсета запланирован на {planned['launch_at']} МСК; раннее включение заблокировано"
    if starting and planned.get('is_copy') and planned.get('launch_at'):
        blocked=policy.direct_error(v.campaign_id,'copy',confirmed=policy.copy_approved(planned)) or policy.copy_start_error(planned)
        if blocked:return blocked
    cap=cfg_for(v)
    if starting and cap.get('keep_profitable_over_cpl',True) is False and (cap.get('_rule_modes') or {}).get('stop_cpl')!='off':
        try:
            if providers.bulka_external_id(v.account):
                if getattr(v,"bulka_scope",None) and live is getattr(v,"bulka_live",None) and live is not None:
                    current=getattr(v,"pristine_source",v)
                else:
                    campaign=db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND account=? AND ad_account=? AND managed=1 AND deleted_at IS NULL",
                                    (v.campaign_id,v.account,v.ad_account))
                    if not campaign:return "Нет действующей привязки управляемой кампании."
                    values,_=await _bulka_views(bulka_ap.Scope.resolve(v.account,v.ad_account),[campaign])
                    current=next((x for x in values if x.adset_id==v.adset_id),None)
                    if current is None:return "Нет свежего расхода выбранного адсета."
            else:
                current=await profit_hold.fresh(v,{})
        except (bridge.BridgeError,keitaro.KeitaroError,ValueError) as error:
            return f'Не удалось подтвердить общий CPL перед включением: {error}'
        if R.strict_cpl_exceeded(current,cfg_for(current)):
            return f"Общий CPL ${current.cpl} выше ${cap['max_cpl']:.2f}; включение заблокировано строгим пределом"
    live = live if live is not None else await _read_live(v.account, v.ad_account)
    _remember_parents(live.get("campaigns") or {})
    parent = (live.get("campaigns") or {}).get(v.campaign_id) or {}
    if parent.get("status"):
        v.campaign_status = str(parent["status"]).upper()
    child = (live.get("adsets") or {}).get(v.adset_id) or {}
    if not parent and not child:
        return f"Кампания {v.campaign_id} и адсет {v.adset_id} отсутствуют в актуальной консоли - запуск отложен"
    if child.get("status"):
        v.status = str(child["status"]).upper()
        v.effective = v.status
    if v.parent_blocked:
        _remember_parents({v.campaign_id: {"status": v.campaign_status if v.campaign_status != "ACTIVE" else "PAUSED"}})
    return v.blocked_reason


async def _tracker(camps: list[dict], ad_ids: list[str], start: datetime, *, strict: bool = False) -> dict[str, dict]:
    """Keitaro figures per Facebook ad id.

    Clicks whose `ad` parameter Facebook cut short (it truncates long URL queries mid-value) are matched by prefix,
    so the ones that arrived before the URL parameters were shortened still count for the right ad.
    """
    if not ad_ids:
        return {}
    f, t = (start.date() - timedelta(days=1)), sem.today()
    kids = sorted({int(c["keitaro_campaign_id"]) for c in camps if c.get("keitaro_campaign_id")})
    queries = ([[{"name": "campaign_id", "operator": "EQUALS", "expression": str(k)}] for k in kids] if kids
               else [[{"name": "sub_id_6", "operator": "IN_LIST", "expression": ad_ids}]])
    rows = []
    if strict:
        keitaro.invalidate("report:")
    for filters in queries:
        rep = await keitaro.report(["sub_id_6"], f, t, filters,
                                   measures=["clicks", "conversions", "sales", "rejected", "sale_revenue"],
                                   limit=5000, ttl=60, **({"strict":True} if strict else {}))
        batch = keitaro.complete_rows(rep,5000) if strict else rep.get("rows")
        if strict:
            seen=set()
            for record in batch:
                token=record.get("sub_id_6")
                if not isinstance(token,(str,int)) or isinstance(token,bool) or str(token) in seen:
                    raise keitaro.KeitaroError("Keitaro не подтвердил уникальные значения метки объявлений.")
                seen.add(str(token))
                for field in ("clicks","conversions","sales","rejected","sale_revenue"):
                    keitaro.observed_number(record.get(field),whole=field!="sale_revenue")
        rows += batch or []
    out: dict[str, dict] = {}
    for r in rows:
        target = _match_ad(str(r.get("sub_id_6") or ""), ad_ids)
        if target is None:
            continue
        acc = out.setdefault(target, {"clicks": 0, "conversions": 0, "sales": 0, "sale_revenue": 0.0})
        for k in ("clicks", "conversions", "sales"):
            acc[k] += int(float(r.get(k) or 0))
        acc["sale_revenue"] += float(r.get("sale_revenue") or 0)
    for kid in kids:
        try:
            await _linked_leads(kid, ad_ids, start, out, strict=strict)
        except keitaro.KeitaroError as e:
            if strict:
                raise
            journal("linked_leads_unavailable", None, executed=f"лиды домонетки кампании {kid} не получены",
                    error=str(e)[:200])
    return out


def _match_ad(v: str, ad_ids: list[str]) -> str | None:
    if v in ad_ids:
        return v
    if len(v) >= MIN_AD_PREFIX_LENGTH:
        hits = [a for a in ad_ids if a.startswith(v)]
        return hits[0] if len(hits) == 1 else None
    return None


async def linked_campaigns(kid: int, *, strict=False) -> list[int]:
    """Campaigns this one hands its visitors to - the «domonetka» a buyer leaves the landing for.

    Found the way the tracker itself finds them: a campaign parameter whose default value is a link to another
    campaign on the tracker's domain.
    """
    async def build():
        c = await keitaro.campaign(int(kid))
        directory=await keitaro.campaign_map()
        if strict and (not isinstance(c,dict) or str(c.get("id"))!=str(kid) or not isinstance(c.get("parameters"),dict)
                       or not isinstance(directory,dict) or kid not in directory):
            raise keitaro.KeitaroError("Keitaro не подтвердил источник и список связанных кампаний.")
        by_alias = {str(x.get("alias") or ""): int(x["id"]) for x in directory.values()}
        out = []
        for p in (c.get("parameters") or {}).values():
            value = str((p or {}).get("placeholder") or "")
            if value.startswith(("http://", "https://")):
                alias = value.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
                cid = by_alias.get(alias)
                if cid and cid != int(kid) and cid not in out:
                    out.append(cid)
        return out
    try:
        return await keitaro.cached(f"ap:linked:{'strict:' if strict else ''}{int(kid)}", 600, build)
    except (AttributeError,TypeError,ValueError,KeyError):
        if strict:raise keitaro.KeitaroError("Keitaro вернул некорректный каталог связанных кампаний.") from None
        raise


async def _linked_leads(kid: int, ad_ids: list[str], start: datetime, out: dict, *, strict: bool = False) -> None:
    """Leads made on a domonetka belong to the ad the visitor came from.

    Seen live on 2026-10-07: Facebook counted 5 leads, campaign 125 had 2, and the other 3 sat in its domonetka
    (campaign 126) with an empty `ad`, because the domonetka link does not carry it. CPL by Keitaro (п. 2) counts
    every lead in Keitaro, so each one is traced through its `visitor_code` to that visitor's click in the main
    campaign, which does carry the ad id.
    """
    from . import config
    rng = {"from": f"{start.date() - timedelta(days=1):%Y-%m-%d} 00:00:00", "to": f"{sem.today():%Y-%m-%d} 23:59:59",
           "timezone": config.settings.tz}
    for lid in await linked_campaigns(kid,strict=strict):
        res = await keitaro.call("POST", "/conversions/log", {
            "range": rng, "limit": 1000, "offset": 0,
            "columns": ["postback_datetime", "status", "revenue", "visitor_code", "sub_id_6"],
            "filters": [{"name": "campaign_id", "operator": "EQUALS", "expression": str(lid)}],
            "sort": [{"name": "postback_datetime", "order": "ASC"}]})
        rows = keitaro.complete_rows(res,1000) if strict else (res or {}).get("rows")
        if strict:
            for record in rows:
                if (not isinstance(record.get("visitor_code"),str) or not record["visitor_code"] or
                        record.get("status") not in {"lead","sale","rejected","rebill"} or "sub_id_6" not in record
                        or not isinstance(record.get("postback_datetime"),str) or not record["postback_datetime"]):
                    raise keitaro.KeitaroError("Не подтверждены поля конверсии связанной кампании.")
                keitaro.observed_number(record.get("revenue"))
        convs = [c for c in (rows or []) if c.get("visitor_code")]
        if strict and len(convs) != len(rows):
            raise keitaro.KeitaroError("Не удалось связать все лиды домонетки с посетителями")
        if not convs:
            continue
        codes = sorted({c["visitor_code"] for c in convs})
        clicks = await keitaro.call("POST", "/clicks/log", {
            "range": rng, "limit": 5000, "offset": 0,
            "columns": ["datetime", "visitor_code", "sub_id_6"],
            "filters": [{"name": "campaign_id", "operator": "EQUALS", "expression": str(kid)},
                        {"name": "visitor_code", "operator": "IN_LIST", "expression": codes}],
            "sort": [{"name": "datetime", "order": "ASC"}]})
        ad_of: dict[str, str] = {}
        click_rows = keitaro.complete_rows(clicks,5000) if strict else (clicks or {}).get("rows")
        related={}
        for k in click_rows or []:
            if strict and (not isinstance(k.get("visitor_code"),str) or k["visitor_code"] not in codes or
                           not isinstance(k.get("datetime"),str) or not k["datetime"] or "sub_id_6" not in k):
                raise keitaro.KeitaroError("Не подтверждены поля связанного клика.")
            related[k["visitor_code"]]=str(k.get("sub_id_6") or "")
            ad = _match_ad(str(k.get("sub_id_6") or ""), ad_ids)
            if ad:
                ad_of[k["visitor_code"]] = ad          # the latest click of the visitor wins
            elif strict:
                ad_of.pop(k["visitor_code"],None)
        for c in convs:
            ad = _match_ad(str(c.get("sub_id_6") or ""), ad_ids) or ad_of.get(c["visitor_code"])
            if not ad:
                direct=str(c.get("sub_id_6") or "")
                parent_click=c["visitor_code"] in related
                tokens=(direct,related.get(c["visitor_code"],""))
                maybe_selected=any(value and any(i.startswith(value) for i in ad_ids) for value in tokens)
                known_other=not maybe_selected and any(
                    MIN_AD_PREFIX_LENGTH <= len(value) <= 30 and value.isascii() and value.isdecimal()
                    for value in tokens
                )
                if strict and not known_other and (parent_click or maybe_selected):
                    raise keitaro.KeitaroError("Конверсию не удалось однозначно связать с объявлением или исключить из выбранного набора.")
                continue
            acc = out.setdefault(ad, {"clicks": 0, "conversions": 0, "sales": 0, "sale_revenue": 0.0})
            acc["conversions"] += 1
            if str(c.get("status")) == "sale":
                acc["sales"] += 1
                acc["sale_revenue"] += float(c.get("revenue") or 0)


def _views(rows: list[dict], tracker: dict[str, dict], camps: dict[str, dict],
           live: dict | None = None, *, exact_spend=False) -> list[R.AdsetView]:
    live = live or {}
    live_sets, live_ads = live.get("adsets") or {}, live.get("ads") or {}
    by_adset: dict[str, list[dict]] = {}
    for r in rows:
        by_adset.setdefault(str(r["adset_id"]), []).append(r)
    out = []
    now = _iso(_now_msk())
    midnight = _iso(datetime.combine(_now_msk().date(), datetime.min.time()))
    for adset_id, ads in by_adset.items():
        first = ads[0]
        state = _state(adset_id, first, camps.get(str(first["campaign_id"])) or {}, now)
        if state.get("stage") == R.DELETED:
            # A task accepted by FBTool is not proof of deletion. Older versions marked an ad set deleted
            # immediately and then ignored it even when Facebook kept it running (DemoOffer, 2026-10-29).
            # Only a live, retained object may undo that local tombstone; statistics alone are stale.
            retained = str((live_sets.get(adset_id) or {}).get("status") or "").upper()
            if retained not in {"ACTIVE", "PAUSED", "CAMPAIGN_PAUSED"}:
                continue
            stage = R.NEW if retained == "ACTIVE" else R.STOPPED
            db.exe("UPDATE fb_adsets SET stage=?, deleted_at=NULL, delete_approved_at=NULL, launch_at=NULL, "
                   "updated_at=? WHERE adset_id=?", (stage, now, adset_id))
            db.exe("UPDATE fb_proposals SET status='cancelled', result=? WHERE adset_id=? "
                   "AND action='delete_adset' AND status='approved'",
                   ("удаление не подтверждено: объект остался в Facebook, нужна новая оценка", adset_id))
            journal("deletion_reconciled", None, campaign_id=str(first["campaign_id"]), adset_id=adset_id,
                    adset_name=first.get("adset_name"), executed="адсет возвращён под контроль",
                    reason="В Facebook объект сохранился после ранее неподтверждённого удаления")
            state = {**state, "stage": stage, "deleted_at": None, "delete_approved_at": None, "launch_at": None}
        t = {"conversions": 0, "sales": 0, "sale_revenue": 0.0}
        for a in ads:
            for k in t:
                t[k] += (tracker.get(str(a["id"])) or {}).get(k, 0)
        camp = camps.get(str(first["campaign_id"])) or {}
        bundle = state.get("bundle") or adset_id
        original = db.one("SELECT * FROM fb_adsets WHERE adset_id=?", (bundle,)) or state
        status = str((live_sets.get(adset_id) or {}).get("status") or first.get("adset_status") or "ACTIVE").upper()

        def ad_on(a: dict) -> bool:
            got = (live_ads.get(str(a["id"])) or {}).get("status")
            if got:                     # ADSET_PAUSED / CAMPAIGN_PAUSED: the ad itself is still switched on
                return got.upper() in ('ACTIVE','ADSET_PAUSED','CAMPAIGN_PAUSED')
            return str(a.get("status")).upper() == "ACTIVE"
        known_ads=all(str((live_ads.get(str(a['id'])) or {}).get('status') or '').upper()
                      in ('ACTIVE','PAUSED','ADSET_PAUSED','CAMPAIGN_PAUSED','DELETED','ARCHIVED') for a in ads)
        removed_ads=bool(ads) and all(str((live_ads.get(str(a['id'])) or {}).get('status') or '').upper()
                                     in ('DELETED','ARCHIVED') for a in ads)
        v = R.AdsetView(
            adset_id=adset_id, name=first.get("adset_name") or "", account=str(first.get("account") or ""),
            ad_account=str(first.get("ad_account_id") or ""), campaign_id=str(first.get("campaign_id") or ""),
            campaign_name=camp.get("name") or first.get("campaign_name") or "",
            status=status,
            ad_status='DELETED' if removed_ads else (("ACTIVE" if any(ad_on(a) for a in ads) else "PAUSED") if known_ads else "UNKNOWN"),
            spend=round(sum(float(a.get("spend") or 0) for a in ads), 2),
            leads_fb=int(sum(float(a.get("leads") or 0) for a in ads)),
            leads=int(t["conversions"]), sales=int(t["sales"]), revenue=round(float(t["sale_revenue"]), 2),
            stage=state.get("stage") or R.NEW, ad_paused_at=state.get("ad_paused_at") or "",
            unprofitable_streak=int(original.get("unprofitable_streak") or 0),
            test_copies=int(original.get("test_copies") or 0),
            dup_enabled=bool(camp.get("dup_enabled")),
            is_copy=bool(state.get("is_copy")), bundle=bundle,
            daily_budget=float((live_sets.get(adset_id) or {}).get("budget") or first.get("adset_daily_budget") or 0),
            campaign_status=str(((live.get("campaigns") or {}).get(str(first["campaign_id"])) or {}).get("status")
                                or first.get("campaign_status") or "ACTIVE").upper(),
        )
        # lifetime spend only grows, but FBTool's cache now and then hands back a partial figure while it refreshes
        # (2026-10-07: an ad set read $2.20, then $1.19 for half an hour, then $2.31): the highest one seen stands
        seen = db.one("SELECT MAX(spend) AS m FROM fb_journal WHERE event='check' AND adset_id=?", (adset_id,)) or {}
        if not exact_spend and float(seen.get("m") or 0) > v.spend:
            v.spend = round(float(seen["m"]), 2)
        v.ad_ids = [str(a["id"]) for a in ads]                       # type: ignore[attr-defined]
        v.effective = status if adset_id in live_sets else str(first.get("adset_effective_status") or "")
        if v.parent_blocked:
            _remember_parents({v.campaign_id: {"status": v.campaign_status if v.campaign_status != "ACTIVE" else "PAUSED"}})
        v.budget_mode = ('CBO' if float(((live.get('campaigns') or {}).get(v.campaign_id) or {}).get('budget') or 0)>0 else 'ABO' if v.daily_budget>0 else 'unknown')
        v.live = adset_id in live_sets                               # type: ignore[attr-defined]
        v.ad_live = known_ads and not removed_ads                   # type: ignore[attr-defined]
        v.profit_source_blocked = bool(profit_hold.source_block_reason(state))
        planned=_parse(state.get('launch_at'))
        v.scheduled_pending=bool(state.get('launch_at') and (planned is None or planned>_now_msk()))
        stop = db.one("SELECT stats,executed_at FROM fb_proposals WHERE adset_id=? AND action='stop_adset' AND status='done' "
                      "ORDER BY executed_at DESC LIMIT 1", (adset_id,))
        v.leads_at_stop = int(db.jload((stop or {}).get("stats"), {}).get("leads") or 0)
        if exact_spend:
            manual=db.one("SELECT ts,leads FROM fb_journal WHERE event='observed_adset_pause' AND campaign_id=? AND adset_id=? ORDER BY id DESC LIMIT 1",
                          (v.campaign_id,v.adset_id))
            if manual and manual["ts"]>str((stop or {}).get("executed_at") or ""):
                v.leads_at_stop=manual["leads"]
        # today's figures for the day stop: what the last check before 00:00 МСК saw, taken off the lifetime ones
        day_start = policy.day_start(v.campaign_id) if policy.binding(v.campaign_id) else midnight
        base = db.one("SELECT spend, leads FROM fb_journal WHERE adset_id=? AND event='check' AND ts < ? "
                      "ORDER BY id DESC LIMIT 1", (adset_id, day_start)) or {}
        v.spend_today = round(max(0.0, v.spend - float(base.get("spend") or 0)), 2)
        v.leads_today = max(0, v.leads - int(base.get("leads") or 0))
        out.append(v)
    _policy_budgets(out, live)
    return out


def _policy_budgets(views: list[R.AdsetView], live: dict) -> None:
    """Keep CBO exposure separate from the real (zero) adset-level budget.

    All retained known children share the campaign's exact daily cents, including
    sets which have no insights row in this refresh. ABO copy eligibility still
    reads v.daily_budget and can never mistake this allocation for an ABO budget.
    """
    campaigns = live.get('campaigns') or {}
    allocations = {}
    for cid in {v.campaign_id for v in views}:
        amount = float((campaigns.get(cid) or {}).get('budget') or 0)
        if amount <= 0:
            continue
        ids = [r['adset_id'] for r in db.q('SELECT adset_id FROM fb_adsets WHERE campaign_id=? '
               'AND deleted_at IS NULL AND stage<>? ORDER BY adset_id', (cid, R.DELETED))]
        if not ids:
            continue
        cents = round(amount * 100)
        for index, sid in enumerate(ids):
            budget = (cents // len(ids) + (1 if index < cents % len(ids) else 0)) / 100
            allocations[sid] = budget
            db.exe('UPDATE fb_adsets SET policy_daily_budget=? WHERE adset_id=?', (budget, sid))
    for view in views:
        view.policy_daily_budget = allocations.get(view.adset_id, view.daily_budget if view.daily_budget > 0 else None)
        db.exe('UPDATE fb_adsets SET policy_daily_budget=? WHERE adset_id=?', (view.policy_daily_budget, view.adset_id))


def _state(adset_id: str, row: dict, camp: dict, now: str) -> dict:
    s = db.one("SELECT * FROM fb_adsets WHERE adset_id=?", (adset_id,))
    if s:
        return s
    db.exe("""INSERT INTO fb_adsets(adset_id, campaign_id, account, ad_account, name, bundle, first_seen_at, updated_at)
              VALUES (?,?,?,?,?,?,?,?)""",
           (adset_id, str(row.get("campaign_id")), str(row.get("account") or camp.get("account") or ""),
            str(row.get("ad_account_id") or ""), row.get("adset_name") or "", adset_id, now, now))
    return db.one("SELECT * FROM fb_adsets WHERE adset_id=?", (adset_id,)) or {}


# ---------------------------------------------------------------- п. 21: the journal

def journal(event: str, v: R.AdsetView | None = None, **kw) -> None:
    row = {"ts": _iso(_now_msk()), "event": event}
    if v is not None:
        row.update(campaign_id=v.campaign_id, campaign_name=v.campaign_name, adset_id=v.adset_id, adset_name=v.name,
                   ad_id=",".join(getattr(v, "ad_ids", []) or []), is_copy=int(v.is_copy), status=v.status,
                   spend=v.spend, leads_fb=v.leads_fb, leads=v.leads, cpl=v.cpl, sales=v.sales, revenue=v.revenue,
                   profit=v.profit, roi=v.roi)
        if getattr(v,"pristine_copy",None):
            for key in ("spend","leads_fb","leads","cpl","sales","revenue","profit","roi"):
                row.pop(key,None)
        s = db.one("SELECT copy_number, first_seen_at FROM fb_adsets WHERE adset_id=?", (v.adset_id,)) or {}
        row.update(copy_number=s.get("copy_number"), launched_at=s.get("first_seen_at"))
        b = getattr(v, "policy_snapshot", None) or policy.binding(v.campaign_id)
        if b:
            row.update(policy_version_id=b["version_id"], policy_revision=b["assignment_revision"])
    row.update({k: v_ for k, v_ in kw.items() if v_ is not None})
    cols = ", ".join(row)
    db.exe(f"INSERT INTO fb_journal({cols}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))


# ---------------------------------------------------------------- п. 7: the check every 30-60 minutes

async def check(send: bool = True) -> dict:
    """Refresh both systems, apply the brief to every managed ad set and raise whatever needs a person."""
    async with _lock:
        if not writes.allowed():
            return {"adsets": 0, "proposals": [], "acted": [], "silenced": [], "blocked": True}
        # «Проверь позже» answers whose time has come: this check is their re-check, after it they are closed. Left
        # open, a past recheck_at made the scheduler run a full check every minute (2026-10-08, 13:14-15:00) and kept
        # the FBTool bridge so busy that the Mini App stalled behind it
        due_later = [r["id"] for r in db.q("SELECT id FROM fb_proposals WHERE status='later' AND recheck_at <= ?",
                                           (_iso(_now_msk()),))]
        await resolve_launches()
        views = await collect()
        await _recover_interrupted(views, send=send)
        await profit_hold.recover_deletions(views, send)
        await profit_hold.report_missing(views, send)
        c = cfg()
        machine_access = {}
        async def machine_block(scope):
            if scope not in machine_access:
                try:
                    await bulka_ap.require_write_capability(scope)
                    machine_access[scope]=None
                except bulka_ap.Unavailable as error:
                    machine_access[scope]=str(error)
            return machine_access[scope]
        duplication_views=[]
        for v in views:
            scope=getattr(v,"bulka_scope",None)
            if not scope or not R.in_profit(v) or not await machine_block(scope):
                duplication_views.append(v)
        auto_duplication(duplication_views,c)
        now = _now_msk()
        raised, quiet, acted = [], [], []
        profit_cache = {}
        soon = any(R.near_stop(v, cfg_for(v, c)) for v in views if getattr(v, "live", False))
        db.set_setting("fb_check_soon", "1" if soon else "")
        next_at = _iso(now + timedelta(minutes=_check_every()))
        due_campaigns = {v.campaign_id for v in views if policy.check_due(v.campaign_id, now, soon=R.near_stop(v, cfg_for(v,c)))}
        for v in views:
            if v.campaign_id not in due_campaigns:
                continue
            if not writes.allowed():
                break
            cv = cfg_for(v, c)
            if getattr(v,"bulka_scope",None):
                _observe_expensive_pause(v,cv)
            db.exe('UPDATE fb_adsets SET policy_daily_budget=? WHERE adset_id=?', (getattr(v, 'policy_daily_budget', v.daily_budget), v.adset_id))
            if policy.observing(v.campaign_id):
                policy.prepare(v, R.decide(v, cv, now))
                journal('check', v, reason='Наблюдение, пауза или неподтверждённый контекст пресета', next_check_at=next_at)
                continue
            source=getattr(v,"bulka_scope",None)
            handled = await profit_hold.handle(v, cv, now, send=send, cache=profit_cache)
            if handled:
                if handled.get("id"):
                    acted.append(handled["id"])
                journal("check", v, reason=handled.get("reason"), next_check_at=next_at)
                db.exe("UPDATE fb_adsets SET last_check_at=?, last_spend=?, last_leads=?, last_ad_status=?, updated_at=? "
                       "WHERE adset_id=?", (_iso(now), v.spend, v.leads,
                                            v.ad_status if getattr(v, "ad_live", False) else None, _iso(now), v.adset_id))
                continue
            _evaluate_copy(v, cv)
            await _adopt_manual_pause(v, cv)
            d = policy.prepare(v, R.decide(v, cv, now))
            await policy.notify(v,send)
            journal("check", v, proposed=R.ACTION_TITLES.get(d.action) if d else None,
                    needs_confirmation=int(d.confirm) if d else 0, reason=d.reason if d else (v.blocked_reason or None),
                    next_check_at=next_at)
            db.exe("UPDATE fb_adsets SET last_check_at=?, last_spend=?, last_leads=?, last_ad_status=?, updated_at=? "
                   "WHERE adset_id=?", (_iso(now), v.spend, v.leads,
                                        v.ad_status if getattr(v, "ad_live", False) else None, _iso(now), v.adset_id))
            if not d:
                continue
            if source:
                reason=bulka_ap.UNSUPPORTED if d.action not in {*bulka_ap.STATUS_ACTIONS,"copy_adset","delete_adset"} else await machine_block(source)
                if reason:
                    journal("policy_observation",v,proposed=R.ACTION_TITLES.get(d.action,d.action),reason=reason)
                    quiet.append(v.adset_id)
                    continue
            if not getattr(v, "live", False):
                # the statistics' status may be tens of minutes old: no proposal on a status nobody confirmed
                quiet.append(v.adset_id)
                continue
            if _silenced(v, d, now, auto=not d.confirm):
                quiet.append(v.adset_id)
                continue
            if not d.confirm and d.action == "delete_adset":
                acted.append(queue_deletion(v, d)["id"])      # a deletion is never carried out mid-day
                continue
            if not d.confirm:
                acted.append((await act(v, d, send=send))["id"])
                continue
            p = await propose(v, d, send=send)
            if p:
                raised.append(p["id"])
        for cid in due_campaigns:
            policy.mark_check(cid, now)
        expire_old()
        for pid in due_later:
            db.exe("UPDATE fb_proposals SET status='rechecked', result=? WHERE id=? AND status='later'",
                   ("перепроверено" + (": задан новый вопрос" if raised else ""), pid))
        managed=managed_campaigns()
        unavailable=sum(not (db.jload(db.get_setting(f"fb_monitor:{c['account']}:{c['ad_account']}"),{}) or {}).get('available') for c in managed)
        return {"adsets": len(views), "proposals": raised, "acted": acted, "silenced": quiet,
                'monitoring_errors':unavailable,'all_unavailable':bool(managed) and not views and unavailable==len(managed)}


def _observe_expensive_pause(v,c):
    if (v.status!="PAUSED" or v.effective!="PAUSED" or v.parent_blocked or v.stage not in {R.NEW,R.HOOKED,R.STOPPED}
            or not R.strict_cpl_exceeded(v,c)):
        return
    with db.transaction():
        v.bulka_scope.check()
        previous=db.one("""SELECT event,status,ts FROM fb_journal WHERE campaign_id=? AND adset_id=?
            AND event IN ('check','observed_adset_pause') ORDER BY id DESC LIMIT 1""",(v.campaign_id,v.adset_id))
        if not previous or previous["event"]!="check" or previous["status"]!="ACTIVE":return
        if db.one("""SELECT 1 FROM fb_proposals WHERE account=? AND adset_id=? AND action='stop_adset' AND
                  (status IN ('executing','answering','bulka_pending') OR (status='done' AND executed_at>=?))""",
                  (v.account,v.adset_id,previous["ts"])):return
        journal("observed_adset_pause",v,reason="Булка подтвердила внешнюю паузу после ACTIVE: число лидов сохранено для правила 8/9.")
        v.leads_at_stop=v.leads


async def _adopt_manual_pause(v: R.AdsetView, c: dict) -> None:
    """An ad paused by hand where п. 12 would pause it is п. 12's pause: the four-day wait of п. 13 begins.

    2026-10-10: two ads with 15 and 33 leads and no approve were paused by hand in FBTool. Their stage stayed «new»,
    so п. 13 never looked at them (an approve would not bring them back) and the «остановить объявление» questions
    hung open. Now the stage moves to waiting for an approve, and the open questions are closed.
    """
    if policy.mode(v.campaign_id, 'no_approve') not in ('auto','legacy'):
        return
    if not getattr(v, "live", False) or not getattr(v,'ad_live',False) or v.stage not in (R.NEW, R.HOOKED) or v.ad_status!='PAUSED' or not v.running:
        return
    if not (R.is_hooked(v, c) and v.leads >= c["leads_without_approve"] and not v.sales):
        return
    now = _iso(_now_msk())
    policy.freeze_cycle(v.adset_id, v.campaign_id)
    db.exe("UPDATE fb_adsets SET stage=?, ad_paused_at=?, updated_at=? WHERE adset_id=?",
           (R.WAIT_APPROVE, now, now, v.adset_id))
    v.stage, v.ad_paused_at = R.WAIT_APPROVE, now
    for old in db.q("SELECT * FROM fb_proposals WHERE adset_id=? AND action='stop_ad' AND status IN ('pending','later')",
                    (v.adset_id,)):
        db.exe("UPDATE fb_proposals SET status='expired', result=? WHERE id=?", ("объявление остановлено вручную", old["id"]))
        if old.get("chat_id") and old.get("message_id"):
            try:
                await telegram.edit(old["chat_id"], old["message_id"],
                                    _message(old, "<i>Больше не нужно отвечать: объявление уже остановлено вручную.</i>"))
            except telegram.TelegramError:
                pass
    journal("manual_pause", v, executed=f"объявление остановлено вручную - ждём апрув {c['wait_days_no_approve']} дня",
            reason=f"п. 12: {v.leads} лидов без апрува", needs_confirmation=0)


def _fingerprint(v: R.AdsetView, d: R.Decision) -> str:
    return f"{v.adset_id}:{d.action}:{d.rule}"


def _silenced(v: R.AdsetView, d: R.Decision, now: datetime, auto: bool = False) -> bool:
    """An open proposal, «Подожди» or a recent «Нет» on the same thing keeps it quiet - unless the figures moved.

    An automatic action is not held back by a proposal still open from before it became automatic: it supersedes it.
    """
    if bulka_ap.waiting(v.account,v.adset_id,v.campaign_id,d.action):
        return True
    fp = _fingerprint(v, d)
    retry = _failed_attempts(fp, v)
    if retry and (retry["manual_required"] or (_parse(retry["next_retry_at"]) or now) > now):
        return True
    if not auto and db.one("SELECT id FROM fb_proposals WHERE fingerprint=? AND status='pending'", (fp,)):
        return True
    done = db.one("SELECT executed_at FROM fb_proposals WHERE fingerprint=? AND status='done' "
                  "ORDER BY executed_at DESC LIMIT 1", (fp,))
    done_at = _parse((done or {}).get("executed_at"))
    if done_at and done_at + timedelta(hours=DONE_QUIET_HOURS) > now and not _started_since(v.adset_id, done["executed_at"]):
        return True
    s = db.one("SELECT hold_until FROM fb_adsets WHERE adset_id=?", (v.adset_id,)) or {}
    hold = _parse(s.get("hold_until"))
    if hold and hold > now:
        # «Подожди» keeps *that* question quiet. On 2026-10-09 a «Подожди» on a deletion also silenced the п. 8 stop of
        # the same ad set after 00:00 had switched it on: five hours without a lead, $0.87 -> $5.43
        held = db.one("SELECT action FROM fb_proposals WHERE adset_id=? AND status='held' ORDER BY decided_at DESC "
                      "LIMIT 1", (v.adset_id,))
        if not held or held["action"] == d.action:
            return True
    last = db.one("SELECT * FROM fb_proposals WHERE fingerprint=? AND status IN ('declined','later') "
                  "ORDER BY created_at DESC LIMIT 1", (fp,))
    if last:
        stats = db.jload(last.get("stats"), {})
        moved = int(stats.get("leads", -1)) != v.leads or float(stats.get("spend", 0)) + 1.0 <= v.spend
        if last["status"] == "later":
            due = _parse(last.get("recheck_at"))
            return bool(due and due > now) and not moved
        decided = _parse(last.get("decided_at"))
        if decided and decided + timedelta(hours=DECLINE_QUIET_HOURS) > now and not moved:
            return True
    return False


def _facts_moved(stats: dict, v: R.AdsetView) -> bool:
    """New leads, sales or live state justify a new attempt; tiny spend cache changes do not."""
    return (int(stats.get("leads") or 0) != v.leads or int(stats.get("sales") or 0) != v.sales
            or abs(float(stats.get("revenue") or 0) - v.revenue) >= 0.01
            or (stats.get("status") is not None and str(stats["status"]).upper() != v.status.upper())
            or (stats.get("ad_status") is not None and str(stats["ad_status"]).upper() != v.ad_status.upper())
            or abs(float(stats.get("spend") or 0) - v.spend) >= 1.0)


def _failed_attempts(fp: str, v: R.AdsetView | None = None) -> dict | None:
    rows = db.q("SELECT * FROM fb_proposals WHERE fingerprint=? AND status IN ('failed','done') "
                "ORDER BY rowid DESC", (fp,))
    failures = []
    success = next((r.get("executed_at") or r["created_at"] for r in rows if r["status"] == "done"), None)
    if v is None and rows:
        v = _view_from(rows[0])
    for row in rows:
        if row["status"] == "done":
            success = row.get("executed_at") or row["created_at"]
            break
        if v is not None and _facts_moved(db.jload(row.get("stats"), {}), v):
            break
        failures.append(row)
    if not failures:
        return None
    last = failures[0]
    at = last.get("executed_at") or last["created_at"]
    next_at = (_parse(at) or _now_msk()) + timedelta(minutes=RETRY_MINUTES * 2 ** min(len(failures) - 1, 5))
    return {"entity_id": last["adset_id"] or last["campaign_id"], "adset_id": last["adset_id"],
            "campaign_id": last["campaign_id"], "action": last["action"], "attempts": len(failures),
            "last_error": last.get("error") or last.get("result"), "last_at": at, "last_success": success,
            "manual_required": len(failures) >= MAX_ACTION_ATTEMPTS,
            "next_retry_at": None if len(failures) >= MAX_ACTION_ATTEMPTS else _iso(next_at)}


SCHEDULED_ACTIONS = {"midnight": "start_adset", "copy_started": "start_adset", "deletion": "delete_adset",
                     "campaign_deleted": "delete_campaign", "copies": "copy_adset"}


def _journal_issue(event: str, entity_id: str, v: R.AdsetView | None = None) -> dict | None:
    column = "campaign_id" if event == "campaign_deleted" else "adset_id"
    if column not in {"campaign_id", "adset_id"}:
        raise ValueError("Invalid journal lookup column")
    rows = db.q(f"SELECT * FROM fb_journal WHERE event=? AND {column}=? ORDER BY id DESC", (event, entity_id))
    if not rows or not (rows[0].get("error") or rows[0].get("result") == "ошибка"):
        return None
    if v is None:
        latest = db.one("SELECT * FROM fb_journal WHERE event='check' AND adset_id=? ORDER BY id DESC LIMIT 1",
                        (entity_id,)) or rows[0]
        if latest.get("status"):
            v = R.AdsetView(adset_id=entity_id, status=latest["status"], spend=float(latest.get("spend") or 0),
                            leads=int(latest.get("leads") or 0), sales=int(latest.get("sales") or 0),
                            revenue=float(latest.get("revenue") or 0))
    failures = []
    success = next((r["ts"] for r in rows if not r.get("error") and r.get("result") != "ошибка"), None)
    for row in rows:
        if not row.get("error") and row.get("result") != "ошибка":
            break
        if v is not None and row.get("status") and _facts_moved(row, v):
            break
        failures.append(row)
    if not failures:
        return None
    last = failures[0]
    manual = len(failures) >= MAX_ACTION_ATTEMPTS
    if event == "copies" and db.one("SELECT adset_id FROM fb_adsets WHERE bundle=? AND stage=?",
                                     (entity_id, R.COPY_SETUP_FAILED)):
        manual = True
    return {"entity_id": entity_id, "adset_id": last.get("adset_id"), "campaign_id": last.get("campaign_id"),
            "action": SCHEDULED_ACTIONS[event], "attempts": len(failures), "last_error": last.get("error"),
            "last_at": last["ts"], "last_success": success, "manual_required": manual,
            "next_retry_at": None if manual else _iso((_parse(last["ts"]) or _now_msk()) + timedelta(
                minutes=RETRY_MINUTES * 2 ** min(len(failures) - 1, 5)))}


def _retry_wait(issue: dict | None) -> bool:
    return bool(issue and (issue["manual_required"] or (_parse(issue["next_retry_at"]) or _now_msk()) > _now_msk()))


def _started_since(adset_id: str, since: str) -> bool:
    """Switched on again after a stop - by 00:00, by an automatic restart or by somebody's «Да».

    The quiet hours after a stop are there for FBTool's lagging statistics, not for an ad set that is running again:
    on 2026-10-10 one was stopped at CPL $1.64, started by «Да» at $0.82 and ran on at $2.03, its stop held back.
    """
    return bool(db.one("SELECT id FROM fb_journal WHERE adset_id=? AND ts > ? AND event IN ('midnight', 'auto', "
                       "'answer', 'copy_started') AND executed LIKE 'включ%' AND COALESCE(result, 'ok') <> 'ошибка'",
                       (adset_id, since)))


def _evaluate_copy(v: R.AdsetView, c: dict) -> None:
    """п. 17: a copy is judged once it has enough data; a profitable one resets the bundle's streak."""
    if not v.is_copy:
        return
    s = db.one("SELECT copy_verdict FROM fb_adsets WHERE adset_id=?", (v.adset_id,)) or {}
    if s.get("copy_verdict") == "unprofitable" and v.profitable:
        # approves come days after the leads: a copy judged at 11 leads with none yet can still turn a profit, and
        # п. 17 resets the streak when it does (2026-10-08: the 100_discount copy, +$10.62 after its verdict)
        db.exe("UPDATE fb_adsets SET copy_verdict='profitable' WHERE adset_id=?", (v.adset_id,))
        db.exe("UPDATE fb_adsets SET unprofitable_streak=0 WHERE adset_id=?", (v.bundle,))
        journal("copy_verdict", v, result="прибыльная (пересмотр)",
                reason=f"появился апрув: прибыль ${v.profit:.2f}, ROI {v.roi}% - счётчик неприбыльных копий обнулён")
        return
    if s.get("copy_verdict"):
        return
    enough = v.leads >= c["min_leads_before_eval"] or (v.spend >= c["spend_no_leads"] and not v.leads and
                                                         v.status != "ACTIVE")
    if not enough:
        return
    verdict = "profitable" if v.profitable else "unprofitable"
    db.exe("UPDATE fb_adsets SET copy_verdict=? WHERE adset_id=?", (verdict, v.adset_id))
    if verdict == "profitable":
        db.exe("UPDATE fb_adsets SET unprofitable_streak=0 WHERE adset_id=?", (v.bundle,))
    else:
        db.exe("UPDATE fb_adsets SET unprofitable_streak=COALESCE(unprofitable_streak,0)+1 WHERE adset_id=?",
               (v.bundle,))
    journal("copy_verdict", v, result="прибыльная" if verdict == "profitable" else "без прибыли",
            reason=f"прибыль ${v.profit:.2f}, ROI {v.roi}%")


# ---------------------------------------------------------------- п. 5: proposals and the four answers

def keyboard(pid: str) -> list:
    return [[{"text": "✅ Да", "callback_data": f"fr:{pid}:yes"}, {"text": "✖ Нет", "callback_data": f"fr:{pid}:no"}],
            [{"text": "⏸ Подожди", "callback_data": f"fr:{pid}:hold"},
             {"text": "🔁 Проверь позже", "callback_data": f"fr:{pid}:later"}]]


def _proposal_evidence(v,d):
    if marker:=getattr(v,"pristine_copy",None):
        return "Запланированный первый запуск подтверждённой копии. Собственных измерений пока нет.", {
            "observation":"unobserved_first_start","copy_request_id":marker["request_id"],"status":v.status,"ad_status":v.ad_status}
    return R.proposal_text(v,d),{"spend":v.spend,"leads":v.leads,"leads_fb":v.leads_fb,"sales":v.sales,"revenue":v.revenue,
                                  "cpl":v.cpl,"profit":v.profit,"roi":v.roi,"status":v.status,"ad_status":v.ad_status}


async def propose(v: R.AdsetView, d: R.Decision, send: bool = True) -> dict | None:
    d = policy.prepare(v, d)
    await policy.notify(v,send)
    if not d:
        return None
    pid = secrets.token_hex(5)
    text,stats=_proposal_evidence(v,d)
    if d.action == 'copy_adset':
        stats['copy_count'] = getattr(d,'copy_count',1)
    db.exe("""INSERT INTO fb_proposals(id, adset_id, ad_id, campaign_id, account, action, rule, reason, text, fingerprint,
              stage, wait_days, stats, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)""",
           (pid, v.adset_id, ",".join(getattr(v, "ad_ids", []) or []), v.campaign_id, v.account, d.action, d.rule,
            d.reason, text, _fingerprint(v, d), d.stage, d.wait_days, db.jdump(stats), _iso(_now_msk())))
    policy.stamp(pid, d)
    journal("proposal", v, proposed=R.ACTION_TITLES.get(d.action, d.action), needs_confirmation=1, reason=d.reason)
    if send:
        await _send_proposal(pid)
    return db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))


async def act(v: R.AdsetView, d: R.Decision, send: bool = True) -> dict:
    """An action the owner wants done without asking: carried out now, then reported with the figures of п. 5.

    `v` comes from the check that just ran, with its status read live from the console, so this is the same
    re-check a «Да» gets. It is recorded like an answered proposal, which keeps it from being repeated while the
    statistics catch up (DONE_QUIET_HOURS); a failed one is tried again at the next check.
    """
    if not writes.allowed():
        return {"id": None, "blocked": True}
    if source:=getattr(v,"bulka_scope",None):
        try:
            await bulka_ap.require_write_capability(source)
        except bulka_ap.Unavailable as error:
            return {"id":None,"status":"waiting","blocked":True,"result":str(error)}
    d = policy.prepare(v, d)
    await policy.notify(v,send)
    if d is None:
        return {"id": None, "blocked": True}
    if d.confirm:
        return await propose(v, d, send=send) or {"id": None, "blocked": True}
    now = _iso(_now_msk())
    fp = _fingerprint(v, d)
    for old in db.q("SELECT * FROM fb_proposals WHERE fingerprint=? AND status='pending'", (fp,)):
        db.exe("UPDATE fb_proposals SET status='expired', result=? WHERE id=?", ("выполнено автопилотом", old["id"]))
        if old.get("chat_id") and old.get("message_id"):
            try:
                await telegram.edit(old["chat_id"], old["message_id"],
                                    _message(old, "<i>Больше не нужно отвечать: автопилот выполняет это сам.</i>"))
            except telegram.TelegramError:
                pass
    pid = secrets.token_hex(5)
    description,stats=_proposal_evidence(v,d)
    db.exe("""INSERT INTO fb_proposals(id, adset_id, ad_id, campaign_id, account, action, rule, reason, text, fingerprint,
              stage, wait_days, stats, status, created_at, decided_at, reply)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'executing',?,?,'автоматически')""",
           (pid, v.adset_id, ",".join(getattr(v, "ad_ids", []) or []), v.campaign_id, v.account, d.action, d.rule,
            d.reason, description, fp, d.stage, d.wait_days, db.jdump(stats), now, now))
    policy.stamp(pid, d)
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    res = await execute(p, v)
    res=_save_action_result(pid,res)
    if res.get("already_reported"):
        return db.one("SELECT * FROM fb_proposals WHERE id=?",(pid,))
    retry = _failed_attempts(fp, v) if not res["ok"] and not res.get("blocked") else None
    text = description+" "+res["text"] if getattr(v,"pristine_copy",None) else R.report_text(v, d, res["text"], res["ok"], cfg_for(v), retry=retry)
    db.exe("UPDATE fb_proposals SET text=? WHERE id=?", (text, pid))
    journal("auto", v, proposed=R.ACTION_TITLES.get(d.action, d.action), needs_confirmation=0,
            executed=res["text"], result="ok" if res["ok"] else ("ожидание" if res.get("blocked") else "ошибка"),
            error=res.get("error"), reason=d.reason)
    escalated = bool(retry and retry["attempts"] == MAX_ACTION_ATTEMPTS)
    if send and not res.get("blocked") and (
        each() or d.rule == profit_hold.RULE or escalated or (not res["ok"] and _first_failure(fp, pid))
    ):
        await _send_proposal(pid, buttons=False)
    return db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))


def each() -> bool:
    """A message per action (the old way) rather than the digest."""
    return (db.get_setting("fb_notify_mode") or "digest") == "each"


def _first_failure(fp: str, pid: str) -> bool:
    """A failed action is worth a message at once, but a stuck one must not repeat it at every check."""
    since = _iso(_now_msk() - timedelta(hours=digest_hours()))
    return not db.one("SELECT id FROM fb_proposals WHERE fingerprint=? AND id<>? AND status='failed' AND "
                      "chat_id IS NOT NULL AND created_at >= ?", (fp, pid, since))


def _message(p: dict, footer: str = "") -> str:
    rule = str(p.get("rule") or "")
    head = header('🤖', 'Автопилот FB', ("п. " + rule) if rule[:1].isdigit() else rule)
    rich_prefixes = ('📝 <b>Нужно подтверждение</b>', '✅ <b>Действие выполнено</b>',
                     '🔴 <b>Действие не выполнено</b>')
    body = telegram.sanitize(p['text']) if p['text'].startswith(rich_prefixes) else esc(p['text'])
    return f"{head}\n\n{body}" + (f"\n\n{footer}" if footer else "")


async def _send_proposal(pid: str, buttons: bool = True) -> None:
    from . import notifications
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    kb = keyboard(pid) if buttons else None
    targets = sorted(notifications.targets(p))
    for chat in targets:
        try:
            m = await telegram.send(chat, _message(p), keyboard=kb)
        except telegram.TelegramError as error:
            db.audit(chat, 'private_notification_unsent', {'proposal': pid, 'error': str(error)[:200]})
            continue
        if not p.get("chat_id"):
            db.exe("UPDATE fb_proposals SET chat_id=?, message_id=? WHERE id=?", (chat, m["message_id"], pid))
            p["chat_id"] = chat


def _approvers() -> list[dict]:
    from . import access
    out = []
    for u in db.q("SELECT * FROM users WHERE role IN ('owner','lead')"):
        if access.scope_for(u["tg_id"]).can_approve:
            out.append(u)
    return out


ANSWER_LABELS = {"yes": "Да", "no": "Нет", "hold": "Подожди", "later": "Проверь позже"}


async def answer(pid: str, op: str, user_id: int, on_claimed=None) -> str:
    """A person answered a proposal. Returns the line shown under it.

    The proposal is claimed first, atomically: re-checking the figures takes half a minute, and a second press in
    that time must not run the action again - on 2026-10-07 one stop was answered three times and the last,
    finding the ad set already paused, overwrote «выполнено» with «не выполнено». `on_claimed` lets the caller
    show at once that the press was taken.
    """
    from . import access, notifications
    p = db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))
    if not p:
        raise AutopilotError("Предложение не найдено")
    if p["status"] == "answering":
        raise AutopilotError("Уже выполняю это предложение, подождите полминуты")
    if p["status"] not in OPEN:
        raise AutopilotError("На это предложение уже ответили")
    scope = access.scope_for(user_id)
    allowed = scope.all or (scope.can_write and user_id in notifications.targets(p))
    if not allowed and scope.can_approve:
        campaign = db.one('SELECT keitaro_campaign_id FROM fb_campaigns WHERE campaign_id=?', (p['campaign_id'],)) or {}
        kid = campaign.get('keitaro_campaign_id')
        tracker_campaign = await keitaro.campaign(int(kid)) if kid else None
        allowed = bool(tracker_campaign and scope.allows_group(tracker_campaign.get('group_id')))
    if not allowed:
        raise AutopilotError("Ответить может владелец кампании, её тимлид или овнер")
    if op not in ANSWER_LABELS:
        raise AutopilotError("Неизвестный ответ")
    if op == "yes" and not writes.allowed():
        raise AutopilotError(writes.MESSAGE)
    now = _now_msk()
    claimed = db.conn().execute("UPDATE fb_proposals SET status='answering', decided_by=?, decided_at=?, reply=? "
                                "WHERE id=? AND status='pending'", (user_id, _iso(now), ANSWER_LABELS[op], pid)).rowcount
    if not claimed:
        raise AutopilotError("Уже выполняю это предложение, подождите полминуты")
    try:
        return await _answer(p, pid, op, user_id, now, on_claimed)
    except BaseException:
        # nothing was decided: give the proposal back so it can be answered again
        db.exe("UPDATE fb_proposals SET status='pending', decided_by=NULL, decided_at=NULL, reply=NULL "
               "WHERE id=? AND status='answering'", (pid,))
        raise


async def _answer(p: dict, pid: str, op: str, user_id: int, now: datetime, on_claimed) -> str:
    from . import access
    who = access.display_name(access.get_user(user_id) or {"tg_id": user_id})
    if on_claimed and op == "yes":
        try:
            await on_claimed(f"⏳ {esc(who)}: «Да» принято - перепроверяю цифры и выполняю, это до минуты…")
        except Exception:  # noqa: BLE001 - the progress note is a courtesy
            pass
    v = _view_from(p)
    if op == "no":
        db.exe("UPDATE fb_proposals SET status='declined' WHERE id=?", (pid,))
        journal("answer", v, proposed=R.ACTION_TITLES.get(p["action"]), needs_confirmation=1, reply="Нет",
                executed="ничего не изменено", reason=p["reason"])
        return f"✖ {esc(who)}: нет - ничего не меняю."
    if op == "hold":
        db.exe("UPDATE fb_proposals SET status='held' WHERE id=?", (pid,))
        db.exe("UPDATE fb_adsets SET hold_until=? WHERE adset_id=?",
               (_iso(now + timedelta(hours=HOLD_HOURS)), p["adset_id"]))
        journal("answer", v, proposed=R.ACTION_TITLES.get(p["action"]), needs_confirmation=1, reply="Подожди",
                executed="статус сохранён", reason=p["reason"],
                next_check_at=_iso(now + timedelta(hours=HOLD_HOURS)))
        return f"⏸ {esc(who)}: подождать - статус сохранён, снова спрошу через {HOLD_HOURS} ч."
    if op == "later":
        due = now + timedelta(minutes=LATER_MINUTES)
        db.exe("UPDATE fb_proposals SET status='later', recheck_at=? WHERE id=?", (_iso(due), pid))
        journal("answer", v, proposed=R.ACTION_TITLES.get(p["action"]), needs_confirmation=1, reply="Проверь позже",
                executed="перепроверка", reason=p["reason"], next_check_at=_iso(due))
        return f"🔁 {esc(who)}: перепроверю в {due:%H:%M} МСК и пришлю свежие цифры."
    # yes
    p = db.one('SELECT * FROM fb_proposals WHERE id=?', (pid,)) or p
    blocked_policy = policy.execution_error(p, v)
    if blocked_policy:
        db.exe("UPDATE fb_proposals SET status='stale',result=? WHERE id=?", (blocked_policy,pid))
        return f'? {esc(blocked_policy)}'
    if p.get('rule') == profit_hold.RULE:
        return await profit_hold.confirm(p, v)
    if not writes.allowed():
        raise AutopilotError(writes.MESSAGE)
    if p["action"] == "delete_adset":
        db.exe("UPDATE fb_proposals SET status='approved' WHERE id=?", (pid,))
        db.exe("UPDATE fb_adsets SET stage=?, delete_approved_at=? WHERE adset_id=?",
               (R.TO_DELETE, _iso(now), p["adset_id"]))
        journal("answer", v, proposed="удалить адсет", needs_confirmation=1, reply="Да",
                executed="поставлен в очередь на удаление в 03:00", reason=p["reason"])
        return f"✅ {esc(who)}: удаление подтверждено, выполню в окно 03:00 МСК."
    # the figures may have moved since the proposal was written: a lead that arrived in the meantime must not be
    # answered by stopping the ad set that brought it (п. 3, 8). Re-check, and act only if the brief still asks.
    try:
        if p.get("rule")=="planned_start" and p["action"]=="start_adset" and providers.bulka_external_id(v.account):
            scope=bulka_ap.Scope.resolve(v.account,v.ad_account)
            campaign=db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND account=? AND ad_account=? AND managed=1 AND deleted_at IS NULL",
                            (v.campaign_id,v.account,v.ad_account))
            fresh=await _scheduled_view(scope,campaign,v.adset_id,pid) if campaign else None
        else:
            fresh = next((x for x in await collect() if x.adset_id == p["adset_id"]), None)
    except (bridge.BridgeError, keitaro.KeitaroError) as e:
        raise AutopilotError(f"Не смог перепроверить цифры перед действием ({e}). Нажмите «Да» ещё раз.") from None
    if fresh is None:
        raise AutopilotError('Нет свежей полной статистики адсета. Нажмите «Да» ещё раз после восстановления данных.')
    if fresh is not None and not getattr(fresh, "live", False):
        raise AutopilotError("Консоль FBTool не подтвердила текущий статус адсета - действие не выполнено. "
                             "Нажмите «Да» ещё раз через минуту.")
    if fresh is not None and p['action'] == 'copy_adset':
        fresh = await profit_hold.fresh(fresh,{})
        fresh.dup_enabled = True
        plan = policy.copy_candidates([fresh],cfg_for)
        if not (plan['chosen'] or plan['confirm']):
            db.exe("UPDATE fb_proposals SET status='stale',result='Условия копирования изменились' WHERE id=?",(pid,))
            return 'Условия копирования изменились: копии не созданы.'
        v = fresh
    elif fresh is not None and p.get('rule') == 'planned_start':
        state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?',(v.adset_id,)) or {}
        if state.get('stage') in (R.WAIT_PROFIT,R.WAIT_APPROVE,R.WAIT_COPIES,R.TO_DELETE,R.DELETED,R.COPY_SETUP_FAILED) or profit_hold.source_block_reason(state):
            db.exe("UPDATE fb_proposals SET status='stale',result='Плановый запуск больше не разрешён' WHERE id=?",(pid,))
            return 'Плановый запуск больше не разрешён текущим состоянием адсета.'
        if state.get('is_copy') and (policy.copy_start_error(state) or policy.direct_error(fresh.campaign_id,'copy',confirmed=policy.copy_approved(state))):
            return 'Запуск копии заблокирован текущими лимитами или правилами.'
        v = fresh
    elif fresh is not None:
        again = R.decide(fresh, cfg_for(fresh), _now_msk())
        if not again or again.action != p["action"]:
            db.exe("UPDATE fb_proposals SET status='stale', result=? WHERE id=?",
                   ("цифры изменились, правило больше не требует действия", pid))
            journal("answer", fresh, proposed=R.ACTION_TITLES.get(p["action"]), needs_confirmation=1, reply="Да",
                    executed="не выполнено: цифры изменились", reason=(again.reason if again else
                                                                       "правило больше не срабатывает"))
            now_txt = (f"расход ${fresh.spend:.2f}, лидов Keitaro {fresh.leads}, CPL "
                       f"{('$%.2f' % fresh.cpl) if fresh.cpl is not None else '-'}")
            return (f"⚠ {esc(who)}: пока вы отвечали, цифры изменились ({esc(now_txt)}) - "
                    + (f"теперь правило предлагает другое: {esc(R.ACTION_TITLES.get(again.action, again.action))}."
                       if again else "действие больше не нужно, ничего не меняю."))
        v = fresh
    res = await execute(p, v)
    if res.get("awaiting_bulka_receipt"):
        res=_save_action_result(pid,res)
    if res.get("already_reported"):
        return res["text"]
    if res.get("blocked"):
        raise AutopilotError(res["text"])
    db.exe("UPDATE fb_proposals SET status=?, executed_at=?, result=?, error=? WHERE id=?",
           ("done" if res["ok"] else "failed", _iso(_now_msk()), res["text"], res.get("error"), pid))
    journal("answer", v, proposed=R.ACTION_TITLES.get(p["action"]), needs_confirmation=1, reply="Да",
            executed=res["text"], result="ok" if res["ok"] else "ошибка", error=res.get("error"), reason=p["reason"])
    return f"{'✅' if res['ok'] else '⚠'} {esc(who)}: {esc(res['text'])}"


def _view_from(p: dict) -> R.AdsetView:
    s = db.jload(p.get("stats"), {})
    st = db.one("SELECT * FROM fb_adsets WHERE adset_id=?", (p["adset_id"],)) or {}
    camp = db.one("SELECT * FROM fb_campaigns WHERE campaign_id=?", (p.get("campaign_id"),)) or {}
    v = R.AdsetView(adset_id=p["adset_id"], name=st.get("name") or "", account=p.get("account") or "",
                    ad_account=st.get("ad_account") or "", campaign_id=p.get("campaign_id") or "",
                    campaign_name=camp.get("name") or "", status=s.get("status") or "ACTIVE",
                    ad_status=s.get("ad_status") or "ACTIVE", spend=float(s.get("spend") or 0),
                    leads_fb=int(s.get("leads_fb") or 0), leads=int(s.get("leads") or 0),
                    sales=int(s.get("sales") or 0), revenue=float(s.get("revenue") or 0),
                    stage=st.get("stage") or R.NEW, is_copy=bool(st.get("is_copy")))
    v.ad_ids = [x for x in (p.get("ad_id") or "").split(",") if x]   # type: ignore[attr-defined]
    if s.get("observation")=="unobserved_first_start":
        v.pristine_copy={"request_id":s.get("copy_request_id")}
    return v


def _status_authority(scope,p,v):
    from . import bulka_pilot_operations as operations
    scope.check()
    if not writes.allowed() or not db.setting_bool("fb_autopilot"):
        raise bulka_ap.Unavailable("Изменения или автопилот KT Pilot выключены.")
    campaign=db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND account=? AND ad_account=? AND managed=1 AND deleted_at IS NULL",
                    (p["campaign_id"],scope.alias,scope.cabinet))
    state=db.one("SELECT campaign_id,account,ad_account,deleted_at FROM fb_adsets WHERE adset_id=?",(p["adset_id"],))
    if (not campaign or not state or state["campaign_id"]!=p["campaign_id"] or state["account"]!=scope.alias
            or state["ad_account"]!=scope.cabinet or state["deleted_at"] or v.adset_id!=p["adset_id"]
            or v.campaign_id!=p["campaign_id"] or v.account!=scope.alias or v.ad_account!=scope.cabinet):
        raise bulka_ap.Unavailable("KT Pilot не подтвердил точную управляемую кампанию и адсет кабинета.")
    if p.get("action") not in bulka_ap.STATUS_ACTIONS:
        raise bulka_ap.Unavailable(bulka_ap.UNSUPPORTED)
    held=[{"id":v.campaign_id,"level":"campaigns"},{"id":v.adset_id,"level":"adsets"},
          *({"id":i,"level":"ads"} for i in getattr(v,"ad_ids",[]))]
    if operations.pending_conflict(scope,held):
        raise bulka_ap.Unavailable("Другая операция Булки для этой цели ещё не сверена.")
    if refusal:=policy.execution_error(p,v):
        raise bulka_ap.Unavailable(refusal)
    return campaign


def _status_rule(scope,p,v):
    _status_authority(scope,p,v)
    cost_view=getattr(v,"pristine_source",v)
    if getattr(v,"pristine_copy",None):
        if p.get("rule")!="planned_start" or p["action"]!="start_adset":
            raise bulka_ap.Unavailable("Без наблюдений возможен только первый запланированный запуск собственной копии.")
        stored=_first_copy_guard(scope,v.campaign_id,v.adset_id,p.get("id"))
        if stored!=v.pristine_copy or R.strict_cpl_exceeded(cost_view,cfg_for(cost_view)):
            raise bulka_ap.Unavailable("Подтверждённая подготовка или стоимость источника копии изменились.")
    if p["action"].startswith("start_"):
        state=db.one("SELECT * FROM fb_adsets WHERE adset_id=?",(p["adset_id"],)) or {}
        when=_parse(state.get("launch_at"))
        roi_resume=p.get("rule")==profit_hold.RULE and p["action"]=="start_ad" and profit_hold.status_allowed("start_ad",v,cfg_for(v),state,_now_msk())
        if (v.parent_blocked or R.strict_cpl_exceeded(cost_view,cfg_for(cost_view)) or
                (state.get("launch_at") and (when is None or when>_now_msk())) or
                (not roi_resume and profit_hold.start_block_reason(scope.alias,[v.adset_id,*getattr(v,"ad_ids",[])]))):
            raise bulka_ap.Unavailable("Текущая стоимость, пауза или расписание блокируют включение.")
    if p.get("rule")==profit_hold.RULE:
        state=db.one("SELECT * FROM fb_adsets WHERE adset_id=?",(v.adset_id,)) or {}
        if not profit_hold.status_allowed(p["action"],v,cfg_for(v),state,_now_msk()):
            raise bulka_ap.Unavailable("Свежие условия ROI больше не разрешают действие.")
    elif p.get("rule")=="planned_start" and p["action"]=="start_adset":
        state=db.one("SELECT * FROM fb_adsets WHERE adset_id=?",(v.adset_id,)) or {}
        waiting=db.one("SELECT 1 FROM fb_proposals WHERE adset_id=? AND action='delete_adset' AND (status='pending' OR (status='held' AND ? > ?))",
                       (v.adset_id,state.get("hold_until") or "",_iso(_now_msk())))
        if (not R.midnight_restarts([v])["start"] or waiting or state.get("stage") in
                {R.WAIT_PROFIT,R.WAIT_APPROVE,R.WAIT_COPIES,R.TO_DELETE,R.DELETED,R.COPY_SETUP_FAILED} or
                profit_hold.source_block_reason(state) or R.strict_cpl_exceeded(cost_view,cfg_for(cost_view)) or
                policy.direct_error(v.campaign_id,"resume",getattr(v,"policy_snapshot",None),confirmed=bool(p.get("decided_by"))) or
                (state.get("is_copy") and (policy.copy_start_error(state) or policy.direct_error(v.campaign_id,"copy",confirmed=policy.copy_approved(state))))):
            raise bulka_ap.Unavailable("Текущая стоимость, состояние или права больше не разрешают плановый запуск.")
    else:
        decision=R.decide(v,cfg_for(v),_now_msk())
        if not decision or (decision.action,str(decision.rule))!=(p["action"],str(p["rule"])):
            raise bulka_ap.Unavailable("Свежие расходы и лиды больше не требуют этого действия.")


async def _fresh_bulka_status(scope,p,v):
    campaign=_status_authority(scope,p,v)
    if p.get('rule')=='planned_start' and p["action"]=='start_adset':
        match=await _scheduled_view(scope,campaign,v.adset_id,p.get('id'))
    else:
        values,_=await _bulka_views(scope,[campaign])
        match=next((x for x in values if x.adset_id==p["adset_id"]),None)
    if match is None or match.parent_blocked:
        raise bulka_ap.Unavailable("Булка не подтвердила адсет в активной управляемой кампании.")
    if getattr(v,"pristine_copy",None) and not getattr(match,"pristine_copy",None):
        raise bulka_ap.Unavailable("У копии появились собственные измерения. Требуется новая обычная проверка.")
    if p["action"]=="stop_adset" and str(p.get("rule")) in ("8","9") and (match.status!="ACTIVE" or match.effective!="ACTIVE"):
        raise bulka_ap.Unavailable("Булка не подтвердила обе активные отметки управляемого адсета.")
    if p["action"].startswith("start_"):
        if problem:=await _parent_block_reason(match,match.bulka_live):
            raise bulka_ap.Unavailable(problem)
    _status_rule(scope,p,match)
    return match


def _settle_bulka(scope,p,marker):
    with db.transaction() as con:
        scope.check()
        row=db.one("SELECT status,stats,result FROM fb_proposals WHERE id=?",(p["id"],)) or {}
        if bulka_ap.pending(row)!=marker or row.get("status") not in {"bulka_pending","done"}:
            raise bulka_ap.Unavailable("Квитанция относится к другому состоянию решения KT Pilot.")
        if row["status"]=="done":
            return False,row["result"]
        message=f"Булка: подтверждены квитанция и статус {marker['intent']['desired']}."
        con.execute("UPDATE fb_proposals SET status='done',executed_at=?,result=?,error=NULL WHERE id=?",
                    (_iso(_now_msk()),message,p["id"]))
        _done(p)
        return True,message


def _save_action_result(pid,res):
    with db.transaction():
        if res.get("awaiting_bulka_receipt"):
            previous=db.one("SELECT status,result,error,stats FROM fb_proposals WHERE id=?",(pid,)) or {}
            if previous.get("status") in {"done","failed"} and bulka_ap.pending(previous):
                return {"ok":previous["status"]=="done","text":previous["result"],"error":previous["error"],"already_reported":True}
        if not res.get("already_reported"):
            status="done" if res["ok"] else "bulka_pending" if res.get("awaiting_bulka_receipt") else "waiting" if res.get("blocked") else "failed"
            db.exe("UPDATE fb_proposals SET status=?,executed_at=?,result=?,error=? WHERE id=?",
                   (status,_iso(_now_msk()),res["text"],res.get("error"),pid))
        return res


async def _execute_bulka(p,v):
    from . import bulka_pilot_operations as operations
    marker=None
    dispatch_started=False
    try:
        if p.get("action") not in bulka_ap.STATUS_ACTIONS or not p.get("id"):
            raise bulka_ap.Unavailable(bulka_ap.UNSUPPORTED)
        scope=bulka_ap.Scope.resolve(p["account"],v.ad_account)
        p=db.one("SELECT * FROM fb_proposals WHERE id=?",(p["id"],)) or p
        targets=[{"level":"campaigns","id":v.campaign_id},{"level":"adsets","id":v.adset_id},
                 *({"level":"ads","id":i} for i in getattr(v,"ad_ids",[]))]
        if operations.pending_conflict(scope,targets):
            await operations.reconcile_pending(scope,targets)
        _status_authority(scope,p,v)
        if bulka_ap.waiting(scope.alias,v.adset_id,v.campaign_id,p["action"]):
            raise bulka_ap.Unavailable(bulka_ap.PENDING)
        await bulka_ap.require_write_capability(scope)
        initial=await _fresh_bulka_status(scope,p,v)
        intent=bulka_ap.selection(p,initial)
        plan_id=await bulka_ap.review(scope,p,intent,lambda:_status_rule(scope,p,initial))
        latest=await _fresh_bulka_status(scope,p,initial)
        if bulka_ap.selection(p,latest)!=intent:
            raise bulka_ap.Unavailable("Переключатели или состав объектов изменились после подготовки плана.")
        await bulka_ap.require_write_capability(scope)
        _status_rule(scope,p,latest)
        marker=bulka_ap.reserve(scope,p,intent,plan_id)
        def authorize_dispatch():
            nonlocal dispatch_started
            _status_rule(scope,p,latest)
            dispatch_started=True
        await bulka_ap.request(scope,"POST","v2/execute",
                               body={"request_id":bulka_ap.request_id(p["id"]),"plan_id":plan_id,"confirm":True},
                               guard=authorize_dispatch)
    except (bulka_ap.Unavailable,keitaro.KeitaroError) as error:
        if marker is None or not dispatch_started:
            if marker:
                db.exe("UPDATE fb_proposals SET status='waiting',result=? WHERE id=? AND status='bulka_pending'",
                       ("Отправка остановлена до транспорта Булки.",p["id"]))
            return {"ok":False,"blocked":True,"text":str(error)}
    try:
        if marker and await bulka_ap.reconcile(scope,p,marker):
            new,message=_settle_bulka(scope,p,marker)
            return {"ok":True,"text":message,"already_reported":not new}
    except bulka_ap.Rejected as error:
        db.exe("UPDATE fb_proposals SET status='failed',executed_at=?,result=?,error=? WHERE id=? AND status='bulka_pending'",
               (_iso(_now_msk()),str(error),str(error),p["id"]))
        return {"ok":False,"text":str(error),"error":str(error)}
    except bulka_ap.Unavailable:
        pass
    return {"ok":False,"blocked":True,"awaiting_bulka_receipt":True,"text":bulka_ap.PENDING}


async def execute(p: dict, v: R.AdsetView) -> dict:
    """Do what was approved. In the bridge's dry run nothing reaches Facebook and the stage stays put."""
    account=p.get("account") or v.account
    bound=bool(providers.bulka_external_id(account) or getattr(v,"bulka_scope",None) or bulka_ap.pending(p))
    if bound and p["action"] not in {"copy_adset","delete_adset"}:
        return await _execute_bulka(p,v)
    if bound:
        try:
            scope=getattr(v,"bulka_scope",None) or bulka_ap.Scope.resolve(account,v.ad_account)
            scope.check()
        except bulka_ap.Unavailable as error:
            return {"ok":False,"blocked":True,"text":str(error)}
    if bulka_ap.waiting(account,v.adset_id,v.campaign_id,p["action"]):
        return {"ok":False,"blocked":True,"text":bulka_ap.PENDING}
    blocked_policy = policy.execution_error(p, v)
    if blocked_policy:
        return {'ok': False, 'blocked': True, 'text': blocked_policy}
    account = p["account"] or v.account
    ad_ids = [x for x in (p.get("ad_id") or "").split(",") if x]
    action = p["action"]
    try:
        if action == 'delete_adset' and p.get('rule') == profit_hold.RULE:
            return await profit_hold.execute_delete(p, v)
        if bound and action=="delete_adset":
            return {"ok":False,"blocked":True,"text":"Одобренное удаление ожидает штатного окна и повторной проверки."}
        if action in ("start_adset", "start_ad"):
            held = profit_hold.start_block_reason(account, [p['adset_id'], *ad_ids])
            if held and not (p.get('rule') == profit_hold.RULE and action == 'start_ad'
                             and getattr(v, 'profit_resume_ready', False)):
                return {'ok': False, 'blocked': True, 'text': held}
            blocked = await _parent_block_reason(v)
            if blocked:
                return {"ok": False, "blocked": True, "text": blocked}
        blocked_policy = policy.execution_error(p, v)
        if blocked_policy:
            return {'ok':False,'blocked':True,'text':blocked_policy}
        writes.require_enabled()
        if action == 'copy_adset':
            n = int(db.jload(p.get('stats'),{}).get('copy_count') or 1)
            reservation = policy.reserve_copy(v,n,confirmed=True)
            try:
                ids,note = await _copy_one(v,n,policy.next_start(v.campaign_id),'autopilot:confirmed-copy',False,confirmed=True,
                                           **({"operation_id":"proposal:"+p["id"]} if bound else {}))
                policy.finish_copy(reservation,ids,dry_run='сухой режим' in note)
            except Exception:
                policy.finish_copy(reservation,[])
                raise
            return {'ok':bool(ids) or 'сухой режим' in note,'text':note or f'Создано копий: {len(ids)}'}
        if action in ("stop_adset", "start_adset"):
            res = await bridge.set_status(account, [p["adset_id"]], "stop" if action == "stop_adset" else "start",
                                          caller="autopilot")
        elif action in ("stop_ad", "start_ad"):
            if not ad_ids:
                return {"ok": False, "text": "не нашёл объявления адсета", "error": "no ads"}
            res = await bridge.set_status(account, ad_ids, "stop" if action == "stop_ad" else "start",
                                          caller="autopilot")
        elif action == "stop_campaign":
            res = await bridge.set_status(account, [p["campaign_id"]], "stop", caller="autopilot")
        else:
            return {"ok": False, "text": f"не умею «{action}»", "error": "unknown action"}
    except writes.WriteDisabled:
        return {"ok": False, "blocked": True, "text": writes.MESSAGE}
    except bridge.BridgeError as e:
        return {"ok": False, "text": "FBTool не выполнил действие", "error": str(e)[:300]}
    if res.get("dry_run"):
        return {"ok": True, "text": f"{R.ACTION_TITLES.get(action)} - сухой режим, в Facebook не отправлено",
                "dry_run": True}
    # FBTool answers 200 the moment it accepts a task; only Facebook's own status says it happened
    kind, ids, want = {"stop_adset": ("adsets", [p["adset_id"]], "PAUSED"),
                       "start_adset": ("adsets", [p["adset_id"]], "ACTIVE"),
                       "stop_ad": ("ads", ad_ids, "PAUSED"), "start_ad": ("ads", ad_ids, "ACTIVE"),
                       "stop_campaign": ("campaigns", [p["campaign_id"]], "PAUSED")}[action]
    ad_account = v.ad_account or (db.one("SELECT ad_account FROM fb_adsets WHERE adset_id=?",
                                         (p["adset_id"],)) or {}).get("ad_account") or ""
    if not await verify(account, ad_account, kind, ids, want):
        return {"ok": False, "text": "FBTool принял команду, но в Facebook статус не изменился - проверьте вручную",
                "error": f"{kind} {ids} не стали {want}"}
    _done(p)
    return {"ok": True, "text": R.ACTION_TITLES.get(action, action) + " - выполнено"}


def _done(p: dict) -> None:
    """The stage an action leads to, once Facebook shows it done."""
    now, action = _iso(_now_msk()), p["action"]
    if action == 'start_adset' and p.get('rule') == 'planned_start':
        db.exe('UPDATE fb_adsets SET launch_at=NULL WHERE adset_id=?',(p['adset_id'],))
    if action == "stop_ad":
        if p.get('stage') in (R.WAIT_APPROVE, R.WAIT_COPIES, R.WAIT_PROFIT):
            policy.freeze_cycle(p['adset_id'], p.get('campaign_id') or '',p.get('policy_version_id'))
        db.exe("UPDATE fb_adsets SET stage=?, ad_paused_at=?, last_ad_status='PAUSED', updated_at=? WHERE adset_id=?",
               (p.get("stage") or R.WAIT_APPROVE, now, now, p["adset_id"]))
        if p.get("stage") == R.WAIT_PROFIT:
            cycle = db.one('SELECT rule_cycle_config FROM fb_adsets WHERE adset_id=?', (p['adset_id'],)) or {}
            frozen = db.jload(cycle.get('rule_cycle_config'), {})
            profit_hold.record_pause(p["adset_id"], now, int(frozen.get('thresholds', {}).get('profit_hold_hours', 72)))
    elif action == "start_ad":
        policy.close_cycle(p["adset_id"])
        db.exe("UPDATE fb_adsets SET stage=?, last_ad_status='ACTIVE', updated_at=? WHERE adset_id=?",
               (p.get("stage") or R.HOOKED, now, p["adset_id"]))
        if p.get('rule') == profit_hold.RULE:
            db.exe('UPDATE fb_adsets SET profit_hold_started_at=NULL,profit_hold_until=NULL,profit_positive_since=NULL '
                   'WHERE adset_id=?', (p['adset_id'],))
    elif action == 'delete_adset' and p.get('rule') == profit_hold.RULE:
        db.exe('UPDATE fb_adsets SET stage=?,deleted_at=?,last_ad_status=\'PAUSED\',updated_at=? WHERE adset_id=?',
               (R.DELETED, now, now, p['adset_id']))
    elif action == "stop_campaign":
        db.exe("UPDATE fb_campaigns SET stopped_reason=?, dup_enabled=0, updated_at=? WHERE campaign_id=?",
               (p["reason"], now, p["campaign_id"]))
    elif p.get("stage"):
        db.exe("UPDATE fb_adsets SET stage=?, updated_at=? WHERE adset_id=?", (p["stage"], now, p["adset_id"]))


INTERRUPTED_AFTER_MIN = 3        # an automatic action takes under a minute: older and still «executing» means a restart
WANT_STATUS = {"stop_adset": "PAUSED", "start_adset": "ACTIVE", "stop_ad": "PAUSED", "start_ad": "ACTIVE"}


async def _recover_interrupted(views: list[R.AdsetView], send: bool = True) -> None:
    """An automatic action cut short by a restart, settled by what the console shows now.

    2026-10-09 14:49: a deploy restarted KT Pilot seconds after a п. 8 stop went to FBTool. The ad set was paused, but
    the record stayed «executing», its stage «new», and nobody got the report. Done in Facebook: finished and
    reported now. Not done: failed, and this same check decides again.
    """
    cutoff = _iso(_now_msk() - timedelta(minutes=INTERRUPTED_AFTER_MIN))
    by_id = {v.adset_id: v for v in views}
    for p in db.q("SELECT * FROM fb_proposals WHERE status='bulka_pending'"):
        marker=bulka_ap.pending(p)
        if not marker:
            continue
        v=by_id.get(p["adset_id"]) or _view_from(p)
        try:
            scope=bulka_ap.Scope.resolve(p["account"],marker.get("cabinet"))
            if not await bulka_ap.reconcile(scope,p,marker):
                continue
            new,message=_settle_bulka(scope,p,marker)
        except bulka_ap.Rejected as error:
            db.exe("UPDATE fb_proposals SET status='failed',executed_at=?,result=?,error=? WHERE id=? AND status='bulka_pending'",
                   (_iso(_now_msk()),str(error),str(error),p["id"]))
            continue
        except bulka_ap.Unavailable:
            continue
        if new:
            journal("auto",v,proposed=R.ACTION_TITLES.get(p["action"]),executed=message,result="ok")
    for p in db.q("SELECT * FROM fb_proposals WHERE status='executing' AND decided_at < ?", (cutoff,)):
        if providers.bulka_external_id(str(p.get("account"))) or bulka_ap.pending(p):
            # A local/external pause alone is not proof this decision executed.
            db.exe("UPDATE fb_proposals SET status='waiting',result=? WHERE id=? AND status='executing'",
                   ("После перезапуска нет квитанции отправки Булки; действие не подтверждено.",p["id"]))
            continue
        v, want = by_id.get(p["adset_id"]), WANT_STATUS.get(p["action"])
        now_status = None
        if v is not None and getattr(v, "live", False) and want:
            now_status = v.status if p["action"].endswith("_adset") else v.ad_status
        if now_status != want:
            db.exe("UPDATE fb_proposals SET status='failed', result='прервано перезапуском', executed_at=? WHERE id=?",
                   (_iso(_now_msk()), p["id"]))
            continue
        _done(p)
        result = R.ACTION_TITLES.get(p["action"], p["action"]) + " - выполнено (подтверждено по консоли после перезапуска)"
        before = _view_from(p)
        d = R.Decision(p["action"], p["rule"], p["reason"], confirm=False, stage=p.get("stage") or "",
                       wait_days=int(p.get("wait_days") or 0))
        db.exe("UPDATE fb_proposals SET status='done', executed_at=?, result=?, text=? WHERE id=?",
               (_iso(_now_msk()), result, R.report_text(before, d, result, True, cfg_for(before)), p["id"]))
        journal("auto", before, proposed=R.ACTION_TITLES.get(p["action"]), needs_confirmation=0, executed=result,
                result="ok", reason=p["reason"])
        v.stage = p.get("stage") or v.stage
        if send and each():
            await _send_proposal(p["id"], buttons=False)


async def verify(account: str, ad_account: str, kind: str, ids: list[str], want: str, tries: int = 4) -> bool:
    """Read the statuses back from the console until Facebook shows what was asked for."""
    if not ad_account:
        return False
    for i in range(tries):
        await asyncio.sleep(3 + 4 * i)
        try:
            got = (await _read_live(account, ad_account)).get(kind) or {}
        except bridge.BridgeError:
            continue
        seen = [str((got.get(x) or {}).get("status") or "").upper() for x in ids]
        if seen and all(s == want for s in seen):
            return True
    return False


def expire_old() -> None:
    """п. 21: «Действие предложено, подтверждение не получено, изменения не внесены»."""
    # a claim left behind by a restart in the middle of an answer goes back to waiting for one
    stuck = _iso(_now_msk() - timedelta(minutes=10))
    db.exe("UPDATE fb_proposals SET status='pending', decided_by=NULL, decided_at=NULL, reply=NULL "
           "WHERE status='answering' AND decided_at < ?", (stuck,))
    # an automatic action cut short by a restart: the next check sees the live status and acts again if needed
    db.exe("UPDATE fb_proposals SET status='failed', result='прервано перезапуском' "
           "WHERE status='executing' AND decided_at < ?", (stuck,))
    # a «Подожди» long past its hours is closed: it no longer holds anything and only lingered in the lists
    db.exe("UPDATE fb_proposals SET status='expired', result=COALESCE(result, 'подождали') WHERE status='held' "
           "AND decided_at < ?", (_iso(_now_msk() - timedelta(hours=2 * HOLD_HOURS)),))
    # a deletion carried out before 2026-10-10 left its «Да» standing as «approved»
    db.exe("UPDATE fb_proposals SET status='done', result='удалён' WHERE action='delete_adset' AND status='approved' "
           "AND adset_id IN (SELECT adset_id FROM fb_adsets WHERE stage=?)", (R.DELETED,))
    # a question about an action the autopilot now takes by itself: it decides at the next check, nobody has to answer
    auto = set(cfg().get("auto_actions") or []) - R.NEVER_AUTO
    for p in db.q("SELECT * FROM fb_proposals WHERE status='pending'"):
        b = policy.binding(p.get('campaign_id') or '')
        if b and policy.mode(p['campaign_id'],p.get('rule_key') or policy.key_for(p),decision=p) == 'confirm':
            continue
        if p["action"] in auto and (not b or policy.mode(p['campaign_id'],p.get('rule_key') or policy.key_for(p),decision=p) == 'auto'):
            db.exe("UPDATE fb_proposals SET status='expired', result=? WHERE id=?",
                   ("больше не нужно: автопилот решает это сам", p["id"]))
    cutoff = _iso(_now_msk() - timedelta(hours=PROPOSAL_TTL_HOURS))
    for p in db.q("SELECT * FROM fb_proposals WHERE status='pending' AND created_at < ?", (cutoff,)):
        db.exe("UPDATE fb_proposals SET status='expired' WHERE id=?", (p["id"],))
        journal("expired", _view_from(p), proposed=R.ACTION_TITLES.get(p["action"]), needs_confirmation=1,
                executed="Действие предложено, подтверждение не получено, изменения не внесены", reason=p["reason"])


# ---------------------------------------------------------------- п. 10, 20: 00:00

async def midnight(campaign_ids: set[str] | None = None) -> dict:
    async with _lock:
        return await _midnight(campaign_ids)


def _first_copy_guard(scope,campaign,adset,proposal_id=None):
    from . import bulka_pilot_operations as operations
    state=db.one("SELECT * FROM fb_adsets WHERE adset_id=? AND account=? AND ad_account=? AND campaign_id=?",
                 (adset,scope.alias,scope.cabinet,campaign)) or {}
    proof=operations.copy_child_proof(scope,campaign,adset)
    if (not proof or not state.get("is_copy") or state.get("stage")!=R.NEW or state.get("deleted_at") or
            not state.get("launch_at") or not state.get("copy_source_id") or state["copy_source_id"]!=proof["source_adset_id"]
            or proof["source_adset_id"]==adset):
        raise bulka_ap.Unavailable("Нет завершённой квитанции подготовки именно этой новой копии.")
    created,ready,due=(profit_hold.parse(raw) for raw in (proof.get("created_at"),proof.get("setup_finished_at"),state["launch_at"]))
    now=profit_hold.utc(_now_msk())
    if (not created or not ready or not due or not created<=ready<=now or not created<=due<=now or
            not bulka_ap._number(proof.get("budget")) or float(proof["budget"])<=0 or
            not bulka_ap._number(state.get("policy_daily_budget")) or float(state["policy_daily_budget"])!=float(proof["budget"])):
        raise bulka_ap.Unavailable("Время подготовки, срок запуска или подтверждённый бюджет копии не совпадают.")
    binding=policy.binding(campaign)
    keys=("version_id","assignment_revision","mode","legacy")
    if (not binding or not proof.get("policy") or binding.get("mode")!="auto" or
            any(binding.get(k)!=proof["policy"].get(k) for k in keys) or not policy.authorized(campaign,binding) or
            policy.context_error(campaign,binding) or policy.direct_error(campaign,"copy",binding,confirmed=policy.copy_approved(state))
            or policy.copy_start_error(state) or profit_hold.source_block_reason(state)):
        raise bulka_ap.Unavailable("Прежний пресет, полномочия или лимиты копирования не подтверждены.")
    ids=db.jdump(list(proof["ads"]))
    prior=db.one("""SELECT 1 WHERE EXISTS(SELECT 1 FROM fb_stats WHERE ad_id IN (SELECT value FROM json_each(?))
                AND (spend>0 OR impressions>0 OR clicks>0 OR leads_fb>0))
            OR EXISTS(SELECT 1 FROM fb_bulka_metrics WHERE ad_id IN (SELECT value FROM json_each(?)) AND
                (CAST(json_extract(metrics,'$.spend') AS REAL)>0 OR CAST(json_extract(metrics,'$.impressions') AS REAL)>0 OR
                 CAST(json_extract(metrics,'$.clicks') AS REAL)>0 OR CAST(json_extract(metrics,'$.leads_fb') AS REAL)>0))
            OR EXISTS(SELECT 1 FROM fb_ads WHERE adset_id=? AND upper(adset_status)='ACTIVE')
            OR EXISTS(SELECT 1 FROM fb_journal WHERE adset_id=? AND (status='ACTIVE' OR spend>0 OR leads>0 OR
                (event IN ('copy_started','midnight') AND COALESCE(result,'')!='ошибка')))
            OR EXISTS(SELECT 1 FROM fb_proposals WHERE adset_id=? AND action='start_adset' AND id!=? AND
                status IN ('executing','answering','bulka_pending','done'))""",(ids,ids,adset,adset,adset,proposal_id or ""))
    if prior or (state.get("last_spend") or 0)>0 or (state.get("last_leads") or 0)>0:
        raise bulka_ap.Unavailable("Найдена прежняя доставка или активация; первый запуск без собственных измерений запрещён.")
    return proof


async def _scheduled_view(scope,campaign,adset,proposal_id=None):
    start=_parse(campaign.get('created_at')) or _now_msk()
    rows,missing,absent=await bulka_ap.stats(scope,_range(start),first_start=True)
    values,_=await _bulka_views(scope,[campaign],observation=(rows,missing))
    measured=next((x for x in values if x.adset_id==adset),None)
    if measured is not None:return measured
    if adset not in absent:
        raise bulka_ap.Unavailable("Собственные показатели копии неполны; отсутствие расходов не подтверждено.")
    cid=campaign["campaign_id"];proof=_first_copy_guard(scope,cid,adset,proposal_id)
    source=next((x for x in values if x.adset_id==proof["source_adset_id"]),None)
    if (not source or source.parent_blocked or R.strict_cpl_exceeded(source,cfg_for(source)) or profit_hold.copy_block_reason(source)):
        raise bulka_ap.Unavailable("Нет достоверных показателей источника или его текущий строгий CPL запрещает запуск копии.")
    source_decision=R.decide(source,cfg_for(source),_now_msk())
    if source_decision and source_decision.action in {"stop_adset","stop_ad","stop_campaign","delete_adset"}:
        raise bulka_ap.Unavailable("Текущие правила требуют ограничить источник копии.")
    tree=source.bulka_live;actual=tree["adsets"].get(adset) or {}
    children={i:x["status"] for i,x in tree["ads"].items() if x.get("adset_id")==adset and x.get("campaign_id")==cid}
    if (tree["campaigns"][cid]["status"]!="ACTIVE" or actual.get("status")!="PAUSED" or actual.get("shown")!="PAUSED" or
            actual.get("campaign_id")!=cid or actual.get("currency")!="USD" or not bulka_ap._number(actual.get("daily_budget"))
            or float(actual["daily_budget"])!=float(proof["budget"]) or not children or children!=proof["ads"]):
        raise bulka_ap.Unavailable("Текущие родитель, дети, бюджет или PAUSED не совпадают с подготовленной копией.")
    activity=await _tracker([campaign],list(children),profit_hold.parse(proof["created_at"]).astimezone(sem.tz()).replace(tzinfo=None),strict=True)
    if any((row.get(k) or 0)>0 for row in activity.values() for k in ("clicks","conversions","sales","sale_revenue")):
        raise bulka_ap.Unavailable("Keitaro уже наблюдал активность этой копии; необходимы собственные показатели Meta.")
    _first_copy_guard(scope,cid,adset,proposal_id)
    view=R.AdsetView(adset_id=adset,account=scope.alias,ad_account=scope.cabinet,campaign_id=cid,name=actual.get("name") or adset,
                     status="PAUSED",campaign_status="ACTIVE",ad_status="ACTIVE" if "ACTIVE" in children.values() else "PAUSED",
                     is_copy=True,stage=R.NEW,daily_budget=float(proof["budget"]))
    view.pristine_copy=proof;view.pristine_source=source;view.bulka_scope=scope;view.bulka_live=tree
    view.ad_ids=sorted(children);view.live=True;view.ad_live=True;view.effective=actual["shown"]
    return view


async def _scheduled_bulka_start(v,d):
    scope=bulka_ap.Scope.resolve(v.account,v.ad_account)
    await bulka_ap.require_write_capability(scope)
    campaign=db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND account=? AND ad_account=? AND managed=1 AND deleted_at IS NULL",
                    (v.campaign_id,v.account,v.ad_account))
    if not campaign:raise bulka_ap.Unavailable("Кампания больше не находится под управлением KT Pilot.")
    fresh=await _scheduled_view(scope,campaign,v.adset_id)
    if not fresh or fresh.status!="PAUSED" or _silenced(fresh,d,_now_msk(),auto=True):
        raise bulka_ap.Unavailable("Плановое включение уже обрабатывается или его состояние изменилось.")
    record=await act(fresh,d,send=False)
    if record.get("status")!="done":
        raise bulka_ap.Unavailable(record.get("result") or "Булка не подтвердила плановое включение.")
    return {"dry_run":False}


async def _midnight(campaign_ids: set[str] | None = None) -> dict:
    """Ad-set-level pauses back on, yesterday's copies started. No confirmation, as the brief says."""
    if not writes.allowed():
        return {"started": 0, "failed": 0, "held": 0, "copies": 0, "blocked": True}
    views = await collect()
    views = [v for v in views if policy.scheduled(v.campaign_id, campaign_ids)]
    plan = R.midnight_restarts(views)
    # п. 11: an ad set whose deletion is waiting for an answer stays paused until somebody decides
    # «Подожди» on the deletion means the same: «сохранить текущий статус» - paused (2026-10-09: switched on at 00:00
    # despite it, the ad set spent $4.56 without a lead)
    waiting = {r["adset_id"] for r in db.q(
        "SELECT p.adset_id FROM fb_proposals p JOIN fb_adsets s ON s.adset_id=p.adset_id WHERE p.action='delete_adset' "
        "AND (p.status='pending' OR (p.status='held' AND s.hold_until > ?))", (_iso(_now_msk()),))}
    plan["held"] += [{"adset_id": v.adset_id, "why": "ждёт решения об удалении"} for v in plan["start"]
                     if v.adset_id in waiting]
    plan["start"] = [v for v in plan["start"] if v.adset_id not in waiting]
    started, failed = [], []
    for v in plan["start"]:
        d = policy.prepare(v, R.Decision('start_adset', 'planned_start', 'Плановое включение по расписанию', confirm=False, stage=R.HOOKED))
        if d is None:
            continue
        if d.confirm:
            await propose(v, d)
            continue
        if profit_hold.start_block_reason(v.account, [v.adset_id]):
            continue
        if _retry_wait(_journal_issue("midnight", v.adset_id, v)):
            plan["held"].append({"adset_id": v.adset_id, "why": "повтор отложен; проверьте ошибку автопилота"})
            continue
        try:
            blocked = await _parent_block_reason(v)
            if blocked:
                plan["held"].append({"adset_id": v.adset_id, "why": blocked})
                continue
            if policy.direct_error(v.campaign_id,'resume',getattr(v,'policy_snapshot',None)):
                continue
            writes.require_enabled()
            bound=providers.bulka_external_id(v.account)
            if bound:
                d.stage=R.HOOKED if v.stage==R.DAY_PAUSED else v.stage
                res=await _scheduled_bulka_start(v,d)
            else:
                res=await bridge.set_status(v.account,[v.adset_id],"start",caller="autopilot:00:00")
            if not bound and not res.get("dry_run") and not await verify(v.account, v.ad_account, "adsets", [v.adset_id], "ACTIVE"):
                raise bridge.BridgeError("FBTool принял команду, но адсет не включился - проверьте вручную")
            started.append((v, res.get("dry_run")))
            if v.is_copy and not res.get('dry_run'):
                db.exe('UPDATE fb_adsets SET launch_at=NULL,updated_at=? WHERE adset_id=?',
                       (_iso(_now_msk()),v.adset_id))
            if v.stage == R.DAY_PAUSED and not res.get("dry_run"):
                db.exe("UPDATE fb_adsets SET stage=?, updated_at=? WHERE adset_id=?", (R.HOOKED, _iso(_now_msk()),
                                                                                       v.adset_id))
            journal("midnight", v, proposed="включить адсет", needs_confirmation=0, executed="включён" +
                    (" (сухой режим)" if res.get("dry_run") else ""), reason="п. 10: включение в 00:00")
        except bridge.BridgeError as e:
            failed.append((v, str(e)))
            journal("midnight", v, proposed="включить адсет", needs_confirmation=0, result="ошибка", error=str(e))
    copies_started = await _start_scheduled_copies(campaign_ids)
    await _report_midnight(started, failed, plan["held"], copies_started)
    return {"started": len(started), "failed": len(failed), "held": len(plan["held"]), "copies": len(copies_started)}


async def _start_scheduled_copies(campaign_ids: set[str] | None = None) -> list[dict]:
    now = _iso(_now_msk())
    out = []
    for s in db.q("SELECT * FROM fb_adsets WHERE is_copy=1 AND launch_at IS NOT NULL AND launch_at <= ?", (now,)):
        approved_copy = policy.copy_approved(s)
        if not policy.scheduled(s['campaign_id'], campaign_ids) or policy.direct_error(s['campaign_id'],'copy',confirmed=approved_copy):
            continue
        if policy.copy_start_error(s):
            continue
        if s.get('stage') == R.WAIT_PROFIT or profit_hold.source_block_reason(s):
            continue
        if s.get("stage") == R.COPY_SETUP_FAILED:
            continue
        if _retry_wait(_journal_issue("copy_started", s["adset_id"])):
            continue
        try:
            v = R.AdsetView(adset_id=s["adset_id"], account=s["account"], ad_account=s["ad_account"],
                            campaign_id=s["campaign_id"])
            if providers.bulka_external_id(v.account):
                campaign=db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND account=? AND ad_account=? AND managed=1 AND deleted_at IS NULL",
                                (v.campaign_id,v.account,v.ad_account))
                if not campaign:continue
                v=await _scheduled_view(bulka_ap.Scope.resolve(v.account,v.ad_account),campaign,v.adset_id)
            d = policy.prepare(v,R.Decision('start_adset','planned_start','Запуск подготовленной копии по расписанию',confirm=False,stage=R.NEW))
            if not d:
                continue
            if d.confirm:
                if not _silenced(v,d,_now_msk()):
                    await propose(v,d)
                continue
            if await _parent_block_reason(v,getattr(v,"bulka_live",None)):
                continue
            if policy.direct_error(s['campaign_id'],'resume') or policy.direct_error(s['campaign_id'],'copy',confirmed=approved_copy) or policy.copy_start_error(s):
                continue
            writes.require_enabled()
            bound=providers.bulka_external_id(s["account"])
            res=(await _scheduled_bulka_start(v,d) if bound else
                 await bridge.set_status(s["account"],[s["adset_id"]],"start",caller="autopilot:copy"))
            if not res.get("dry_run"):
                if not bound and not await verify(s["account"], s["ad_account"], "adsets", [s["adset_id"]], "ACTIVE"):
                    raise bridge.BridgeError("FBTool принял команду, но копия не включилась - проверьте вручную")
                db.exe("UPDATE fb_adsets SET launch_at=NULL, updated_at=? WHERE adset_id=?", (now, s["adset_id"]))
            out.append({**s, "dry_run": res.get("dry_run")})
            journal("copy_started", None, adset_id=s["adset_id"], adset_name=s["name"], campaign_id=s["campaign_id"],
                    is_copy=1, copy_number=s["copy_number"], executed="копия запущена" +
                    (" (сухой режим)" if res.get("dry_run") else ""), reason="п. 15: запуск в 00:00")
        except bridge.BridgeError as e:
            journal("copy_started", None, adset_id=s["adset_id"], campaign_id=s["campaign_id"], result="ошибка", error=str(e))
    return out


async def _report_midnight(started, failed, held, copies, target: int | None = None) -> None:
    from . import notifications
    if not (started or failed or copies) or not (each() or failed):
        return
    if target is None:
        for uid, parts in notifications.partition(started=started, failed=failed, held=held, copies=copies).items():
            await _report_midnight(**parts, target=uid)
        return
    lines = [header('🌙', 'Автопилот FB: запуск', '00:00 МСК · 01:00 Самара')]
    if started:
        lines.append(f"Включены адсеты ({len(started)}): " + ", ".join(esc(v.name or v.adset_id) for v, _ in started))
    if copies:
        lines.append(f"Запущены копии ({len(copies)}): " + ", ".join(esc(c['name'] or c['adset_id']) for c in copies))
    if held:
        lines.append(f"Оставлены выключенными ({len(held)}): " + "; ".join(esc(h['why']) for h in held[:5]))
    if failed:
        lines.append("Не удалось включить: " + ", ".join(esc(v.name or v.adset_id) for v, _ in failed))
        lines.append(details_block([f"{esc(v.name or v.adset_id)}: {esc(redact_text(e, 160))}"
                                    for v, e in failed]))
    if any(d for _, d in started) or any(c.get("dry_run") for c in copies):
        lines.append("<i>Мост в сухом режиме: в Facebook ничего не отправлено.</i>")
    await notifications.send([target], "\n".join(lines))


# ---------------------------------------------------------------- п. 8, 11: 23:00, the deletion review

async def review(campaign_ids: set[str] | None = None) -> dict:
    """Ask about deleting the ad sets that stayed stopped without a late lead, so the answer can come before 03:00.

    Asked in the evening rather than the moment an ad set is stopped: п. 8 gives a stopped ad set the rest of the
    day for a late lead, and п. 11 deletes only what was confirmed, in the 03:00 window.
    """
    async with _lock:
        if not writes.allowed():
            return {"adsets": 0, "proposals": [], "queued": [], "blocked": True}
        views = await collect()
        c, now = cfg(), _now_msk()
        await _renew_deletion_questions(now)
        raised, queued = [], []
        for v in views:
            if not policy.scheduled(v.campaign_id, campaign_ids):
                continue
            if v.stage in (R.TO_DELETE, R.DELETED) or not getattr(v, "live", False):
                continue
            d = policy.prepare(v, R.decide(v, cfg_for(v, c), now, review=True))
            if not d or d.action != "delete_adset" or _silenced(v, d, now, auto=not d.confirm):
                continue
            if not d.confirm:
                queued.append(queue_deletion(v, d)["id"])
                continue
            p = await propose(v, d)
            if p:
                raised.append(p["id"])
        return {"adsets": len(views), "proposals": raised, "queued": queued}


def queue_deletion(v: R.AdsetView, d: R.Decision) -> dict:
    """The owner's «Да» given in advance (2026-10-16) for an ad set that brought nothing at all: it goes into the
    03:00 queue like an approved one, and a lead that turns up before then still takes it out (deletions)."""
    now = _iso(_now_msk())
    pid = secrets.token_hex(5)
    stats = {"spend": v.spend, "leads": v.leads, "leads_fb": v.leads_fb, "sales": v.sales, "revenue": v.revenue,
             "cpl": v.cpl, "profit": v.profit, "roi": v.roi, "status": v.status, "ad_status": v.ad_status}
    db.exe("""INSERT INTO fb_proposals(id, adset_id, ad_id, campaign_id, account, action, rule, reason, text, fingerprint,
              stage, wait_days, stats, status, created_at, decided_at, reply)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'approved',?,?,'автоматически')""",
           (pid, v.adset_id, ",".join(getattr(v, "ad_ids", []) or []), v.campaign_id, v.account, d.action, d.rule,
            d.reason, R.proposal_text(v, d), _fingerprint(v, d), d.stage, d.wait_days, db.jdump(stats), now, now))
    policy.stamp(pid, d)
    db.exe("UPDATE fb_adsets SET stage=?, delete_approved_at=? WHERE adset_id=?", (R.TO_DELETE, now, v.adset_id))
    journal("auto", v, proposed=R.ACTION_TITLES["delete_adset"], needs_confirmation=0, result="ok",
            executed="поставлен в очередь на удаление в 03:00: ни одного лида", reason=d.reason)
    return db.one("SELECT * FROM fb_proposals WHERE id=?", (pid,))


async def _renew_deletion_questions(now: datetime) -> None:
    """п. 11: a deletion nobody answered is asked again the next evening with fresh figures, the ad set paused meanwhile.

    Yesterday's question was still open at 23:00, so it was not asked again, and it expired minutes later at its
    24 hours: 00:00 then switched those ad sets back on (2026-10-10, twelve of them waiting). Closing it here lets the
    review below ask it anew, so a question is open across midnight and the 00:00 restart keeps the ad set paused.
    """
    for old in db.q("SELECT * FROM fb_proposals WHERE status='pending' AND action='delete_adset' AND created_at < ?",
                    (_iso(now - timedelta(hours=12)),)):
        db.exe("UPDATE fb_proposals SET status='expired', result=? WHERE id=?",
               ("задан заново со свежими цифрами", old["id"]))
        journal("expired", _view_from(old), proposed=R.ACTION_TITLES["delete_adset"], needs_confirmation=1,
                executed="Действие предложено, подтверждение не получено, изменения не внесены", reason=old["reason"])
        if old.get("chat_id") and old.get("message_id"):
            try:
                await telegram.edit(old["chat_id"], old["message_id"],
                                    _message(old, "<i>Вопрос задан заново со свежими цифрами - ответьте на новый.</i>"))
            except telegram.TelegramError:
                pass


# ---------------------------------------------------------------- п. 11: 03:00

async def deletions(campaign_ids: set[str] | None = None) -> dict:
    async with _lock:
        return await _deletions(campaign_ids)


async def _deletions(campaign_ids: set[str] | None = None) -> dict:
    """Approved deletions only, figures checked once more first: a late lead cancels the deletion."""
    from . import bot
    if not writes.allowed():
        return {"deleted": 0, "kept": 0, "campaigns": 0, "blocked": True}
    views = {v.adset_id: v for v in await collect()}
    c = cfg()
    done, kept = [], []
    for s in db.q("SELECT * FROM fb_adsets WHERE stage=? AND delete_approved_at IS NOT NULL AND deleted_at IS NULL",
                  (R.TO_DELETE,)):
        v = views.get(s["adset_id"])
        if not policy.scheduled(s['campaign_id'], campaign_ids):
            continue
        latest = db.one("SELECT * FROM fb_proposals WHERE adset_id=? AND action='delete_adset' AND status='approved' ORDER BY created_at DESC LIMIT 1", (s['adset_id'],))
        if latest and providers.bulka_external_id(s["account"]):
            from . import bulka_pilot_operations as operations
            try:
                scope=bulka_ap.Scope.resolve(s["account"],s["ad_account"])
                recovered=await operations.reconcile_delete(scope,"delete:proposal:"+latest["id"],s["campaign_id"],"adsets",s["adset_id"])
            except bridge.BridgeError:
                continue
            if recovered:
                with db.transaction():
                    scope.check()
                    stamp=_iso(_now_msk())
                    db.exe("UPDATE fb_adsets SET stage=?,deleted_at=? WHERE adset_id=? AND account=? AND ad_account=?",
                           (R.DELETED,stamp,s["adset_id"],s["account"],s["ad_account"]))
                    db.exe("UPDATE fb_proposals SET status='done',executed_at=?,result='удалён' WHERE id=? AND status='approved'",(stamp,latest["id"]))
                    journal("deletion",v,adset_id=s["adset_id"],result="ok",executed="Удаление подтверждено квитанцией Булки и актуальным кабинетом")
                done.append({**s,"dry_run":False});continue
        if policy.binding(s['campaign_id']) and (not latest or policy.execution_error(latest, v or _view_from(latest))):
            continue
        if v and v.parent_blocked:
            continue
        parent_view = v or R.AdsetView(adset_id=s["adset_id"], account=s["account"], ad_account=s["ad_account"],
                                      campaign_id=s["campaign_id"])
        try:
            if await _parent_block_reason(parent_view, starting=False):
                continue
        except bridge.BridgeError as e:
            journal("deletion", v, adset_id=s["adset_id"], result="ошибка", error=str(e))
            continue
        why = _keep_reason(v, cfg_for(v, c) if v else c, s["adset_id"])
        if why:
            db.exe("UPDATE fb_adsets SET stage=?, delete_approved_at=NULL WHERE adset_id=?", (R.HOOKED, s["adset_id"]))
            db.exe("UPDATE fb_proposals SET status='cancelled', result=? WHERE adset_id=? AND action='delete_adset' "
                   "AND status='approved'", (why, s["adset_id"]))
            journal("deletion_cancelled", v, reason=f"перед удалением: {why}", executed="удаление отменено")
            kept.append(s)
            continue
        if _retry_wait(_journal_issue("deletion", s["adset_id"], v)):
            continue
        try:
            if policy.binding(s['campaign_id']) and policy.execution_error(latest,parent_view):
                continue
            writes.require_enabled()
            if providers.bulka_external_id(s["account"]) or getattr(v,"bulka_scope",None):
                from . import bulka_pilot_operations as operations
                if v is None or latest is None:
                    raise bulka_ap.Unavailable("Для удаления нужны свежие наблюдения Булки и подтверждённое решение.")
                v=await profit_hold.fresh(v,{})
                if _keep_reason(v,cfg_for(v),v.adset_id):
                    raise bulka_ap.Unavailable("После подтверждения изменились лиды или прибыль.")
                def deletion_guard():
                    current=db.one("SELECT * FROM fb_proposals WHERE id=? AND status='approved'",(latest["id"],))
                    state=db.one("SELECT stage,delete_approved_at FROM fb_adsets WHERE adset_id=?",(v.adset_id,))
                    if (not current or not state or state["stage"]!=R.TO_DELETE or not state["delete_approved_at"]
                            or policy.execution_error(current,v) or not policy.scheduled(v.campaign_id,campaign_ids)):
                        raise bulka_ap.Unavailable("Подтверждение удаления или политика изменились.")
                scope=bulka_ap.Scope.resolve(v.account,v.ad_account)
                async def check_latest_figures():
                    deletion_guard()
                    fresh=await profit_hold.fresh(v,{})
                    if fresh.status!="PAUSED" or _keep_reason(fresh,cfg_for(fresh),fresh.adset_id):
                        raise bulka_ap.Unavailable("Свежие статус, лиды или прибыль отменяют удаление.")
                res=await operations.delete(scope,"delete:proposal:"+latest["id"],v.campaign_id,"adsets",v.adset_id,
                                            deletion_guard,before_execute=check_latest_figures)
            else:
                res = await bridge.delete_objects(s["account"], [s["adset_id"]], caller="autopilot:03:00")
        except bridge.BridgeError as e:
            journal("deletion", v, adset_id=s["adset_id"], result="ошибка", error=str(e))
            continue
        if not res.get("dry_run"):
            if res.get("provider")!="bulka" and not await _adset_gone(s["account"], s["ad_account"], s["adset_id"], s["campaign_id"],
                                                                     getattr(v, "ad_ids", []) if v else []):
                journal("deletion", v, campaign_id=s["campaign_id"], adset_id=s["adset_id"], result="ошибка",
                        error="FBTool принял команду, но удаление адсета в Facebook не подтверждено")
                continue
            db.exe("UPDATE fb_adsets SET stage=?, deleted_at=? WHERE adset_id=?",
                   (R.DELETED, _iso(_now_msk()), s["adset_id"]))
            db.exe("UPDATE fb_proposals SET status='done', executed_at=?, result='удалён' WHERE adset_id=? "
                   "AND action='delete_adset' AND status='approved'", (_iso(_now_msk()), s["adset_id"]))
        journal("deletion", v, adset_id=s["adset_id"], adset_name=s["name"], executed="удалён" +
                (" (сухой режим)" if res.get("dry_run") else ""), reason="п. 11: подтверждённое удаление")
        done.append({**s, "dry_run": res.get("dry_run")})
    try:
        emptied = await delete_empty_campaigns(campaign_ids=campaign_ids)
    except bridge.BridgeError as e:
        journal("campaign_deleted", None, result="ошибка", error=str(e)[:200])
        emptied = []
    if (done or kept or emptied) and each():
        await _report_deletions(done, kept, emptied)
    return {"deleted": len(done), "kept": len(kept), "campaigns": len(emptied)}


async def _adset_gone(account: str, ad_account: str, adset_id: str, campaign_id: str,
                      ad_ids: list[str], tries: int = 4) -> bool:
    """Confirm deletion from the live console; an accepted task and an unreadable table prove nothing."""
    if not ad_account:
        return False
    if providers.bulka_external_id(account):
        snapshot=await bulka_ap.live(bulka_ap.Scope.resolve(account,ad_account))
        target=snapshot["adsets"].get(adset_id)
        return (not target or target.get("status")=="DELETED") and not any(
            r.get("adset_id")==adset_id and r.get("status") not in {"DELETED","ARCHIVED"} for r in snapshot["ads"].values())
    for i in range(tries):
        await asyncio.sleep(3 + 4 * i)
        try:
            live = await _read_live(account, ad_account)
        except bridge.BridgeError:
            continue
        sets, ads = live.get("adsets") or {}, live.get("ads") or {}
        if adset_id in sets:
            if str(sets[adset_id].get("status") or "").upper() in {"DELETED", "ARCHIVED"}:
                return True
            continue
        if any(a in ads for a in ad_ids):
            continue
        if sets or (ad_ids and not ads and campaign_id in (live.get("campaigns") or {})
                    and "adsets" in live and "ads" in live):
            return True
    return False


async def _report_deletions(done, kept, emptied) -> None:
    from . import notifications
    for uid, parts in notifications.partition(done=done, kept=kept, emptied=emptied).items():
        done, kept, emptied = parts['done'], parts['kept'], parts['emptied']
        identity = {
            'done': sorted(str(row.get('adset_id') or '') for row in done),
            'kept': sorted(str(row.get('adset_id') or '') for row in kept),
            'emptied': sorted(str(row.get('campaign_id') or '') for row in emptied),
        }
        key = notifications.signature(identity)
        if notifications.was_sent('autopilot_deletion', key, uid):
            continue
        lines = [header('🗑', 'Автопилот FB: удаление', '03:00 МСК · 04:00 Самара')]
        if done:
            lines.append(f"Удалены ({len(done)}): " + ", ".join(esc(d['name'] or d['adset_id']) for d in done))
        if kept:
            lines.append(f"Удаление отменено: пришли лиды или адсет в плюсе ({len(kept)}): " +
                         ", ".join(esc(k['name'] or k['adset_id']) for k in kept))
        if emptied:
            lines.append(f"Удалены пустые кампании, в них не осталось объявлений ({len(emptied)}): " +
                         ", ".join(esc(_short(c)) for c in emptied))
        if any(d.get("dry_run") for d in done + emptied):
            lines.append("<i>Мост в сухом режиме: в Facebook ничего не отправлено.</i>")
        await notifications.deliver('autopilot_deletion', key, uid, NL.join(lines))


def _keep_reason(v: R.AdsetView | None, c: dict, adset_id: str) -> str:
    """Why an approved deletion must not go ahead after all, or "" to delete."""
    if v is None:
        return ""
    if R.in_profit(v):
        return f"адсет в плюсе: апрувов {v.sales}, прибыль ${v.profit:.2f}, ROI {v.roi}%"
    if R.is_hooked(v, c) and v.leads:
        return f"пришли лиды: {v.leads}, CPL ${v.cpl}"
    auto = db.one("SELECT id FROM fb_proposals WHERE adset_id=? AND action='delete_adset' AND status='approved' "
                  "AND reply='автоматически'", (adset_id,))
    if auto and not R.no_leads(v):            # queued for having no lead at all: a lead since then means ask instead
        return f"пришёл лид (Keitaro {v.leads}, Facebook {v.leads_fb}) - удалять без вопроса больше нельзя"
    return ""


# ---------------------------------------------------------------- campaigns with nothing left in them

EMPTY_CAMPAIGN_MIN_HOURS = 6     # younger, a campaign may simply not be in the statistics yet


def _short(c: dict) -> str:
    return str(c.get("name") or c.get("campaign_name") or c.get("campaign_id") or "").split(" · ")[-1]


async def empty_campaigns() -> list[dict]:
    """Managed campaigns still in Facebook with not one ad set or ad of theirs left in them.

    The 03:00 deletions take away ad sets, never the campaign around them: four «UZ // DemoOffer»
    campaigns hung in the cabinet «Активно» with every ad set deleted. Gone has to be seen, not guessed: the console
    (Facebook as it is) must have come back with its tables for that ad account, the campaign must still be in it,
    and none of the ad sets or ads the statistics or this database ever tied to it may be there.
    """
    now = _now_msk()
    by_account: dict[str, list[dict]] = {}
    for c in managed_campaigns():
        born = _parse(c.get("created_at"))
        if born and now - born >= timedelta(hours=EMPTY_CAMPAIGN_MIN_HOURS) and c.get("ad_account"):
            by_account.setdefault(c["account"], []).append(c)
    out = []
    for account, cs in by_account.items():
        if providers.bulka_external_id(account):
            for cabinet in sorted({str(c["ad_account"]) for c in cs}):
                try:
                    scope=bulka_ap.Scope.resolve(account,cabinet)
                    tree=await bulka_ap.live(scope)
                except bridge.BridgeError:
                    continue
                for c in cs:
                    cid=str(c["campaign_id"])
                    if str(c["ad_account"])!=cabinet or (tree["campaigns"].get(cid) or {}).get("status")!="ACTIVE":
                        continue
                    known=db.q("SELECT adset_id FROM fb_adsets WHERE campaign_id=? AND account=? AND ad_account=?",
                               (cid,account,cabinet))
                    if known and not any(r.get("campaign_id")==cid and r.get("status") not in {"DELETED","ARCHIVED"}
                                         for k in ("adsets","ads") for r in tree[k].values()):
                        out.append({**c,"adsets":[s["adset_id"] for s in known],"bulka_bound_at":scope.bound_at})
            continue
        start = min(_parse(c["created_at"]) for c in cs)
        try:
            rows = (await bridge.stats(account, dates=_range(start))).get("rows", [])
        except bridge.BridgeError:
            continue
        for ad in sorted({str(c["ad_account"]) for c in cs}):
            try:
                live = await bridge.live(account, ad)
            except bridge.BridgeError:
                continue
            camps, sets, ads = (live.get(k) or {} for k in ("campaigns", "adsets", "ads"))
            _remember_parents(camps)
            if not (camps and sets and ads):
                continue        # a console page that came back without its table says nothing about what is gone
            for c in cs:
                cid = str(c["campaign_id"])
                if str(c["ad_account"]) != ad or cid not in camps:
                    continue
                if str((camps[cid] or {}).get("status") or "ACTIVE").upper() != "ACTIVE":
                    continue
                mine = [r for r in rows if str(r.get("campaign_id")) == cid]
                known_sets = {str(r["adset_id"]) for r in mine} | {
                    s["adset_id"] for s in db.q("SELECT adset_id FROM fb_adsets WHERE campaign_id=?", (cid,))}
                known_ads = {str(r["id"]) for r in mine}
                if known_sets and not known_sets & set(sets) and not known_ads & set(ads):
                    out.append({**c, "adsets": sorted(known_sets)})
    return out


async def delete_empty_campaigns(caller: str = "autopilot:03:00", campaign_ids: set[str] | None = None) -> list[dict]:
    """Delete what empty_campaigns() found; a campaign counts as deleted once the console no longer has it."""
    gone = []
    from . import bulka_pilot_operations as operations
    for prior in operations.unrecorded_empty_deletions():
        cid=prior['campaign_id']
        if not policy.scheduled(cid,campaign_ids):continue
        try:
            scope=bulka_ap.Scope.resolve(prior['account'],prior['ad_account'])
            if not await operations.reconcile_delete(scope,"delete:empty:"+cid,cid,"campaigns",cid):continue
        except bridge.BridgeError:
            continue
        with db.transaction():
            scope.check()
            stamp=_iso(_now_msk())
            db.exe("UPDATE fb_campaigns SET managed=0,dup_enabled=0,deleted_at=?,updated_at=? WHERE campaign_id=? AND account=? AND ad_account=?",
                   (stamp,stamp,cid,prior['account'],prior['ad_account']))
            journal("campaign_deleted",None,campaign_id=cid,campaign_name=prior.get("name"),executed="Удаление подтверждено квитанцией Булки и актуальным кабинетом")
        gone.append(prior)
    for c in await empty_campaigns():
        cid, name = str(c["campaign_id"]), c.get("name") or str(c["campaign_id"])
        if not policy.scheduled(cid, campaign_ids) or policy.mode(cid, 'delete_stopped', decision={'action':'delete_adset','confirm':False}) not in ('auto', 'legacy'):
            continue
        if _retry_wait(_journal_issue("campaign_deleted", cid)):
            continue
        why = f"в кампании не осталось объявлений, её адсеты удалены ({len(c['adsets'])})"
        try:
            parent = R.AdsetView(adset_id="", account=c["account"], ad_account=c["ad_account"], campaign_id=cid)
            if await _parent_block_reason(parent,starting=not bool(c.get("bulka_bound_at"))):
                continue
            if policy.binding(cid) and policy.mode(cid,'delete_stopped',decision={'action':'delete_adset','confirm':False}) != 'auto':
                continue
            writes.require_enabled()
            if providers.bulka_external_id(c["account"]) or c.get("bulka_bound_at"):
                from . import bulka_pilot_operations as operations
                def empty_guard():
                    current=db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND account=? AND ad_account=? AND managed=1 AND deleted_at IS NULL",
                                   (cid,c["account"],c["ad_account"]))
                    mode=policy.mode(cid,'delete_stopped',decision={'action':'delete_adset','confirm':False})
                    if not current or not policy.scheduled(cid,campaign_ids) or mode not in ('auto','legacy'):
                        raise bulka_ap.Unavailable("Кампания или правила удаления изменились.")
                scope=bulka_ap.Scope.resolve(c["account"],str(c["ad_account"]))
                if scope.bound_at!=c.get("bulka_bound_at"):
                    raise bulka_ap.Unavailable("Привязка Булки изменилась после проверки пустой кампании.")
                res=await operations.delete(scope,"delete:empty:"+cid,cid,"campaigns",cid,empty_guard)
            else:
                res = await bridge.delete_objects(c["account"], [cid], caller=caller)
        except bridge.BridgeError as e:
            journal("campaign_deleted", None, campaign_id=cid, campaign_name=name, result="ошибка",
                    error=str(e)[:200], reason=why)
            continue
        if res.get("dry_run"):
            journal("campaign_deleted", None, campaign_id=cid, campaign_name=name,
                    executed="удалена (сухой режим)", reason=why)
            gone.append({**c, "dry_run": True})
            continue
        if res.get("provider")!="bulka" and not await _campaign_gone(c["account"], str(c["ad_account"]), cid):
            journal("campaign_deleted", None, campaign_id=cid, campaign_name=name, result="ошибка", reason=why,
                    error="FBTool принял команду, но кампания осталась в кабинете - попробую в следующие 03:00")
            continue
        db.exe("UPDATE fb_campaigns SET managed=0, dup_enabled=0, deleted_at=?, updated_at=? WHERE campaign_id=?",
               (_iso(_now_msk()), _iso(_now_msk()), cid))
        journal("campaign_deleted", None, campaign_id=cid, campaign_name=name, executed="удалена", reason=why)
        gone.append(c)
    return gone


async def _campaign_gone(account: str, ad_account: str, campaign_id: str, tries: int = 4) -> bool:
    if providers.bulka_external_id(account):
        snapshot=await bulka_ap.live(bulka_ap.Scope.resolve(account,ad_account))
        target=snapshot["campaigns"].get(campaign_id)
        return (not target or target.get("status")=="DELETED") and not any(
            r.get("campaign_id")==campaign_id and r.get("status") not in {"DELETED","ARCHIVED"}
            for kind in ("adsets","ads") for r in snapshot[kind].values())
    for i in range(tries):
        await asyncio.sleep(3 + 4 * i)
        try:
            camps = (await _read_live(account, ad_account)).get("campaigns") or {}
        except bridge.BridgeError:
            continue
        if camps and campaign_id not in camps:
            return True
    return False


# ---------------------------------------------------------------- п. 14-19: 14:00

async def copies(campaign_ids: set[str] | None = None, *, legacy_slot: bool = False) -> dict:
    """п. 14-15 at 14:00: the strongest ad sets of campaigns with duplication on are copied; copies wait for 00:00."""
    if not writes.allowed():
        return {"chosen": 0, "copies": 0, "skipped": 0, "ids": [], "blocked": True}
    async with _lock:
        views = await collect()
        views = [
            v for v in views if getattr(v, "live", False)
            and policy.scheduled(v.campaign_id, campaign_ids)
            and (not legacy_slot or policy.scheduled(v.campaign_id, None))
        ]
        if not writes.allowed():
            return {"chosen": 0, "copies": 0, "skipped": 0, "ids": [], "blocked": True}
        auto_duplication(views)
        plan = policy.copy_candidates(views, cfg_for)
        observed = {v.campaign_id for v in views}
        attempted = set()
        try:
            result = await _make_copies(plan, "autopilot:14:00", "14:00 МСК, копии", notify=each(),
                                        attempted_campaigns=attempted)
        except writes.WriteDisabled:
            if campaign_ids is None:
                raise
            return {"blocked": True, "completed_campaign_ids": sorted(attempted)}
        except Exception as error:
            if campaign_ids is None:
                raise
            journal("job_error", executed="copies", error=repr(error)[:300])
            planned = {v.campaign_id for kind in ("chosen", "confirm", "notify") for v in plan.get(kind, [])}
            return {"completed_campaign_ids": sorted((observed - planned) | attempted)}
        return {**result, "completed_campaign_ids": sorted(observed)}


async def copy_now(user_id: int | None = None, per_adset: int = 1) -> dict:
    """A person asked for copies right away: every ad set that passes п. 14 today, copied once, started at 00:00.

    The same selection as 14:00 (leads in Keitaro, CPL within the limit, profitable first), but for every managed
    campaign whether or not its daily duplication is on, and only running ad sets whose status the console confirmed.
    """
    async with _lock:
        if not writes.allowed():
            return {"chosen": 0, "copies": 0, "skipped": 0, "ids": [], "blocked": True}
        views = [v for v in await collect() if getattr(v, "live", False) and v.running
                 and v.stage not in (R.TO_DELETE, R.DELETED)]
        for v in views:
            v.dup_enabled = True
        plan = policy.copy_candidates(views, cfg_for)
        from . import access
        who = access.display_name(access.get_user(user_id) or {"tg_id": user_id}) if user_id else ""
        return await _make_copies(plan, f"copy-now:{user_id or ''}", "копии по запросу" + (f" ({who})" if who else ""),
                                  per_adset=per_adset)


async def copy_now_task(user_id: int | None = None, per_adset: int = 1) -> None:
    """copy_now in the background: a failure is reported, never lost."""
    from . import bot
    try:
        await copy_now(user_id, per_adset)
    except Exception as e:  # noqa: BLE001
        db.audit(user_id, "fb_copy_now_error", {"error": repr(e)[:400]})
        journal("job_error", None, executed="копии по запросу", error=repr(e)[:300])
        from . import notifications
        await notifications.send(notifications.targets({'user_id': user_id}),
                                 header('🔴', 'Автопилот FB: копии не созданы') + '\n' + human_error(e))


async def _make_copies(plan: dict, caller: str, title: str, per_adset: int | None = None,
                       notify: bool = True, attempted_campaigns: set[str] | None = None) -> dict:
    camp_cfg = {x["campaign_id"]: x for x in managed_campaigns()}
    made, report = [], []
    for v in plan.get('confirm',[]) + plan.get('notify',[]):
        b = policy.binding(v.campaign_id)
        if not b:
            continue
        d = R.Decision('copy_adset','copy',f"Копий: {b['config']['scaling']['copies_per_run']}; бюджет каждой: {b['config']['scaling']['copy_budget']}",confirm=True)
        d.copy_count = b['config']['scaling']['copies_per_run']
        d = policy.prepare(v,d)
        await policy.notify(v,notify)
        if d and not _silenced(v,d,_now_msk()):
            if attempted_campaigns is not None:
                attempted_campaigns.add(v.campaign_id)
            await propose(v,d,send=notify)
    midnight_at = _iso(datetime.combine(_now_msk().date() + timedelta(days=1), datetime.min.time()))
    for v in plan["chosen"]:
        blocked_roi = profit_hold.copy_block_reason(v)
        if blocked_roi:
            plan['skipped'].append({'adset_id': v.adset_id, 'why': blocked_roi})
            continue
        bundle = v.bundle or v.adset_id
        if db.one("SELECT adset_id FROM fb_adsets WHERE bundle=? AND stage=?", (bundle, R.COPY_SETUP_FAILED)):
            plan["skipped"].append({"adset_id": v.adset_id, "why": "предыдущая копия не подготовлена - нужна ручная проверка"})
            continue
        if _retry_wait(_journal_issue("copies", v.adset_id, v)):
            plan["skipped"].append({"adset_id": v.adset_id, "why": "повтор копирования отложен после ошибки"})
            continue
        b = policy.binding(v.campaign_id)
        n = per_adset or (b['config']['scaling']['copies_per_run'] if b and not b['legacy'] else int((camp_cfg.get(v.campaign_id) or {}).get("copies_per_day") or 1))
        reservation = None
        try:
            tests = (v.bundle or v.adset_id) not in plan.get("profitable_bundles", set())
            if tests:
                bundle = v.bundle or v.adset_id
                used = int((db.one("SELECT test_copies FROM fb_adsets WHERE adset_id=?", (bundle,)) or {}).get(
                    "test_copies") or v.test_copies)
                n = min(n, max(0, int(cfg_for(v)["max_test_copies"]) - used))
            if n <= 0:
                plan["skipped"].append({"adset_id": v.adset_id, "why": "лимит тестовых копий связки исчерпан"})
                continue
            if b and not b['legacy']:
                current = await profit_hold.fresh(v,{})
                current.dup_enabled = v.dup_enabled
                if not policy.copy_candidates([current],cfg_for)['chosen']:
                    raise ValueError('Свежие данные больше не разрешают копирование')
                v = current
            reservation = policy.reserve_copy(v, n)
            start_at = policy.next_start(v.campaign_id) if b and not b['legacy'] else midnight_at
            writes.require_enabled()
            if attempted_campaigns is not None:
                attempted_campaigns.add(v.campaign_id)
            new_ids, note = await _copy_one(v, n, start_at, caller, tests, operation_id=reservation)
            policy.finish_copy(reservation, new_ids, dry_run='сухой режим' in note)
        except (bridge.BridgeError, keitaro.KeitaroError, ValueError) as e:
            journal("copies", v, result="ошибка", error=str(e)[:300], reason="п. 15")
            report.append((v, n, [], False, f"ошибка FBTool: {str(e)[:160]}"))
            continue
        made += new_ids
        report.append((v, n, new_ids, False, note))
    if notify or any(not ids for _, _, ids, _, _ in report):
        await _report_copies(report, plan, title)
    return {"chosen": len(plan["chosen"]), "copies": len(made), "skipped": len(plan["skipped"]), "ids": made,
            "launch_at": midnight_at}


COPY_WAIT_SECONDS = 240


def _native_pending_reason(v: R.AdsetView) -> str:
    for row in db.q("SELECT value FROM settings WHERE key LIKE 'fb_native_copy:%'"):
        job=db.jload(row['value'],{}) or {}
        if job.get('status')!='done' and job.get('campaign_id')==v.campaign_id and v.adset_id not in job.get('before',[]):
            return 'Результат копирования не подтверждён; автоматический запуск нового адсета заблокирован'
    return ''


async def _create_paused_copies(v,n,inventory,caller,*,confirmed=False):
    """Native copies are born PAUSED; an unknown POST is never replayed."""
    key='fb_native_copy:'+v.adset_id
    old=db.jload(db.get_setting(key),{}) or {}
    if old and old.get('status')!='done':
        raise bridge.BridgeError('Предыдущая копия требует сверки; повторное создание не отправлено')
    state=await bridge.state();fence=await bridge.call('GET','/granted')
    if state.get('ok') is not True or v.account not in {str(a) for a in fence.get('fence',[])}:
        raise bridge.BridgeError('Доступ FBTool к профилю для копирования не подтверждён')
    if state.get('dry_run') is not False:return {'dry_run':True}
    job={'id':secrets.token_hex(12),'status':'preparing','account':v.account,'ad_account':v.ad_account,
         'campaign_id':v.campaign_id,'source':v.adset_id,'before':sorted(inventory['ids']),
         'source_ads':inventory['ads'],'count':n,'ids':[],'created_at':db.now(),'receipts':[]}
    db.set_setting(key,db.jdump(job))
    expected=policy.binding(v.campaign_id)
    try:
        async with meta_graph.profile(v.account) as graph:
            for slot in range(n):
                changed=policy.direct_error(v.campaign_id,'copy',expected,confirmed=confirmed)
                if changed:raise bridge.BridgeError(changed)
                writes.require_enabled()
                current=await bridge.state();granted=await bridge.call('GET','/granted')
                if current.get('ok') is not True or current.get('dry_run') is not False or v.account not in {str(a) for a in granted.get('fence',[])}:
                    raise bridge.BridgeError('Разрешение или режим FBTool изменились')
                job['receipts'].append({'slot':slot,'status':'pending'});db.set_setting(key,db.jdump(job))
                result=await graph.call(v.adset_id+'/copies',method='POST',campaign_id=v.campaign_id,
                    deep_copy=True,status_option='PAUSED',rename_options={'rename_strategy':'NO_RENAME'})
                sid=str(result.get('copied_adset_id') or '')
                if not sid.isdigit() or sid==v.adset_id:raise bridge.BridgeError('Meta не вернула точный ID копии')
                job['ids'].append(sid);job['receipts'][-1].update(status='done',id=sid);db.set_setting(key,db.jdump(job))
                _state(sid,{'campaign_id':v.campaign_id,'account':v.account,'ad_account_id':v.ad_account,'adset_name':v.name},{},_iso(_now_msk()))
                db.exe('UPDATE fb_adsets SET stage=?,is_copy=1,bundle=?,copy_source_id=? WHERE adset_id=?',
                       (R.COPY_SETUP_FAILED,v.bundle or v.adset_id,v.adset_id,sid))
        return {'dry_run':False,'copied_ids':job['ids']}
    except (meta_graph.GraphError,bridge.BridgeError,writes.WriteDisabled) as error:
        job['status']='unknown';db.set_setting(key,db.jdump(job))
        raise bridge.BridgeError(str(error)) from None


async def _native_copy_inventory(v: R.AdsetView) -> dict:
    from . import campaign_copies as C
    try:
        async with meta_graph.profile(v.account) as graph:
            source=await graph.call(v.adset_id,fields=C.ADSET_FIELDS)
            if source.get('account_id')!=v.ad_account or source.get('campaign_id')!=v.campaign_id:
                raise bridge.BridgeError('Meta не подтвердила кабинет и кампанию источника копии')
            sets=(await graph.call(v.campaign_id+'/adsets',fields=C.ADSET_FIELDS,limit=100))['data']
            ads=(await graph.call(v.adset_id+'/ads',fields=C.AD_FIELDS,limit=100))['data']
            ads=[a for a in ads if a.get('status') in ('ACTIVE','PAUSED')]
            if not ads or any(a.get('account_id')!=v.ad_account or a.get('adset_id')!=v.adset_id for a in ads):
                raise bridge.BridgeError('Не подтверждены объявления источника копии')
            posts=await C.resolve_destinations(graph,[a for a in ads if a['status']=='ACTIVE'])
            for ad in ads:
                if ad['status']=='ACTIVE':ad['_copy_destination']=C._destination(ad,posts)
            return {'ids':{s['id'] for s in sets},'ads':{a['id']:a for a in ads}}
    except meta_graph.GraphError as error:
        raise bridge.BridgeError(str(error)) from None


async def _native_copy_rows(v: R.AdsetView, before: set[str], source_ads: dict, wanted: set[str] | None = None) -> tuple[list[str],dict,list[dict]]:
    from . import campaign_copies as C, winner_launches as W
    from urllib.parse import parse_qsl
    try:
        async with meta_graph.profile(v.account) as graph:
            sets=(await graph.call(v.campaign_id+'/adsets',fields=C.ADSET_FIELDS,limit=100))['data']
            sets=[s for s in sets if s['id'] not in before and s.get('source_adset_id')==v.adset_id
                  and s.get('account_id')==v.ad_account and s.get('campaign_id')==v.campaign_id and (wanted is None or s['id'] in wanted)]
            live={'adsets':{},'ads':{},'campaigns':{}};rows=[]
            for s in sets:
                ads=(await graph.call(s['id']+'/ads',fields=C.AD_FIELDS,limit=100))['data']
                ads=[a for a in ads if a.get('status') not in ('DELETED','ARCHIVED')]
                if not ads:continue  # Meta can publish the parent before its copied ads.
                live['adsets'][s['id']]={'status':s['status'],'budget':float(s.get('daily_budget') or 0)/100}
                origins=[a.get('source_ad_id') for a in ads]
                if len(origins)!=len(set(origins)) or set(origins)!=set(source_ads):
                    live['copy_error']='Meta не подтвердила точные исходные объявления копии'
                    continue
                try:
                    posts=await C.resolve_destinations(graph,[a for a in ads if source_ads[a['source_ad_id']]['status']=='ACTIVE'])
                except C.CopyError:
                    live['copy_error']='Не подтверждён адрес перехода в объявлениях копии'
                    continue
                verified=[]
                for a in ads:
                    original=source_ads[a['source_ad_id']];cr=a.get('creative') or {};src=original.get('creative') or {}
                    if a.get('account_id')!=v.ad_account or a.get('adset_id')!=s['id'] or a.get('campaign_id')!=v.campaign_id:
                        live['copy_error']='Объявление копии принадлежит другой иерархии'
                        continue
                    if original['status']=='ACTIVE' and (not W.media_key(src) or W.media_key(cr)!=W.media_key(src)
                            or dict(parse_qsl(cr.get('url_tags') or ''))!=dict(parse_qsl(src.get('url_tags') or ''))
                            or C._destination(a,posts)!=original.get('_copy_destination')):
                        live['copy_error']='Креатив или параметры активного объявления копии изменились'
                        continue
                    verified.append({'id':a['id'],'adset_id':s['id'],'campaign_id':v.campaign_id,
                        'ad_account_id':v.ad_account,'_source_status':original['status']})
                    live['ads'][a['id']]={'status':a['status']}
                rows+=verified
            return sorted(live['adsets']),live,rows
    except meta_graph.GraphError as error:
        raise bridge.BridgeError(str(error)) from None


async def _copy_one(v: R.AdsetView, n: int, midnight_at: str, caller: str, only_tests: bool, *, confirmed: bool = False,
                    existing_ids: list[str] | None = None, operation_id: str | None = None) -> tuple[list[str], str]:
    """Copy one ad set and make sure the copies wait for midnight.

    The copies are found in the live console (what appeared in the ad account since the copy was asked for) - the
    statistics show them tens of minutes later, and a copy nobody paused would spend from the moment it was made.
    A copy that runs is paused at the ad set level and the pause is read back; an ad inside a copy that FBTool left
    paused is switched on now, so that starting the ad set at 00:00 is all it takes.
    """
    expected_policy = policy.binding(v.campaign_id)
    if policy.direct_error(v.campaign_id,'copy',expected_policy,confirmed=confirmed):
        return [], 'Копирование заблокировано текущим пресетом'
    held_roi = profit_hold.copy_block_reason(v)
    if held_roi:
        return [], held_roi
    if providers.bulka_external_id(v.account) or getattr(v,"bulka_scope",None):
        from . import bulka_pilot_operations as operations
        return await operations.copy_adset_flow(v,n,midnight_at,caller,only_tests,expected_policy,
                                                confirmed=confirmed,operation_id=operation_id,existing_ids=existing_ids)
    before = await _read_live(v.account, v.ad_account)
    blocked = await _parent_block_reason(v, before)
    if blocked:
        return [], blocked
    sets_before, ads_before = set(before.get("adsets") or {}), set(before.get("ads") or {})
    native=await _native_copy_inventory(v) if v.adset_id.isdigit() else None
    if native:sets_before|=native['ids']
    if existing_ids:
        if not native or len(existing_ids)!=n or not all(str(i).isdigit() for i in existing_ids):
            raise bridge.BridgeError('Восстановление копии требует точных ID и свежего подтверждения Meta')
        sets_before-=set(existing_ids)
    changed = policy.direct_error(v.campaign_id,'copy',expected_policy,confirmed=confirmed)
    if changed:
        return [], changed
    writes.require_enabled()
    res = ({'dry_run':False,'status':'reconciled'} if existing_ids else await _create_paused_copies(v,n,native,caller,confirmed=confirmed)
           if native else await bridge.copy_adset(v.account,v.adset_id,n,caller=caller))
    if res.get("dry_run"):
        journal("copies", v, executed=f"копий: {n} (сухой режим)", reason="п. 15", needs_confirmation=0)
        return [], "сухой режим: в Facebook не отправлено"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + COPY_WAIT_SECONDS
    new_sets, now = [], {}
    while loop.time() < deadline:
        if not existing_ids:await asyncio.sleep(10)
        if native:
            wanted=set(existing_ids or res.get('copied_ids') or []) or None
            new_sets,now,verified=await _native_copy_rows(v,sets_before,native['ads'],wanted)
            if existing_ids and set(new_sets)!=set(existing_ids):
                raise bridge.BridgeError('Meta не подтвердила происхождение восстанавливаемых копий')
            if len(new_sets)>=n:break
            continue
        try:
            now = await _read_live(v.account, v.ad_account)
        except bridge.BridgeError:
            continue
        candidates = set(now.get('adsets') or {}) - sets_before
        known_rows = (await bridge.stats(v.account,ad_account=v.ad_account)).get('rows') or []
        verified = [row for row in known_rows if str(row.get('campaign_id')) == v.campaign_id
                    and str(row.get('ad_account_id') or '').removeprefix('act_') == v.ad_account.removeprefix('act_')
                    and (not row.get('adset_name') or not v.name or str(row['adset_name']).startswith(v.name))]
        new_sets = sorted(candidates & {str(row['adset_id']) for row in verified})
        if len(new_sets) >= n:
            break
    if len(new_sets) > n:
        return [], 'Появилось больше адсетов, чем заказано: результат копирования требует ручной сверки'
    if not new_sets:
        journal("copies", v, result="ошибка", error=f"копии не появились за {COPY_WAIT_SECONDS // 60} мин",
                reason="п. 15", executed=f"FBTool ответил {res.get('status')}: {str(res.get('body') or '')[:120]}")
        return [], "FBTool принял команду, но копия не появилась - проверю на следующей проверке"
    ids,note=await _prepare_copy_ids(v,new_sets,verified,now,midnight_at,caller,only_tests,expected_policy,confirmed=confirmed)
    if native:
        key='fb_native_copy:'+v.adset_id;job=db.jload(db.get_setting(key),{}) or {}
        if job and (not existing_ids or (len(ids)==job.get('count') and not (set(ids)&set(job.get('before',[]))))):
            job['status']='done' if ids else 'unknown';job['ids']=ids or job.get('ids',[]);db.set_setting(key,db.jdump(job))
    return ids,note


async def _prepare_copy_ids(v,new_sets,verified,now,midnight_at,caller,only_tests,expected_policy,*,confirmed=False):
    # Persist recovery IDs before another external write. Until the pause is proven these copies must never start.
    bundle = v.bundle or v.adset_id
    base = int((db.one("SELECT MAX(copy_number) AS m FROM fb_adsets WHERE bundle=?", (bundle,)) or {}).get("m") or 0)
    stamp = _iso(_now_msk())
    for i, cid in enumerate(new_sets, start=1):
        db.exe("""INSERT INTO fb_adsets(adset_id, campaign_id, account, ad_account, name, bundle, is_copy, copy_number,
                  stage, launch_at, first_seen_at, updated_at) VALUES (?,?,?,?,?,?,1,?,?,?,?,?)
                  ON CONFLICT(adset_id) DO UPDATE SET is_copy=1, bundle=excluded.bundle,
                  copy_number=excluded.copy_number, launch_at=excluded.launch_at""",
               (cid, v.campaign_id, v.account, v.ad_account, f"{v.name} copy", bundle, base + i, R.COPY_SETUP_FAILED,
                None, stamp, stamp))
        db.exe('UPDATE fb_adsets SET copy_source_id=? WHERE adset_id=?', (v.adset_id, cid))
    if only_tests:
        db.exe("UPDATE fb_adsets SET test_copies=COALESCE(test_copies,0)+? WHERE adset_id=?", (len(new_sets), bundle))
    unpaused = [i for i in new_sets if str((now["adsets"].get(i) or {}).get("status")).upper() != "PAUSED"]
    try:
        if unpaused:
            writes.require_enabled()
            await bridge.set_status(v.account, unpaused, "stop", caller=f"{caller}:hold")
            if not await verify(v.account, v.ad_account, "adsets", new_sets, "PAUSED"):
                raise bridge.BridgeError(f"копии {new_sets} не встали на паузу - нужна ручная проверка")
        if now.get('copy_error'):
            raise bridge.BridgeError(now['copy_error'])
        binding = policy.binding(v.campaign_id)
        if binding and not binding['legacy']:
            changed = policy.direct_error(v.campaign_id,'copy',expected_policy,confirmed=confirmed)
            if changed:
                raise bridge.BridgeError(changed)
            amount = binding['config']['scaling']['copy_budget']
            await bridge.set_budget(v.account,v.ad_account,new_sets,'set',amount,caller=f'{caller}:copy-budget')
            budget_live = await _read_live(v.account,v.ad_account)
            if any(abs(float((budget_live.get('adsets',{}).get(cid) or {}).get('budget') or 0)-amount)>0.005 for cid in new_sets):
                raise bridge.BridgeError('Новый бюджет копий не подтверждён; запуск заблокирован')
            for cid in new_sets:
                db.exe('UPDATE fb_adsets SET policy_daily_budget=? WHERE adset_id=?',(amount,cid))
        blocked = await _parent_block_reason(v)
        if blocked:
            raise bridge.BridgeError(blocked)
        verified_ads = {str(row.get('id') or row.get('ad_id')) for row in verified if str(row.get('adset_id')) in new_sets}
        new_ads = sorted(verified_ads)
        desired={str(row['id']):row.get('_source_status','ACTIVE') for row in verified if str(row.get('adset_id')) in new_sets}
        paused_sources=[a for a in new_ads if desired[a]=='PAUSED']
        to_pause=[a for a in paused_sources if str((now['ads'].get(a) or {}).get('status')).upper()!='PAUSED']
        if to_pause:
            changed=policy.direct_error(v.campaign_id,'copy',expected_policy,confirmed=confirmed)
            if changed:raise bridge.BridgeError(changed)
            writes.require_enabled()
            await bridge.set_status(v.account,to_pause,'stop',caller=f'{caller}:preserve-paused-ads')
        if paused_sources and not await verify(v.account,v.ad_account,'ads',paused_sources,'PAUSED'):
            raise bridge.BridgeError('Паузы исходных объявлений не сохранены; копия не готова к запуску')
        off_ads = [a for a in new_ads if desired[a]=='ACTIVE' and str((now["ads"].get(a) or {}).get("status")).upper() == "PAUSED"]
        if off_ads:
            changed = policy.direct_error(v.campaign_id,'copy',expected_policy,confirmed=confirmed)
            if changed:
                raise bridge.BridgeError(changed)
            writes.require_enabled()
            await bridge.set_status(v.account, off_ads, "start", caller=f"{caller}:ads-ready")
    except (bridge.BridgeError, writes.WriteDisabled) as e:
        error = f"Копии {', '.join(new_sets)}: {e}"
        journal("copies", v, result="ошибка", error=error, reason="п. 15", executed="подготовка копий не завершена")
        return [], error
    for cid in new_sets:
        db.exe("UPDATE fb_adsets SET stage=?, launch_at=? WHERE adset_id=?", (R.NEW, midnight_at, cid))
    journal("copies", v, executed=f"создано копий: {len(new_sets)} ({', '.join(new_sets)}), запуск в 00:00",
            reason="п. 15", needs_confirmation=0)
    return new_sets, ""


async def _adsets_of(account: str, campaign_id: str) -> list[str]:
    res = await bridge.stats(account)
    return sorted({str(r["adset_id"]) for r in res.get("rows", []) if str(r.get("campaign_id")) == str(campaign_id)})


async def _report_copies(report, plan, title: str = "14:00 МСК, копии", target: int | None = None) -> None:
    """п. 19: what was copied, from what, with the source's figures and the streak."""
    from . import notifications
    if not report and not plan["skipped"]:
        return
    if target is None:
        for uid, parts in notifications.partition(report=report, skipped=plan['skipped']).items():
            await _report_copies(parts['report'], {**plan, 'skipped': parts['skipped']}, title, uid)
        return
    lines = [header('🧬', 'Автопилот FB: копирование', title)]
    if plan["only_tests"] and report:
        lines.append("<i>Прибыльных адсетов пока нет. Это тестовые копии зацепившихся, не больше 10 на связку.</i>")
    names = {c["campaign_id"]: str(c.get("name") or "").split(" · ")[-1] for c in managed_campaigns()}
    for v, n, ids, dry, note in report:
        streak = (db.one("SELECT unprofitable_streak FROM fb_adsets WHERE adset_id=?", (v.bundle,)) or {})
        cpl = f"${v.cpl:.2f}" if v.cpl is not None else "нет данных"
        lines.append(f"• <b>{esc(names.get(v.campaign_id) or v.campaign_name)}</b>, адсет {esc(v.adset_id)}: "
                     f"копий {len(ids)}{': ' + esc(note) if note else ', запуск в 00:00'}. CPL {cpl}, лидов "
                     f"{v.leads}, апрувов {v.sales}, доход ${v.revenue:.2f}, прибыль ${v.profit:.2f}, ROI "
                     f"{str(v.roi) + '%' if v.roi is not None else 'нет данных'}. "
                     f"Подряд без прибыли: {streak.get('unprofitable_streak') or 0}")
        if ids:
            lines.append("  копии (на паузе до 00:00): " + ", ".join(esc(i) for i in ids))
    for s_ in plan["skipped"][:6]:
        lines.append(f"· {esc(s_['adset_id'])}: {esc(s_['why'])}")
    if not report:
        lines.append("Копировать нечего: ни один адсет не прошёл по CPL.")
    await notifications.send([target], NL.join(lines))


# ---------------------------------------------------------------- the clock

COPY_CHECK_ATTEMPTS = 3
COPY_CHECK_RETRY_MINUTES = 4


def _copy_check_failures(cid: str, now: datetime) -> tuple[int, datetime | None]:
    state = db.jload(db.get_setting(f"fb_copy_check_retry:{cid}"), {})
    if not isinstance(state, dict):
        return 0, None
    count, timestamp = state.get("attempts"), state.get("last_at")
    if type(count) is not int or not 1 <= count <= COPY_CHECK_ATTEMPTS or not isinstance(timestamp, str):
        return 0, None
    last = _parse(timestamp)
    if not last or not timedelta(0) <= now - last < timedelta(hours=1):
        return 0, None
    return count, last


async def _scheduled_copy_check(ids: set[str], now: datetime, *, legacy_slot: bool = False) -> set[str]:
    now_utc = policy._utc(now).replace(tzinfo=None)
    attempts = {}
    for cid in ids:
        count, last = _copy_check_failures(cid, now_utc)
        if count < COPY_CHECK_ATTEMPTS and (
            last is None or now_utc >= last + timedelta(minutes=COPY_CHECK_RETRY_MINUTES * 2 ** (count - 1))
        ):
            attempts[cid] = count + 1
    if not attempts:
        return set()
    due = set(attempts)
    try:
        result = await copies(campaign_ids=due, legacy_slot=legacy_slot)
    except writes.WriteDisabled:
        return set()
    except Exception as error:
        journal("job_error", executed="copies", error=repr(error)[:300])
        result = {}
    completed = due.intersection(result.get("completed_campaign_ids", []))
    if result.get("blocked"):
        return completed
    for cid in due - completed:
        db.set_setting(f"fb_copy_check_retry:{cid}", db.jdump({"attempts": attempts[cid], "last_at": _iso(now_utc)}))
        if attempts[cid] == COPY_CHECK_ATTEMPTS:
            journal("copy_check_unavailable", campaign_id=cid,
                    reason="Не удалось подтвердить данные кампании для планового копирования.")
    return completed


async def _legacy_copy_slot(now: datetime, today: str) -> dict:
    legacy = {row["campaign_id"] for row in managed_campaigns() if policy.scheduled(row["campaign_id"], None)}
    pending = {cid for cid in legacy if db.get_setting(f"policy_job:{cid}:copies") != today}
    completed = await _scheduled_copy_check(pending, now, legacy_slot=True)
    for cid in completed:
        db.set_setting(f"policy_job:{cid}:copies", today)
    return {"blocked": bool(pending - completed)}


def prune_journal(keep_days: int = 14, batch_limit: int = 10000, now: datetime | None = None) -> int:
    """Prune old intermediate 'check' rows from fb_journal while preserving latest and peak spend rows."""
    cutoff = _iso((now or _now_msk()) - timedelta(days=max(1, keep_days)))
    limit = max(1, int(batch_limit))
    cands = db.q(
        "SELECT id, adset_id FROM fb_journal WHERE ts < ? AND event='check' LIMIT ?",
        (cutoff, limit),
    )
    if not cands:
        return 0
    adsets = sorted({r["adset_id"] for r in cands if r.get("adset_id") is not None})
    keep: set[int] = set()
    for i in range(0, len(adsets), 400):
        chunk = adsets[i:i + 400]
        ph = ",".join("?" for _ in chunk)
        for row in db.q(
            f"SELECT MAX(id) AS kid FROM fb_journal WHERE adset_id IN ({ph}) AND event='check' GROUP BY adset_id",
            tuple(chunk),
        ):
            if row["kid"] is not None:
                keep.add(row["kid"])
        for row in db.q(
            f"SELECT id AS kid, MAX(spend) FROM fb_journal WHERE adset_id IN ({ph}) AND event='check' AND spend IS NOT NULL GROUP BY adset_id",
            tuple(chunk),
        ):
            if row["kid"] is not None:
                keep.add(row["kid"])
    del_ids = [r["id"] for r in cands if r["id"] not in keep]
    if not del_ids:
        return 0
    with db.transaction():
        for i in range(0, len(del_ids), 900):
            chunk = del_ids[i:i + 900]
            ph = ",".join("?" for _ in chunk)
            db.exe(f"DELETE FROM fb_journal WHERE id IN ({ph})", tuple(chunk))
    return len(del_ids)


async def tick(now: datetime | None = None) -> None:
    """Called by the scheduler every minute: the half-hourly check and the three daily jobs, each once a day."""
    if not enabled() or not writes.allowed():
        return
    now = now or _now_msk()
    today = f"{now:%Y-%m-%d}"
    if db.get_setting("fb_job_prune_day") != today:
        try:
            deleted = prune_journal(now=now)
            if deleted < 5000:
                db.set_setting("fb_job_prune_day", today)
        except Exception:  # noqa: BLE001
            pass
    for job, (h, m) in JOBS.items():
        key = f"fb_job_{job}_day"
        if (now.hour, now.minute) >= (h, m) and now.hour == h and db.get_setting(key) != today:
            try:
                result = await (_legacy_copy_slot(now, today) if job == "copies" else globals()[job]())
                if not (result or {}).get("blocked"):
                    db.set_setting(key, today)
            except writes.WriteDisabled:
                return
            except Exception as e:  # noqa: BLE001 - a failed job is reported, the loop goes on
                db.audit(None, f"fb_{job}_error", {"error": repr(e)[:400]})
                journal("job_error", None, executed=job, error=repr(e)[:300])
    utc_now = policy._utc(now)
    for job in JOBS:
        ids = {c['campaign_id'] for c in managed_campaigns() if policy.job_due(c['campaign_id'], job, utc_now)}
        if ids:
            try:
                if job == "copies":
                    completed = await _scheduled_copy_check(ids, now)
                else:
                    result = await globals()[job](campaign_ids=ids)
                    completed = set() if (result or {}).get("blocked") else ids
                for cid in completed:
                    policy.mark_job(cid, job, utc_now)
            except Exception as error:
                journal('job_error', executed=job, error=repr(error)[:300])
    try:
        await digest_if_due(now)
    except Exception as e:  # noqa: BLE001 - a failed digest is recorded, the checks go on
        db.audit(None, "fb_digest_error", {"error": repr(e)[:400]})
    every = _check_every()
    for campaign in managed_campaigns():
        b = policy.binding(campaign['campaign_id'])
        if b and not b['legacy'] and b['mode'] != 'paused':
            limits = policy.owner_limits(b['owner_id'])
            every = min(every, max(b['config']['schedule']['check_minutes'], limits.get('min_check_minutes',10)))
    last = _parse(db.get_setting("fb_last_check_at"))
    attempted = _parse(db.get_setting('fb_last_check_attempt_at'))
    if attempted and (last is None or attempted>last):every=min(every,SOON_CHECK_MINUTES)
    cadence=max((v for v in (last,attempted) if v is not None),default=None)
    due_later = db.one("SELECT id FROM fb_proposals WHERE status='later' AND recheck_at <= ?", (_iso(now),))
    if cadence is None or (now - cadence) >= timedelta(minutes=every) or due_later:
        db.set_setting('fb_last_check_attempt_at',_iso(now))
        try:
            result=await check()
            if not (result or {}).get('blocked') and not (result or {}).get('all_unavailable'):
                db.set_setting('fb_last_check_at',_iso(now))
        except Exception as e:  # noqa: BLE001
            db.audit(None, "fb_check_error", {"error": repr(e)[:400]})


# ---------------------------------------------------------------- the digest every 6 hours

def digest_hours() -> int:
    try:
        return max(1, min(24, int(db.get_setting("fb_digest_hours") or DIGEST_HOURS)))
    except ValueError:
        return DIGEST_HOURS


async def digest_if_due(now: datetime | None = None) -> bool:
    """One digest per slot (00:00, 06:00, 12:00, 18:00 МСК with 6 hours), a few minutes after the slot begins."""
    if each():
        return False
    now = now or _now_msk()
    h = digest_hours()
    slot = now.replace(hour=now.hour - now.hour % h, minute=0, second=0, microsecond=0)
    key = f"{slot:%Y-%m-%d %H}"
    if now < slot + timedelta(minutes=DIGEST_DELAY_MIN) or db.get_setting("fb_digest_slot") == key:
        return False
    from . import bot, notifications
    campaigns = db.q('SELECT * FROM fb_campaigns')
    recipients = notifications.partition(campaigns=campaigns)
    if not recipients:
        recipients = {uid: {} for uid in notifications.administrators()}
    delivered = True
    sent_any = False
    for uid in sorted(recipients):
        if db.get_setting(f'fb_digest_slot:{uid}') == key:
            sent_any = sent_any or db.get_setting(f'fb_digest_sent_slot:{uid}') == key
            continue
        since = (_parse(db.get_setting(f'fb_digest_last_at:{uid}')) or
                 _parse(db.get_setting('fb_digest_last_at')) or now - timedelta(hours=h))
        error_keys = []
        text = digest_text(since, now, user_id=uid, error_keys=error_keys)
        if text:
            sent, _ = await notifications.deliver(
                'autopilot_digest', key, uid, text,
                [[bot.open_button(True, 'Открыть автопилот', 'autopilot')]])
            if not sent:
                db.audit(uid, 'fb_digest_unsent', {'slot': key})
                delivered = False
                continue
            for error_key in error_keys:
                notifications.record('autopilot_error', error_key, uid, 'sent')
        db.set_setting(f'fb_digest_slot:{uid}', key)
        db.set_setting(f'fb_digest_last_at:{uid}', _iso(now))
        if text:
            db.set_setting(f'fb_digest_sent_slot:{uid}', key)
            sent_any = True
    if not delivered:
        return False
    db.set_setting("fb_digest_slot", key)
    db.set_setting("fb_digest_last_at", _iso(now))
    return sent_any


DIGEST_GROUPS = [
    ("остановить адсет", "⏸ Остановлены адсеты"), ("включить адсет", "▶ Включены адсеты"),
    ("остановить объявление", "⏸ Остановлены объявления, ждём апрув"),
    ("включить объявление", "▶ Включены объявления, пришёл апрув"),
    ("остановить кампанию", "⏹ Кампании на паузе"), ("удалить адсет", "🗑 Одобрено удаление в 03:00"),
]
DIGEST_LIST = 6


def _error_operation(row: dict) -> str:
    if row.get('proposed'):
        return str(row['proposed'])
    if row.get('executed'):
        return str(row['executed'])
    return {
        'midnight': 'Запуск в 00:00 МСК',
        'copy_started': 'Запуск копии в 00:00 МСК',
        'deletion': 'Удаление адсета',
        'campaign_deleted': 'Удаление кампании',
        'copies': 'Копирование',
        'live_unavailable': 'Получение статусов FB',
        'profit_hold_error': 'Проверка ROI',
        'fb_deletions_error': 'Удаление в FB',
    }.get(row.get('event'), str(row.get('event') or 'Операция'))


def _error_signature(row: dict) -> tuple[str, str, str]:
    operation = _error_operation(row)
    raw = str(row.get('error') or row.get('executed') or row.get('result') or 'Неизвестная ошибка')
    normalized = re.sub(r'https?://\S+', '<url>', raw.lower())
    normalized = re.sub(r'\b\d{4,}\b', '<id>', normalized)
    normalized = re.sub(r'\s+', ' ', normalized).strip()
    from . import notifications
    key = notifications.signature([row.get('event'), operation, normalized])
    return key, operation, redact_text(raw, 140)


def _fresh_errors(rows: list[dict], user_id: int | None) -> list[tuple[str, str, str, int]]:
    from . import notifications
    grouped = {}
    for row in rows:
        if not (row.get('error') or row.get('result') == 'ошибка'
                or row.get('event') in {'job_error', 'live_unavailable', 'profit_hold_error', 'fb_deletions_error',
                                        'collection_unavailable', 'linked_leads_unavailable'}):
            continue
        key, operation, raw = _error_signature(row)
        if user_id is not None and notifications.was_sent('autopilot_error', key, user_id, hours=24):
            continue
        if key in grouped:
            previous = grouped[key]
            grouped[key] = (*previous[:3], previous[3] + 1)
        else:
            grouped[key] = (key, operation, raw, 1)
    return sorted(grouped.values(), key=lambda item: (item[1], item[0]))


def digest_text(since: datetime, until: datetime, user_id: int | None = None,
                error_keys: list[str] | None = None) -> str:
    """What the autopilot did since the last digest, and how the managed ad sets moved, from the journal."""
    names = _adset_labels()
    a, b = _iso(since), _iso(until)
    rows = db.q("SELECT * FROM fb_journal WHERE ts > ? AND ts <= ? AND event <> 'check' ORDER BY id", (a, b))
    from . import notifications

    def visible(row):
        return user_id is None or user_id in notifications.targets(row)

    rows = [r for r in rows if visible(r)]

    def who(r: dict) -> str:
        return esc(names.get(r.get("adset_id") or "") or r.get("adset_name") or r.get("adset_id") or "")

    def figures(r: dict) -> str:
        cpl = f", CPL ${float(r['cpl']):.2f}" if r.get("cpl") else ""
        sales = f", апрувов {r['sales']}" if r.get("sales") else ""
        return f"${float(r.get('spend') or 0):.2f}, лидов {int(r.get('leads') or 0)}{cpl}{sales}"

    def listed(items: list[str]) -> str:
        more = f" и ещё {len(items) - DIGEST_LIST}" if len(items) > DIGEST_LIST else ""
        return "; ".join(items[:DIGEST_LIST]) + more

    lines = []
    acted = [r for r in rows if r["event"] in ("auto", "answer")]
    for title, label in DIGEST_GROUPS:
        ok = [r for r in acted if r.get("proposed") == title and r.get("result") == "ok"]
        if ok:
            lines.append(f"{label} ({len(ok)}): " + listed([f"{who(r)} - {figures(r)}" for r in ok]))
    started = [r for r in rows if r["event"] == "midnight" and r.get("result") != "ошибка"]
    copies_on = [r for r in rows if r["event"] == "copy_started" and r.get("result") != "ошибка"]
    if started or copies_on:
        lines.append(f"🌙 00:00: включено адсетов {len(started)}, запущено копий {len(copies_on)}")
    deleted = [r for r in rows if r["event"] == "deletion" and str(r.get("executed") or "").startswith("удалён")]
    if deleted:
        lines.append(f"🗑 Удалены в 03:00 ({len(deleted)}): " + listed([who(r) for r in deleted]))
    kept = [r for r in rows if r["event"] == "deletion_cancelled"]
    if kept:
        lines.append(f"↩ Удаление отменено - пришли лиды или адсет в плюсе ({len(kept)}): " +
                     listed([who(r) for r in kept]))
    emptied = [r for r in rows if r["event"] == "campaign_deleted" and r.get("executed") == "удалена"]
    if emptied:
        lines.append(f"🗑 Удалены пустые кампании, объявлений не осталось ({len(emptied)}): " +
                     listed([esc(_short(r)) for r in emptied]))
    made = [r for r in rows if r["event"] == "copies" and str(r.get("executed") or "").startswith("создано")]
    if made:
        lines.append(f"🧬 Копии, старт в 00:00 ({len(made)}): " + listed([f"с {who(r)} - {figures(r)}" for r in made]))
    by_hand = [r for r in rows if r["event"] == "manual_pause"]
    if by_hand:
        lines.append(f"✋ Объявления остановлены вручную, ждём апрув ({len(by_hand)}): " +
                     listed([f"{who(r)} - {figures(r)}" for r in by_hand]))
    dup_on = [r for r in rows if r["event"] == "duplication_on" and r.get("reason") == AUTO_DUP]
    if dup_on:
        lines.append(f"🧬 Копии в 14:00 включены сами - кампания в плюсе ({len(dup_on)}): " +
                     listed([esc(_short(r)) for r in dup_on]))
    taken = [r for r in rows if r["event"] == "managed"]
    if taken:
        lines.append(f"➕ Взяты в управление кампаний: {len(taken)}")
    proposals = [r for r in rows if r['event'] == 'proposal']
    if proposals:
        lines.append(f"📝 Нужны решения ({len(proposals)}): " +
                     listed([f"{who(r)}: {esc(r.get('proposed') or '')}" for r in proposals]))
    fresh_errors = _fresh_errors(rows, user_id)

    # the movement over the period, from each ad set's last check before it and its last check now
    now_rows = [r for r in _last_checks(b) if visible(r)]
    then = {r["adset_id"]: r for r in _last_checks(a) if visible(r)}
    d_spend = sum(max(0.0, float(r.get("spend") or 0) - float((then.get(r["adset_id"]) or {}).get("spend") or 0))
                  for r in now_rows)
    d_leads = sum(max(0, int(r.get("leads") or 0) - int((then.get(r["adset_id"]) or {}).get("leads") or 0))
                  for r in now_rows)
    d_sales = sum(max(0, int(r.get("sales") or 0) - int((then.get(r["adset_id"]) or {}).get("sales") or 0))
                  for r in now_rows)
    if not lines and not fresh_errors and not notifications.allowed(user_id, 'notify_autopilot_empty'):
        return ""
    if error_keys is not None:
        error_keys.extend(key for key, _, _, _ in fresh_errors if key not in error_keys)
    running = [r for r in now_rows if str(r.get("status") or "").upper() == "ACTIVE"]
    slot = (f"{since + timedelta(hours=1):%H:%M}-{until + timedelta(hours=1):%H:%M} Самара "
            f"({since:%H:%M}-{until:%H:%M} МСК)")
    metrics = (f"Расход ${d_spend:.2f} · лидов +{d_leads}" +
               (f" · CPL ${d_spend / d_leads:.2f}" if d_leads else "") +
               f" · апрувов +{d_sales}\nРаботает адсетов: {len(running)}")
    head = [header('📋', 'Автопилот FB', slot), metrics]
    best = sorted([r for r in running if int(r.get("leads") or 0) and r.get("cpl")],
                  key=lambda r: (-int(r.get("sales") or 0), float(r["cpl"])))[:3]
    tail = ["Лучшие сейчас: " + "; ".join(f"{who(r)} - {figures(r)}" for r in best)] if best else []
    body = lines or ["Действий не было."]
    if fresh_errors:
        body += ['', section('Ошибки', [
            f"⚠️ {esc(operation)}: {esc(raw)}" + (f" (×{count})" if count > 1 else '')
            for _, operation, raw, count in fresh_errors])]
    return NL.join(head + [''] + body + ([''] + tail if tail else [])).replace('-', '-')


def _last_checks(until: str) -> list[dict]:
    """Each managed, not deleted ad set's last check up to a moment."""
    return db.q("""SELECT j.* FROM fb_journal j JOIN fb_adsets s ON s.adset_id=j.adset_id
                   WHERE j.id IN (SELECT MAX(id) FROM fb_journal WHERE event='check' AND ts <= ? GROUP BY adset_id)
                   AND COALESCE(s.stage,'') <> ?""", (until, R.DELETED))


def _adset_labels() -> dict[str, str]:
    """«01 yaz_ree · адсет 2»: the campaign's short name and the ad set's number, as the Mini App shows them."""
    camps = {c["campaign_id"]: str(c.get("name") or c["campaign_id"]).split(" · ")[-1]
             for c in db.q("SELECT campaign_id, name FROM fb_campaigns")}
    out, n_in = {}, {}
    for s in db.q("SELECT adset_id, campaign_id, is_copy, copy_number FROM fb_adsets "
                  "ORDER BY campaign_id, is_copy, adset_id"):
        if s.get("is_copy"):
            label = f"копия {s.get('copy_number') or ''}".strip()
        else:
            n_in[s["campaign_id"]] = n_in.get(s["campaign_id"], 0) + 1
            label = f"адсет {n_in[s['campaign_id']]}"
        out[s["adset_id"]] = f"{camps.get(s['campaign_id'], s['campaign_id'])} · {label}"
    return out


# ---------------------------------------------------------------- what the bot and the Mini App show

STATUS_ICON = {"ACTIVE": "▶", "PAUSED": "⏸", "ADSET_PAUSED": "⏸", "CAMPAIGN_PAUSED": "⏸", "DELETED": "✖"}


def status_text(duplication: bool = False) -> str:
    """/status and /dup: every managed campaign, its ad sets with the last check's figures, what comes next."""
    ov = overview()
    camps = [c for c in ov["campaigns"] if c["managed"]]
    if not camps:
        return "Под автопилотом пока ни одной кампании. Запуск - /launch."
    lines = [f"🤖 <b>Автопилот FB</b> · {'работает' if ov['enabled'] else 'выключен'}"]
    for c in camps:
        sets = [s for s in ov["adsets"] if s["campaign_id"] == c["campaign_id"] and s.get("stage") != R.DELETED]
        spend = sum(float(s.get("spend") or 0) for s in sets)
        leads = sum(int(s.get("leads") or 0) for s in sets)
        head = f"\n<b>{esc(c['name'] or c['campaign_id'])}</b> · ${spend:.2f}, лидов {leads}"
        if leads:
            head += f", CPL ${spend / leads:.2f}"
        lines.append(head)
        if duplication:
            lines.append("дублирование в 14:00: " + (f"включено, копий в день {c['copies_per_day']}"
                                                     if c["dup_enabled"] else "выключено"))
            continue
        for s in sets:
            label = s.get("label") or s["adset_id"]
            cpl = f" · CPL ${float(s['cpl']):.2f}" if s.get("cpl") else ""
            lines.append(f"{STATUS_ICON.get(str(s.get('status') or '').upper(), '·')} {esc(label)} · "
                         f"${float(s.get('spend') or 0):.2f} · лидов {int(s.get('leads') or 0)}{cpl}")
    pending = sum(1 for p in ov["proposals"] if p["status"] == "pending")
    lines.append("")
    if pending:
        lines.append(f"Ждут вашего ответа: {pending} - /proposals")
    nxt = _parse(ov.get("next_check_at"))
    lines.append(f"Следующая проверка в {nxt:%H:%M} МСК." if nxt else "")
    if duplication:
        lines.append("Включить или выключить дублирование - в приложении, на экране автопилота.")
    return "\n".join(x for x in lines if x is not None).strip()


# ---------------------------------------------------------------- what the Mini App shows

def overview() -> dict:
    from . import launches
    creative_names = launches.creative_names_by_campaign()
    camps = db.q("SELECT * FROM fb_campaigns ORDER BY managed DESC, created_at DESC")
    adsets = db.q("SELECT * FROM fb_adsets ORDER BY campaign_id, is_copy, copy_number")
    props = db.q("SELECT * FROM fb_proposals WHERE status IN ('pending','approved','later') ORDER BY created_at DESC")
    jr = db.q("SELECT * FROM fb_journal WHERE event <> 'check' ORDER BY id DESC LIMIT 60")
    last_checks = db.q("SELECT * FROM fb_journal WHERE event='check' ORDER BY id DESC LIMIT 30")
    issues = [issue for row in db.q("SELECT DISTINCT fingerprint FROM fb_proposals WHERE status='failed'")
              if (issue := _failed_attempts(row["fingerprint"]))]
    for event in SCHEDULED_ACTIONS:
        column = "campaign_id" if event == "campaign_deleted" else "adset_id"
        if column not in {"campaign_id", "adset_id"}:
            continue
        for row in db.q(f"SELECT DISTINCT {column} AS entity_id FROM fb_journal WHERE event=? AND "
                        "(result='ошибка' OR error IS NOT NULL)", (event,)):
            issue = _journal_issue(event, row["entity_id"])
            if issue:
                issues.append(issue)
    grouped = {}
    for issue in sorted(issues, key=lambda i: i["last_at"] or ""):
        key = (issue["entity_id"], issue["action"])
        previous = grouped.get(key)
        if previous:
            issue["attempts"] += previous["attempts"]
            issue["manual_required"] = issue["manual_required"] or previous["manual_required"]
            issue["last_success"] = max(issue["last_success"] or "", previous["last_success"] or "") or None
        grouped[key] = issue
    issues = sorted(grouped.values(), key=lambda i: i["last_at"] or "", reverse=True)
    recent_failures = db.one("SELECT COUNT(*) AS n FROM fb_journal WHERE ts >= ? AND "
                             "(result='ошибка' OR error IS NOT NULL)",
                             (_iso(_now_msk() - timedelta(days=1)),))["n"]
    # each ad set's figures as the last check saw them: spend, both lead counts, CPL, approves, live status
    latest = {r["adset_id"]: r for r in db.q(
        "SELECT * FROM fb_journal WHERE id IN (SELECT MAX(id) FROM fb_journal WHERE event='check' GROUP BY adset_id)")}
    parents = db.jload(db.get_setting("fb_parent_status"), {}) or {}
    effective_every=_check_every()
    for c in camps:
        monitor=db.jload(db.get_setting(f"fb_monitor:{c['account']}:{c['ad_account']}"),{}) or {}
        successful=_parse(monitor.get('last_success_at'))
        stale=successful is None or _now_msk()-successful>timedelta(minutes=max(2*_check_every()+5,35))
        c['monitoring']={**monitor,'available':bool(monitor.get('available')) and not stale,'stale':stale}
        if stale and not c['monitoring'].get('error'):
            c['monitoring']['error']='Ожидается свежая полная проверка Meta и Keitaro'
        policy_view = R.AdsetView(adset_id='', account=c['account'], ad_account=c['ad_account'], campaign_id=c['campaign_id'])
        policy_cfg = cfg_for(policy_view)
        c['rule_policy'] = policy.binding(c['campaign_id'])
        if c.get('managed') and c['rule_policy'] and not c['rule_policy']['legacy'] and c['rule_policy']['mode']!='paused':
            limits=policy.owner_limits(c['rule_policy']['owner_id'])
            effective_every=min(effective_every,max(c['rule_policy']['config']['schedule']['check_minutes'],limits.get('min_check_minutes',10)))
        c['profit_hold_policy'] = ({'min_leads': int(policy_cfg.get('profit_hold_min_leads') or 13),
                                    'hours': int(policy_cfg.get('profit_hold_hours') or 72)}
                                   if profit_hold.enabled(policy_view, policy_cfg) else None)
        parent = parents.get(c["campaign_id"]) or {}
        c["campaign_status"] = parent.get("status")
        if c.get("managed") and parent.get("status") and parent["status"] != "ACTIVE":
            view = R.AdsetView(adset_id="", campaign_id=c["campaign_id"], campaign_status=parent["status"])
            issues.append({"entity_id": c["campaign_id"], "campaign_id": c["campaign_id"], "adset_id": None,
                           "action": "parent_campaign_paused", "attempts": 0, "last_error": view.blocked_reason,
                           "last_at": parent.get("at"), "last_success": None, "manual_required": True,
                           "next_retry_at": None})
    n_in: dict[str, int] = {}
    for s in sorted(adsets, key=lambda x: (str(x["campaign_id"]), int(x.get("is_copy") or 0), str(x["adset_id"]))):
        r = latest.get(s["adset_id"]) or {}
        s["creative_name"] = creative_names.get(s["campaign_id"])
        s['profit_hold_source_reason'] = profit_hold.source_block_reason(s)
        s["ad_status"] = s.get("last_ad_status")
        s.update({k: r.get(k) for k in ("status", "spend", "leads", "leads_fb", "cpl", "sales", "revenue", "profit",
                                        "roi")})
        parent_status = (parents.get(s["campaign_id"]) or {}).get("status") or "ACTIVE"
        s["campaign_status"] = parent_status
        s["blocked_reason"] = R.AdsetView(adset_id=s["adset_id"], campaign_id=s["campaign_id"],
                                          status=s.get("status") or "ACTIVE", campaign_status=parent_status).blocked_reason
        # the three ad sets of a 1-3-1 share one name in Facebook; people tell them apart by number
        if s.get("is_copy"):
            s["label"] = f"копия {s.get('copy_number') or ''}".strip()
        else:
            n_in[s["campaign_id"]] = n_in.get(s["campaign_id"], 0) + 1
            s["label"] = f"адсет {n_in[s['campaign_id']]}"
    return {"enabled": enabled(), "campaigns": camps, "adsets": adsets, "proposals": props, "journal": jr,
            "check_every_min": effective_every, "nominal_check_every_min": int(db.get_setting("fb_check_every_min") or 30),
            "check_soon": db.setting_bool("fb_check_soon"), "recent_failures": recent_failures, "issues": issues,
            "next_check_at": _iso((_parse(db.get_setting("fb_last_check_at")) or _now_msk())
                                  + timedelta(minutes=effective_every)),
            "checks": last_checks, "last_check_at": db.get_setting("fb_last_check_at"), "rules": cfg(),
            "jobs": {j: db.get_setting(f"fb_job_{j}_day") for j in JOBS}}

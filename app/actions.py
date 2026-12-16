"""Tracker and FB changes: plan -> preview -> confirm -> check version -> apply -> verify -> log -> rollback.

The AI never calls this module to apply anything: it can only create a plan (status 'pending').
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone

from . import bulka, cabinets, db, keitaro, writes
from . import semantics as sem
from .access import Scope, scope_for

TTL_HOURS = 24
ROLLBACK_DAYS = 7
MAX_BULK = 5


class ActionError(Exception):
    pass


class RollbackAccessDenied(ActionError):
    pass


def _fp(obj) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _offers_fp(offers: list[dict]) -> str:
    return _fp(sorted((int(o["offer_id"]), int(o.get("share") or 0), str(o.get("state") or "active")) for o in offers))


def get(action_id: str) -> dict | None:
    a = db.one("SELECT * FROM actions WHERE id=?", (action_id,))
    if a:
        for k in ("payload", "before", "after"):
            a[k] = db.jload(a[k], {})
    return a


def _save(a: dict) -> dict:
    db.exe("""INSERT INTO actions(id, kind, status, risk, created_by, approved_by, applied_by, entity_type, entity_id,
              campaign_id, group_id, title, reason, payload, before, after, fingerprint, chat_id, message_id, conv_id,
              created_at, updated_at, applied_at, error, rollback_of)
              VALUES (:id,:kind,:status,:risk,:created_by,:approved_by,:applied_by,:entity_type,:entity_id,:campaign_id,
              :group_id,:title,:reason,:payload,:before,:after,:fingerprint,:chat_id,:message_id,:conv_id,:created_at,
              :updated_at,:applied_at,:error,:rollback_of)
              ON CONFLICT(id) DO UPDATE SET status=excluded.status, approved_by=excluded.approved_by,
              applied_by=excluded.applied_by, after=excluded.after, updated_at=excluded.updated_at,
              applied_at=excluded.applied_at, error=excluded.error, chat_id=excluded.chat_id,
              message_id=excluded.message_id""",
           {**{k: a.get(k) for k in ("id", "kind", "status", "risk", "created_by", "approved_by", "applied_by",
                                      "entity_type", "entity_id", "campaign_id", "group_id", "title", "reason",
                                      "fingerprint", "chat_id", "message_id", "conv_id", "created_at", "applied_at",
                                      "error", "rollback_of")},
            "payload": db.jdump(a.get("payload") or {}), "before": db.jdump(a.get("before") or {}),
            "after": db.jdump(a.get("after") or {}), "updated_at": db.now()})
    return get(a["id"])


def _new(kind: str, scope: Scope, **kw) -> dict:
    return {"id": secrets.token_hex(4), "kind": kind, "status": "pending", "risk": kw.pop("risk", "low"),
            "created_by": scope.user_id, "approved_by": None, "applied_by": None, "created_at": db.now(),
            "applied_at": None, "error": None, "rollback_of": kw.pop("rollback_of", None), "chat_id": None,
            "message_id": None, "conv_id": kw.pop("conv_id", None), "after": {}, **kw}


async def _campaign_checked(scope: Scope, campaign_id: int) -> dict:
    camp = (await keitaro.campaign_map()).get(int(campaign_id))
    if not camp:
        raise ActionError(f"Кампания #{campaign_id} не найдена")
    if not scope.allows_group(camp.get("group_id")):
        raise ActionError("Эта кампания не в вашей зоне доступа")
    return camp


async def _find_stream(stream_id: int) -> tuple[dict, dict]:
    st = await keitaro.stream(int(stream_id))
    if not st or not st.get("campaign_id"):
        raise ActionError(f"Поток #{stream_id} не найден")
    camp = (await keitaro.campaign_map()).get(int(st["campaign_id"])) or {}
    return st, camp


def distribute(weights: list[float], total: int) -> list[int]:
    """Split an integer total proportionally to weights (largest remainder). Zero weights -> equal split."""
    n = len(weights)
    if n == 0:
        return []
    w = [max(0.0, float(x or 0)) for x in weights]
    if sum(w) <= 0:
        w = [1.0] * n
    raw = [x * total / sum(w) for x in w]
    floors = [int(x) for x in raw]
    order = sorted(range(n), key=lambda i: raw[i] - floors[i], reverse=True)
    for i in order[: total - sum(floors)]:
        floors[i] += 1
    return floors


def normalize_shares(offers: list[dict]) -> list[dict]:
    """Active offers get integer shares summing to 100; disabled get 0."""
    act = [o for o in offers if o.get("state", "active") == "active"]
    shares = dict(zip((id(o) for o in act), distribute([o.get("share") or 0 for o in act], 100)))
    return [{**o, "share": shares.get(id(o), 0)} for o in offers]


# ---------------------------------------------------------------- planning

async def plan_stream_offers(scope: Scope, stream_id: int, changes: list[dict], reason: str = "",
                             conv_id: str | None = None) -> dict:
    """changes: [{offer_id, share?, enabled?}]; offers not mentioned keep their state and relative share."""
    if not scope.can_write:
        raise ActionError("У вашей роли нет прав на изменения")
    st, camp = await _find_stream(stream_id)
    await _campaign_checked(scope, st["campaign_id"])
    current = [{"offer_id": int(o["offer_id"]), "share": int(o.get("share") or 0),
                "state": o.get("state") or "active"} for o in st.get("offers") or []]
    omap = await keitaro.offer_map()
    by_id = {o["offer_id"]: dict(o) for o in current}
    explicit: set[int] = set()
    turned_on: set[int] = set()
    added = []
    for ch in changes or []:
        oid = int(ch.get("offer_id"))
        if oid not in by_id:
            if oid not in omap:
                raise ActionError(f"Оффер #{oid} не найден в Keitaro")
            by_id[oid] = {"offer_id": oid, "share": 0, "state": "disabled"}
            added.append(oid)
        o = by_id[oid]
        if ch.get("enabled") is False:
            o["state"], o["share"] = "disabled", 0
        elif ch.get("enabled") is True:
            o["state"] = "active"
            if ch.get("share") is None:
                turned_on.add(oid)
        if ch.get("share") is not None:
            o["share"] = max(0, min(100, int(round(float(ch["share"])))))
            o["state"] = "active" if o["share"] > 0 else "disabled"
            explicit.add(oid)
    desired = list(by_id.values())
    active = [o for o in desired if o["state"] == "active"]
    if not active:
        raise ActionError("В потоке не останется ни одного активного оффера")
    fixed_list = [o for o in active if o["offer_id"] in explicit]
    free = [o for o in active if o["offer_id"] not in explicit]
    fixed = sum(o["share"] for o in fixed_list)
    if fixed > 100:
        raise ActionError("Сумма долей больше 100%")
    if free:
        # the rest goes to offers without an explicit share, keeping their current proportions
        for o, s in zip(free, distribute([o["share"] for o in free], 100 - fixed)):
            o["share"] = s
    elif fixed != 100:
        for o, s in zip(fixed_list, distribute([o["share"] for o in fixed_list], 100)):
            o["share"] = s
    for o in desired:
        if o["state"] != "active":
            o["share"] = 0
        elif o["share"] <= 0:
            if o["offer_id"] in turned_on:
                name = omap.get(o["offer_id"], {}).get("name", f"#{o['offer_id']}")
                raise ActionError(f"Укажите долю для оффера «{name}»: включённый оффер не может получать 0%")
            o["state"] = "disabled"      # no traffic left for it: e.g. «весь трафик на оффер A»
    if _offers_fp(desired) == _offers_fp(current):
        raise ActionError("Изменений нет: поток уже в таком состоянии")
    risk = "low"
    if added:
        groups = await keitaro.group_names()
        cg = groups.get(int(camp.get("group_id") or 0), "")
        for oid in added:
            if cg and str(omap[oid].get("group") or "").lower() != cg.lower():
                risk = "high"
    a = _new("stream_offers", scope, risk=risk, entity_type="stream", entity_id=str(stream_id),
             campaign_id=int(st["campaign_id"]), group_id=int(camp.get("group_id") or 0),
             title=f"Доли офферов: {camp.get('name', '')} → «{st.get('name')}» #{stream_id}",
             reason=reason, payload={"stream_id": int(stream_id), "offers": desired},
             before={"offers": current}, fingerprint=_offers_fp(current), conv_id=conv_id)
    return _save(a)


async def plan_stream_state(scope: Scope, stream_id: int, enabled: bool, reason: str = "", conv_id=None) -> dict:
    if not scope.can_write:
        raise ActionError("У вашей роли нет прав на изменения")
    st, camp = await _find_stream(stream_id)
    await _campaign_checked(scope, st["campaign_id"])
    want = "active" if enabled else "disabled"
    if st.get("state") == want:
        raise ActionError(f"Поток уже {'включён' if enabled else 'выключен'}")
    a = _new("stream_state", scope, entity_type="stream", entity_id=str(stream_id), campaign_id=int(st["campaign_id"]),
             group_id=int(camp.get("group_id") or 0),
             title=f"{'Включить' if enabled else 'Выключить'} поток «{st.get('name')}» #{stream_id} ({camp.get('name', '')})",
             reason=reason, payload={"stream_id": int(stream_id), "state": want},
             before={"state": st.get("state")}, fingerprint=_fp(st.get("state")), conv_id=conv_id)
    return _save(a)


async def plan_campaign_state(scope: Scope, campaign_id: int, enabled: bool, reason: str = "", conv_id=None) -> dict:
    if not scope.can_write:
        raise ActionError("У вашей роли нет прав на изменения")
    camp = await _campaign_checked(scope, campaign_id)
    want = "active" if enabled else "disabled"
    if camp.get("state") == want:
        raise ActionError(f"Кампания уже {'включена' if enabled else 'выключена'}")
    a = _new("campaign_state", scope, risk="high", entity_type="campaign", entity_id=str(campaign_id),
             campaign_id=int(campaign_id), group_id=int(camp.get("group_id") or 0),
             title=f"{'Включить' if enabled else 'Выключить'} кампанию «{camp.get('name')}» #{campaign_id}",
             reason=reason, payload={"campaign_id": int(campaign_id), "state": want},
             before={"state": camp.get("state")}, fingerprint=_fp(camp.get("state")), conv_id=conv_id)
    return _save(a)


def _fb_cabinet_checked(scope: Scope, level: str, fb_id: str, expected: dict | None = None) -> dict:
    from . import fbtool, providers
    columns = {"ad": "ad_id", "adset": "adset_id", "campaign": "campaign_id"}
    if level not in columns:
        raise ActionError("Неизвестный тип объекта Facebook")
    if not scope.can_write:
        raise ActionError("У вашей роли нет прав на изменения")
    if expected and expected.get("provider") == "fbtool":
        members = fbtool.fbtool_entity_rows(level, fb_id, expected.get("account"))
        row = members[0] if members else None
        ent = row and {"name": row["name"] if level == "ad" else row.get(level + "_name"),
                       "status": row.get("effective_status") if level == "ad" else row.get(level + "_status")}
    else:
        ent = fbtool.find_entity(level, fb_id)
        col = columns[level]
        if col not in {"ad_id", "adset_id", "campaign_id"}:
            raise ActionError("Неизвестный тип объекта Facebook")
        members = db.q(f"SELECT DISTINCT account_id,ad_account_id FROM fb_ads WHERE {col}=?", (str(fb_id),))
    if not ent:
        raise ActionError("Объект не найден у выбранного источника. Обновите отчёт")
    identities = {(str(row.get("account_id") or ""), str(row.get("ad_account_id") or "").removeprefix("act_"))
                  for row in members}
    if len(identities) != 1:
        raise ActionError("Не удалось однозначно определить кабинет объекта Facebook")
    account, ad_account = next(iter(identities))
    if not account or not ad_account:
        raise ActionError("Не удалось определить кабинет объекта Facebook. Обновите данные")
    external_id = providers.bulka_external_id(account)
    if expected and expected.get("bulka_profile") != external_id:
        raise ActionError("Источник профиля изменился. Подготовьте предложение заново")
    if expected and ((expected.get("account") and str(expected["account"]) != account) or
                     (expected.get("ad_account") and str(expected["ad_account"]) != ad_account)):
        raise ActionError("Принадлежность объекта Facebook изменилась. Подготовьте предложение заново")
    why = cabinets.may_launch(scope, account, ad_account)
    if why:
        raise ActionError(why)
    return {**ent, "account_id": account, "ad_account_id": ad_account, "bulka_profile": external_id}


async def _fb_target_checked(user_id: int, level: str, fb_id: str, expected: dict | None = None,
                             group_id: int | None = None) -> tuple[dict, int | None]:
    from . import fbtool
    _fb_cabinet_checked(scope_for(user_id), level, fb_id, expected)
    try:
        gid = await fbtool.group_for_entity(level, fb_id)
    except keitaro.KeitaroError as e:
        raise ActionError(f"Не удалось проверить принадлежность объекта Facebook: {e}") from None
    # Group lookup awaits Keitaro. Roles, group grants and cabinet ownership can
    # change while it runs, so authorization must use a fresh snapshot afterwards.
    current = scope_for(user_id)
    ent = _fb_cabinet_checked(current, level, fb_id, expected)
    if gid is None and not current.all:
        raise ActionError("Не удалось понять, чей это объект FB: по нему нет кликов в трекере. Нужен овнер")
    if gid is not None and not current.allows_group(gid):
        raise ActionError("Этот объект FB относится к кампаниям другого баера")
    if group_id is not None and int(gid or 0) != int(group_id or 0):
        raise ActionError("Принадлежность объекта Facebook изменилась. Подготовьте предложение заново")
    return ent, gid


async def plan_fb_status(scope: Scope, level: str, fb_id: str, run: bool, reason: str = "", conv_id=None,
                         *, fbtool_source: bool = False, source_profile=None, source_cabinet=None) -> dict:
    selected = ({"provider": "fbtool", "account": source_profile, "ad_account": source_cabinet}
                if fbtool_source else None)
    ent, gid = await _fb_target_checked(scope.user_id, level, str(fb_id), selected)
    names = {"ad": "объявление", "adset": "адсет", "campaign": "кампанию FB"}
    status = ent.get("status")
    a = _new("fb_status", scope, entity_type=f"fb_{level}", entity_id=str(fb_id), campaign_id=None,
             group_id=int(gid or 0),
             title=f"{'Запустить' if run else 'Остановить'} {names.get(level, level)} «{ent.get('name')}» в FB",
             reason=reason, payload={"level": level, "fb_id": str(fb_id), "account": ent.get("account_id"),
                                     "ad_account": ent["ad_account_id"], "bulka_profile": ent["bulka_profile"],
                                     "provider": "fbtool" if fbtool_source else None,
                                     "action": "start" if run else "stop", "name": ent.get("name")},
             before={"observed_status": status} if ent["bulka_profile"] else {"status": status},
             fingerprint=_fp(status), conv_id=conv_id)
    return _save(a)


async def plan_disable_offer(scope: Scope, stream_id: int, offer_id: int, reason: str = "") -> dict:
    return await plan_stream_offers(scope, stream_id, [{"offer_id": int(offer_id), "enabled": False}], reason)


async def offer_owner_group(scope: Scope, offer_id: int) -> int:
    """Campaign group (buyer) that sends most traffic to the offer within the user's zone, last 30 days; 0 = none."""
    t = sem.today()
    flt = scope.report_filters() + [{"name": "offer_id", "operator": "EQUALS", "expression": int(offer_id)}]
    res = await keitaro.report(["campaign_group_id"], t - timedelta(days=29), t, flt, limit=20)
    rows = [r for r in res.get("rows", []) if int(r.get("clicks") or 0) > 0]
    return int(rows[0].get("campaign_group_id") or 0) if rows else 0


async def plan_offer_copy(scope: Scope, offer_id: int, draft: dict, reason: str = "", conv_id=None) -> dict:
    """draft = landing.draft_edits(...): a copy of the offer gets these edits; the original is never written to."""
    if not scope.can_write:
        raise ActionError("У вашей роли нет прав на изменения")
    gid = await offer_owner_group(scope, offer_id)
    if not gid and not scope.all:
        raise ActionError("По этому офферу нет трафика в ваших кампаниях за 30 дней: копию может сделать овнер")
    o = draft["offer"]
    a = _new("offer_copy", scope, entity_type="offer", entity_id=str(offer_id), campaign_id=None, group_id=gid,
             title=f"Копия оффера «{o.get('name')}» #{offer_id} с улучшениями",
             reason=reason, payload={"offer_id": int(offer_id), "name": o.get("name"), "path": draft["path"],
                                     "edits": draft["edits"], "config": draft.get("config") or {},
                                     "type": draft.get("type"), "summary": draft["summary"]},
             before={"source_sha": draft["source_sha"]}, fingerprint=draft["source_sha"], conv_id=conv_id)
    return _save(a)


# ---------------------------------------------------------------- confirmation and approval

def check_can_confirm(a: dict, user_id: int) -> str | None:
    """Returns an error text, or None if this user may confirm the action."""
    sc = scope_for(user_id)
    if not sc.can_write:
        return "У вашей роли нет прав на изменения"
    if not sc.allows_group(a.get("group_id")):
        return "Это изменение не в вашей зоне доступа"
    if int(a["created_by"] or 0) not in (0, int(user_id)) and not sc.can_approve:
        return "Подтвердить может только автор запроса, тимлид или овнер"
    return None


def needs_approval(a: dict, user_id: int) -> bool:
    return a.get("risk") == "high" and not scope_for(user_id).can_approve


def mark(action_id: str, status: str, user_id: int | None = None, error: str | None = None) -> dict:
    with db.transaction():
        return _mark_locked(action_id, status, user_id, error)


def _mark_locked(action_id: str, status: str, user_id: int | None, error: str | None) -> dict:
    a = get(action_id)
    if not a:
        raise ActionError("Изменение не найдено")
    if status in ("cancelled", "approved"):
        err = check_can_confirm(a, int(user_id or 0))
        if err:
            raise ActionError(err)
        if status == "cancelled" and a.get("rollback_of"):
            _inverse_cancel_source(a, int(user_id or 0))
        if status == "approved" and _blocked_inverse(a):
            raise ActionError(BULKA_UNDO_REASON)
        if status == "approved" and not scope_for(int(user_id or 0)).can_approve:
            raise ActionError("Одобрить может тимлид или овнер")
        valid = ("pending", "needs_approval", "approved") if status == "cancelled" else ("pending", "needs_approval")
        if a["status"] not in valid:
            raise ActionError("Изменение уже обработано")
    a["status"] = status
    if status == "approved":
        a["approved_by"] = user_id
    if error is not None:
        a["error"] = error
    return _save(a)


def expired(a: dict) -> bool:
    try:
        created = datetime.strptime(a["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    return datetime.now(timezone.utc) - created > timedelta(hours=TTL_HOURS)


# ---------------------------------------------------------------- apply

def _require_write() -> None:
    try:
        writes.require_enabled()
    except writes.WriteDisabled as e:
        raise ActionError(str(e)) from None


async def _revalidate_target(a: dict, user_id: int, st: dict | None = None,
                             camp: dict | None = None) -> None:
    """A saved group and a cached campaign map cannot authorize a current write."""
    sc = scope_for(user_id)
    if not sc.can_write:
        raise ActionError("У вашей роли нет прав на изменения")
    if a["kind"] == "fb_status":
        p = a["payload"]
        await _fb_target_checked(user_id, p["level"], str(p["fb_id"]), p, a.get("group_id"))
        return
    if a["kind"] in ("stream_state", "stream_offers"):
        if st is None:
            st = await keitaro.stream(a["payload"]["stream_id"])
        cid = int((st or {}).get("campaign_id") or 0)
        if not cid or cid != int(a.get("campaign_id") or 0):
            raise ActionError("Поток перемещён в другую кампанию. Подготовьте предложение заново")
    elif a["kind"] == "campaign_state":
        cid = int(a["payload"]["campaign_id"])
    else:
        return
    if camp is None:
        camp = await keitaro.campaign(cid)
    if camp and int(camp.get("group_id") or 0) != int(a.get("group_id") or 0):
        raise ActionError("Кампания перемещена в другую группу. Подготовьте предложение заново")
    if not camp or int(camp.get("id") or 0) != cid or not sc.allows_group(camp.get("group_id")):
        raise ActionError("Эта кампания больше не в вашей зоне доступа")


async def apply(action_id: str, user_id: int) -> dict:
    a = get(action_id)
    if not a:
        raise ActionError("Изменение не найдено")
    err = check_can_confirm(a, user_id)
    if err:
        raise ActionError(err)
    if _blocked_inverse(a):
        raise ActionError(BULKA_UNDO_REASON)
    if a["status"] not in ("pending", "approved", "needs_approval"):
        raise ActionError(f"Изменение уже в статусе «{STATUS_LABELS.get(a['status'], a['status'])}»")
    _require_write()
    if expired(a):
        mark(action_id, "expired")
        raise ActionError("Предложение устарело (старше суток). Попросите пересчитать")
    try:
        await _revalidate_target(a, user_id)
    except keitaro.KeitaroError as e:
        raise ActionError(f"Не удалось проверить актуальный объект: {e}") from None
    current = get(action_id)
    if current["status"] != a["status"]:
        raise ActionError("Изменение уже обрабатывается или обработано")
    if needs_approval(a, user_id) and a["status"] != "approved":
        mark(action_id, "needs_approval")
        return get(action_id)
    # The validation above awaits the tracker. Another confirmation/cancellation can
    # arrive meanwhile; claim the pending state atomically before any external write.
    claimed = db.one("UPDATE actions SET status='applying',updated_at=? WHERE id=? AND status=? RETURNING id",
                     (db.now(), action_id, a["status"]))
    if not claimed:
        raise ActionError("Изменение уже обрабатывается или обработано")
    a["status"] = "applying"
    _save(a)
    try:
        after = await _execute(a, user_id)
    except bulka.BulkaUnknownOutcome as e:
        a["status"] = "requires_verification"
        a["after"] = {"provider": "bulka", "job_id": e.job_id}
        a["error"] = verification_message(a)
        _save(a)
        db.audit(user_id, "action_requires_verification", {"id": action_id, "job_id": e.job_id})
        return get(action_id)
    except _Stale as e:
        a["status"], a["error"] = "stale", str(e)
        _save(a)
        return get(action_id)
    except Exception as e:  # noqa: BLE001 - record any failure for the log
        a["status"], a["error"] = "failed", str(e)[:500]
        _save(a)
        db.audit(user_id, "action_failed", {"id": action_id, "error": str(e)[:300]})
        return get(action_id)
    accepted = a["kind"] == "fb_status" and after.get("provider") == "bulka" and after.get("outcome") == "accepted"
    a["status"], a["after"], a["applied_by"], a["applied_at"] = "accepted" if accepted else "applied", after, user_id, db.now()
    with db.transaction():
        _save(a)
        if a.get("rollback_of") and not accepted:
            db.exe("UPDATE actions SET status='rolled_back',updated_at=? WHERE id=? AND status='applied'",
                   (db.now(), a["rollback_of"]))
        db.audit(user_id, "action_accepted" if accepted else "action_applied",
                 {"id": action_id, "kind": a["kind"], "entity": a["entity_id"]})
    return get(action_id)


class _Stale(Exception):
    pass


async def _execute(a: dict, user_id: int) -> dict:
    p = a["payload"]
    if a["kind"] == "stream_offers":
        st = await keitaro.stream(p["stream_id"])
        await _revalidate_target(a, user_id, st=st)
        cur = [{"offer_id": int(o["offer_id"]), "share": int(o.get("share") or 0), "state": o.get("state") or "active"}
               for o in st.get("offers") or []]
        if _offers_fp(cur) != a["fingerprint"]:
            raise _Stale("Поток изменили после расчёта. Попросите пересчитать предложение")
        await keitaro.put_stream(p["stream_id"], {"offers": [{"offer_id": o["offer_id"], "share": o["share"],
                                                              "state": o["state"]} for o in p["offers"]]})
        check = await keitaro.stream(p["stream_id"])
        got = [{"offer_id": int(o["offer_id"]), "share": int(o.get("share") or 0), "state": o.get("state") or "active"}
               for o in check.get("offers") or []]
        if _offers_fp(got) != _offers_fp(p["offers"]):
            raise RuntimeError("Трекер принял запрос, но доли в потоке не совпали с планом. Проверьте поток вручную")
        filters_before = len(st.get("filters") or [])
        if len(check.get("filters") or []) != filters_before:
            raise RuntimeError("После записи изменилось число фильтров потока. Проверьте поток вручную")
        return {"offers": got}
    if a["kind"] == "stream_state":
        st = await keitaro.stream(p["stream_id"])
        await _revalidate_target(a, user_id, st=st)
        if _fp(st.get("state")) != a["fingerprint"]:
            raise _Stale("Состояние потока изменилось после расчёта")
        await keitaro.set_stream_state(p["stream_id"], p["state"] == "active")
        check = await keitaro.stream(p["stream_id"])
        if check.get("state") != p["state"]:
            raise RuntimeError("Трекер не подтвердил новое состояние потока")
        return {"state": check.get("state")}
    if a["kind"] == "campaign_state":
        keitaro.invalidate("campaigns")
        camp = await keitaro.campaign(p["campaign_id"])
        await _revalidate_target(a, user_id, camp=camp)
        if _fp(camp.get("state")) != a["fingerprint"]:
            raise _Stale("Состояние кампании изменилось после расчёта")
        await keitaro.set_campaign_state(p["campaign_id"], p["state"] == "active")
        check = await keitaro.campaign(p["campaign_id"])
        if check.get("state") != p["state"]:
            raise RuntimeError("Трекер не подтвердил новое состояние кампании")
        return {"state": check.get("state")}
    if a["kind"] == "fb_status":
        from . import fbtool
        await _revalidate_target(a, user_id)
        if p.get("bulka_profile"):
            result = await fbtool.set_status(p["account"], p["fb_id"], p["action"],
                                             level=p["level"], ad_account=p["ad_account"])
            if result.get("outcome") == "accepted":
                return {"provider": "bulka", "outcome": "accepted", "requested_action": p["action"]}
            fbtool.remember_bulka_status(p["account"], p["bulka_profile"], p["ad_account"],
                                         p["level"], p["fb_id"], result)
            return {"status": result["configured_status"], "effective_status": result["effective_status"],
                    "provider": "bulka", "job_id": result["job_id"]}
        await fbtool.set_status(p["account"], p["fb_id"], p["action"])
        status = "ACTIVE" if p["action"] == "start" else "PAUSED"
        if p.get("provider") == "fbtool":
            fbtool.remember_status(p["level"], p["fb_id"], status, fbtool_account=p["account"])
        else:
            fbtool.remember_status(p["level"], p["fb_id"], status)
        return {"status": "ACTIVE" if p["action"] == "start" else "PAUSED"}
    if a["kind"] == "offer_copy":
        if a.get("rollback_of"):
            nid = int((a.get("before") or {}).get("offer_id") or 0)
            if not nid:
                raise ActionError("Не найден номер копии")
            await keitaro.archive_offer(nid)
            return {"archived_offer_id": nid}
        return await _execute_offer_copy(a)
    raise RuntimeError(f"Неизвестный тип изменения {a['kind']}")


async def _execute_offer_copy(a: dict) -> dict:
    from . import landing
    p = a["payload"]
    src = await keitaro.offer_file(p["offer_id"], p["path"])
    if landing.sha(src) != a["fingerprint"]:
        raise _Stale("Страницу оригинала изменили после подготовки правок. Попросите подготовить копию заново")
    new_src = landing.apply_edits(src, p["edits"], p.get("config"))   # validated before anything is created
    clone = await keitaro.clone_offer(p["offer_id"])
    nid = int(clone["id"])
    try:
        copied = await keitaro.offer_file(nid, p["path"])
        if landing.sha(copied) != a["fingerprint"]:
            raise RuntimeError("Копия оффера не совпала с оригиналом")
        await keitaro.update_offer_file(nid, p["path"], new_src)
        back = await keitaro.offer_file(nid, p["path"])
        if landing.sha(back) != landing.sha(new_src):
            raise RuntimeError("Трекер принял файл, но содержимое копии не совпало с правками")
        name = f"{p.get('name') or 'offer'} [AI copy of {p['offer_id']}]"[:250]
        await keitaro.update_offer(nid, {"name": name})
        orig = await keitaro.offer_file(p["offer_id"], p["path"])
        if landing.sha(orig) != a["fingerprint"]:
            raise RuntimeError("Оригинал изменился во время создания копии. Проверьте оффер вручную")
    except Exception:
        try:
            await keitaro.archive_offer(nid)       # never leave a half-made copy behind
        except keitaro.KeitaroError:
            pass
        raise
    return {"offer_id": nid, "name": name}


BULKA_UNDO_REASON = "Автооткат недоступен. Булка не подтвердила исходное положение переключателя."


def _bulka_status(a: dict | None) -> bool:
    if not a or a.get("kind") != "fb_status":
        return False
    p = a.get("payload") or {}
    return bool(p.get("bulka_profile") or p.get("provider") == "bulka" or
                str(p.get("account") or "").startswith("bulka:") or (a.get("after") or {}).get("provider") == "bulka")


def _blocked_inverse(a: dict) -> bool:
    return bool(a.get("rollback_of") and (_bulka_status(a) or _bulka_status(get(a["rollback_of"]))))


def can_restore_before(a: dict) -> bool:
    return not a.get("rollback_of") and not _bulka_status(a)


def _receipt_job(a: dict) -> str | None:
    job = (a.get("after") or {}).get("job_id")
    return job if isinstance(job, str) and re.fullmatch(r"job_[A-Za-z0-9_-]{1,120}", job) else None


def verification_message(a: dict) -> str:
    job = _receipt_job(a)
    return "Исход неизвестен, сверьте квитанцию." + (f" Задание {job}." if job else "")


def undo_feedback(a: dict) -> str:
    if a["status"] == "requires_verification":
        return verification_message(a)
    if a["status"] in {"applied", "rolled_back"}:
        return "Откат выполнен"
    if a["status"] in {"pending", "needs_approval", "approved", "applying"}:
        return "Откат уже зарегистрирован. " + STATUS_LABELS[a["status"]] + "."
    return "Состояние отката · " + STATUS_LABELS.get(a["status"], "неизвестно") + "."


def _existing_inverse(action_id: str) -> dict | None:
    # Older databases can contain several attempts. Surface an unresolved receipt before a terminal result.
    row = db.one("""SELECT id FROM actions WHERE rollback_of=? ORDER BY CASE status
                    WHEN 'requires_verification' THEN 0 WHEN 'applying' THEN 1 WHEN 'applied' THEN 2
                    WHEN 'rolled_back' THEN 3 ELSE 4 END, created_at, rowid LIMIT 1""", (action_id,))
    return get(row["id"]) if row else None


async def _rollback_access(a: dict, user_id: int):
    err = check_can_confirm(a, user_id)
    if err:
        raise ActionError(err)
    try:
        await _revalidate_target(a, user_id)
    except keitaro.KeitaroError as error:
        raise ActionError("Не удалось проверить текущие права на объект.") from error
    err = check_can_confirm(a, user_id)
    if err:
        raise ActionError(err)


def _rollback_result(original: dict, inverse: dict) -> dict:
    if original["kind"] == "offer_copy" and inverse["status"] == "applied":
        return get(original["id"])
    return inverse


def _same_rollback_target(original: dict, inverse: dict) -> bool:
    if any(original.get(k) != inverse.get(k) for k in ("kind", "entity_type", "entity_id", "campaign_id", "group_id")):
        return False
    fields = {"fb_status": ("level", "fb_id", "account", "ad_account", "bulka_profile", "provider"),
              "stream_offers": ("stream_id",), "stream_state": ("stream_id",), "campaign_state": ("campaign_id",),
              "offer_copy": ("offer_id",)}
    return all(original["payload"].get(k) == inverse["payload"].get(k) for k in fields.get(original["kind"], ()))


def _inverse_cancel_source(inverse: dict, user_id: int) -> dict:
    original = get(inverse["rollback_of"])
    denied = "Нет действующего доступа к исходному объекту."
    if not original or not _same_rollback_target(original, inverse) or check_can_confirm(original, user_id):
        raise RollbackAccessDenied(denied)
    if original["kind"] == "fb_status":
        p = original["payload"]
        try:
            _fb_cabinet_checked(scope_for(user_id), p["level"], str(p["fb_id"]), p)
        except ActionError:
            raise RollbackAccessDenied(denied) from None
    return original


async def cancel(action_id: str, user_id: int) -> dict:
    a = get(action_id)
    if a and a.get("rollback_of"):
        original = _inverse_cancel_source(a, user_id)
        try:
            await _rollback_access(original, user_id)
        except ActionError:
            raise RollbackAccessDenied("Нет действующего доступа к исходному объекту.") from None
    # mark reloads both rows and checks today's cabinet grant inside the same transaction as the update.
    return mark(action_id, "cancelled", user_id)


async def receipt_visible(a: dict, user_id: int | None) -> bool:
    protected = a.get("rollback_of") or (_bulka_status(a) and a["status"] in
                                         {"applying", "applied", "accepted", "requires_verification", "failed", "rolled_back"})
    if not protected:
        return True
    if user_id is None:
        return False
    original = get(a["rollback_of"]) if a.get("rollback_of") else a
    if not original or (a.get("rollback_of") and not _same_rollback_target(original, a)):
        return False
    try:
        await _rollback_access(original, user_id)
    except ActionError:
        return False
    return True


async def rollback_receipt(action_id: str, user_id: int) -> dict:
    original = get(action_id)
    if not original:
        raise ActionError("Изменение не найдено")
    try:
        await _rollback_access(original, user_id)
    except ActionError:
        raise RollbackAccessDenied("Нет действующего доступа к исходному объекту.") from None
    existing = _existing_inverse(action_id)
    if existing and _same_rollback_target(original, existing):
        return _rollback_result(original, existing)
    if not existing and original["status"] == "rolled_back":
        return original
    raise ActionError("Квитанция отката не найдена")


async def rollback(action_id: str, user_id: int) -> dict:
    a = get(action_id)
    if not a:
        raise ActionError("Изменение не найдено")
    if not a.get("rollback_of") and (a["status"] == "rolled_back" or _existing_inverse(action_id)):
        return await rollback_receipt(action_id, user_id)
    await _rollback_access(a, user_id)
    with db.transaction():
        a = get(action_id)
        err = check_can_confirm(a, user_id)
        if err:
            raise ActionError(err)
        if a["kind"] == "fb_status":
            p = a["payload"]
            _fb_cabinet_checked(scope_for(user_id), p["level"], str(p["fb_id"]), p)
        if a.get("rollback_of"):
            raise ActionError("Это уже обратное изменение.")
        existing = _existing_inverse(action_id)
        if existing:
            if not _same_rollback_target(a, existing):
                raise ActionError("Прежняя квитанция относится к другому объекту. Требуется сверка.")
            return _rollback_result(a, existing)
        if a["status"] == "rolled_back":
            return a
        if a["status"] == "accepted" and _bulka_status(a):
            raise ActionError(BULKA_UNDO_REASON)
        if a["status"] != "applied":
            raise ActionError("Откатить можно только применённое изменение")
        if not can_restore_before(a):
            raise ActionError(BULKA_UNDO_REASON)
        _require_write()
        try:
            applied = datetime.strptime(a["applied_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            applied = None
        if applied and datetime.now(timezone.utc) - applied > timedelta(days=ROLLBACK_DAYS):
            raise ActionError(f"Откат доступен {ROLLBACK_DAYS} дней после применения")
        inv = _inverse_action(a, user_id)
        _save(inv)
    try:
        res = await apply(inv["id"], user_id)
    except ActionError:
        res = get(inv["id"])
        if not res or res["status"] in {"pending", "approved", "needs_approval"}:
            raise
    await _rollback_access(a, user_id)
    return _rollback_result(a, res)


def _inverse_action(a: dict, user_id: int) -> dict:
    sc = scope_for(user_id)
    inv_payload, inv_fp = dict(a["payload"]), None
    if a["kind"] == "stream_offers":
        inv_payload["offers"] = a["before"]["offers"]
        inv_fp = _offers_fp(a["after"].get("offers") or a["payload"]["offers"])
    elif a["kind"] in ("stream_state", "campaign_state"):
        inv_payload["state"] = a["before"].get("state")
        inv_fp = _fp(a["after"].get("state"))
    elif a["kind"] == "fb_status":
        inv_payload["action"] = "start" if a["payload"]["action"] == "stop" else "stop"
        inv_fp = _fp(a["after"].get("status"))
    if a["kind"] == "offer_copy" and not (a.get("after") or {}).get("offer_id"):
        raise ActionError("Не найден номер копии")
    return _new(a["kind"], sc, risk="low", entity_type=a["entity_type"], entity_id=a["entity_id"],
               campaign_id=a["campaign_id"], group_id=a["group_id"], title="Откат: " + a["title"],
               reason=f"Откат изменения {a['id']}", payload=inv_payload, before=a["after"], fingerprint=inv_fp,
               rollback_of=a["id"])


# ---------------------------------------------------------------- presentation

STATUS_LABELS = {
    "pending": "ждёт подтверждения", "needs_approval": "ждёт одобрения тимлида или овнера", "approved": "одобрено",
    "applying": "применяется", "applied": "применено", "accepted": "Принято Булкой", "failed": "ошибка", "stale": "устарело",
    "requires_verification": "требует сверки",
    "cancelled": "отменено", "expired": "истекло", "rolled_back": "откачено",
}


def _effective_label(value) -> str:
    labels = {"ACTIVE": "активен", "PAUSED": "на паузе", "CAMPAIGN_PAUSED": "кампания на паузе",
              "ADSET_PAUSED": "группа объявлений на паузе", "DISAPPROVED": "отклонён",
              "ARCHIVED": "в архиве", "DELETED": "удалён", "WITH_ISSUES": "есть проблемы",
              "PENDING_REVIEW": "на проверке", "PREAPPROVED": "предварительно одобрен",
              "PENDING_BILLING_INFO": "ожидаются платёжные данные", "IN_PROCESS": "обрабатывается",
              "PENDING_PROCESSING": "ожидает обработки"}
    return f"{labels[value]} ({value})" if isinstance(value, str) and value in labels else "неизвестен"


def _bulka_lines(a) -> list[str]:
    after = a.get("after") or {}
    if a["status"] == "accepted":
        wording = "включения" if a["payload"].get("action") == "start" else "приостановки"
        return [f"Булка приняла команду {wording}.", "Фактический статус в этом ответе не измерялся."]
    if a["status"] in {"applied", "rolled_back"}:
        verified = after.get("provider") == "bulka" and _receipt_job(a) is not None
        configured = {"ACTIVE": "включён (ACTIVE)", "PAUSED": "на паузе (PAUSED)"}.get(after.get("status")) if verified else None
        lines = ["Переключатель · " + (configured or "положение неизвестно"),
                 "Фактический статус · " + _effective_label(after.get("effective_status") if verified else None)]
        if verified:
            lines.append("Задание Булки · " + _receipt_job(a))
        return lines
    requested = "включить" if a["payload"].get("action") == "start" else "поставить на паузу"
    if a["status"] == "requires_verification":
        return ["Запрошено · " + requested, "Фактический статус · неизвестен"]
    before = a.get("before") or {}
    return ["Запрошено · " + requested, "Последний статус в статистике · " +
            _effective_label(before.get("observed_status", before.get("effective_status", before.get("status"))))]


async def describe(a: dict) -> dict:
    """Human preview: lines 'было → станет' plus warnings."""
    lines: list[str] = []
    if a["kind"] == "stream_offers":
        omap = await keitaro.offer_map()
        before = {int(o["offer_id"]): o for o in a["before"].get("offers", [])}
        for o in a["payload"]["offers"]:
            b = before.get(int(o["offer_id"]), {"share": 0, "state": "disabled"})
            if (b.get("share"), b.get("state")) == (o["share"], o["state"]):
                continue
            name = omap.get(int(o["offer_id"]), {}).get("name", f"#{o['offer_id']}")
            was = f"{b.get('share')}%" if b.get("state") == "active" else "выкл"
            now = f"{o['share']}%" if o["state"] == "active" else "выкл"
            lines.append(f"{name}: {was} → {now}")
    elif a["kind"] in ("stream_state", "campaign_state"):
        st = {"active": "включён", "disabled": "выключен"}
        lines.append(f"{st.get(a['before'].get('state'), a['before'].get('state'))} → "
                     f"{st.get(a['payload'].get('state'), a['payload'].get('state'))}")
    elif _bulka_status(a):
        lines.extend(_bulka_lines(a))
    elif a["kind"] == "fb_status":
        lines.append(f"{a['before'].get('status') or '?'} → {'ACTIVE' if a['payload']['action'] == 'start' else 'PAUSED'}")
    elif a["kind"] == "offer_copy" and a.get("rollback_of"):
        copy_id = (a.get("before") or {}).get("offer_id")
        lines.append(f"Архивирование копии оффера #{copy_id}")
    elif a["kind"] == "offer_copy":
        lines += [str(x) for x in a["payload"].get("summary") or []][:11]
        lines.append(f"Правок текста: {len(a['payload'].get('edits') or [])}, устройство страницы не меняется. "
                     f"Оригинал #{a['payload']['offer_id']} не трогаем")
        if (a.get("after") or {}).get("offer_id"):
            lines.append(f"Новый оффер: #{a['after']['offer_id']} «{a['after'].get('name')}»")
    has_inverse = (not a.get("rollback_of") and a["status"] in {"applied", "rolled_back"}
                   and (a["status"] == "rolled_back" or _existing_inverse(a["id"]) is not None))
    return {"id": a["id"], "kind": a["kind"], "title": a["title"], "reason": a.get("reason") or "",
            "lines": lines, "risk": a["risk"], "status": a["status"],
            "status_label": STATUS_LABELS.get(a["status"], a["status"]),
            "error": verification_message(a) if a["status"] == "requires_verification" else a.get("error"),
            "created_by": a["created_by"], "created_at": a["created_at"], "applied_at": a.get("applied_at"),
            "rollback_of": a.get("rollback_of"), "can_rollback": can_restore_before(a) and not has_inverse,
            "has_rollback_receipt": bool(has_inverse),
            "can_apply": not _blocked_inverse(a), "provider": "bulka" if _bulka_status(a) else None,
            "rollback_reason": BULKA_UNDO_REASON if _bulka_status(a) else None,
            "campaign_id": a.get("campaign_id")}


def recent(scope: Scope, limit: int = 50) -> list[dict]:
    rows = db.q("SELECT * FROM actions ORDER BY created_at DESC LIMIT ?", (limit * 3,))
    out = []
    for r in rows:
        if scope.all or scope.allows_group(r.get("group_id")) or r.get("created_by") == scope.user_id:
            for k in ("payload", "before", "after"):
                r[k] = db.jload(r[k], {})
            out.append(r)
    return out[:limit]


def fmt_share_table(offers: list[dict], omap: dict) -> str:
    return "\n".join(f"{omap.get(int(o['offer_id']), {}).get('name', o['offer_id'])}: "
                     f"{o['share']}% ({o['state']})" for o in offers)


__all__ = ["ActionError", "apply", "rollback", "describe", "plan_stream_offers", "plan_stream_state",
           "plan_campaign_state", "plan_fb_status", "plan_disable_offer", "get", "mark", "recent",
           "normalize_shares", "STATUS_LABELS", "sem"]

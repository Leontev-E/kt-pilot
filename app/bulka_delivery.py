"""Durable, owner-approved activation of the exact objects in a reviewed Bulka launch."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import re
import secrets
import time

from fastapi import HTTPException

from . import access, autopilot, bulka, bulka_api as native, bulka_autopilot as gateway
from . import bulka_pilot_operations as operations, bulka_wizard as wizard, db, launch_api as shared
from . import launcher, rule_presets, writes
from .api import Who


INTENT = "start_v1"
OBSOLETE_BUDGET = "Дневной бюджет теперь задаётся на кампанию. Подготовьте новый предпросмотр."
MAX_ATTEMPTS = 12
LEASE_SECONDS = 180
_task = None


class Waiting(Exception):
    def __init__(self, detail, *, uncertain=False, retry_after=None):
        super().__init__(detail)
        self.uncertain = uncertain
        self.retry_after = retry_after


def _reject(message):
    raise HTTPException(409, message)


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def requested(record):
    return (record.get("snapshot") or {}).get("delivery_intent") == INTENT


def obsolete_budget(record):
    plan = record["preview"]
    return requested(record) and plan.get("budget_currency") == "USD" and plan.get("campaign_budget_policy") != 1


def _entry(plan_id):
    return db.one("SELECT * FROM bulka_delivery_consents WHERE plan_id=?", (plan_id,))


def _actor(uid):
    user, scope = access.get_user(uid), access.scope_for(uid)
    if not user or not scope.active or not scope.can_write or not writes.allowed():
        raise HTTPException(403, "Владелец утратил право на запуск рекламы.")
    return Who(user, scope)


def _number(value):
    value = db.daily_limit_amount(value)
    if value is None or value <= 0:
        _reject("Для запуска с показами нужен подтверждённый положительный дневной бюджет.")
    return value


def _children(record):
    rows = []
    seen = set()
    for pair in record["preview"]["pairs"]:
        rid = wizard._child_request(record, pair["slot_index"])
        row = native._plan_for_request(record["user_id"], rid)
        if (not row or row["request_id"] != rid or not row["provider_hash"] or not row["provider_plan_id"]
                or row["id"] in seen):
            _reject("Не все пары имеют собственную квитанцию предпросмотра Булки.")
        spec = db.jload(row["spec"], {})
        runtime = spec.get("runtime_overrides") or {}
        if (not spec.get("wizard_authority") or spec.get("account") != record["account"]
                or spec.get("ad_accounts") != [pair["ad_account_id"]] or spec.get("preset_id") != record["preview"]["preset"]
                or spec.get("version") != record["version"] or runtime.get("media_ids") != [pair["creative_id"]]):
            _reject("Квитанция предпросмотра относится к другой паре или версии пресета.")
        rows.append(row)
        seen.add(row["id"])
    return rows


def _scope_snapshot(record, w):
    group=record["preview"]["campaign"].get("group_id")
    if group is None or not access.scope_for(w.user["tg_id"]).allows_group(group):
        raise HTTPException(403,"Доступ к группе Keitaro этого плана изменился.")
    alias = wizard._owner(w, record["account"], record["ad_accounts"], write=True)
    try:
        scopes = {cab:asdict(gateway.Scope.resolve(alias, cab)) for cab in record["ad_accounts"]}
    except gateway.Unavailable as error:
        _reject(str(error))
    return {"role": w.scope.role, "user_id": w.user["tg_id"], "cabinets": scopes}


def _frozen_digest(record, rows):
    return _digest({"owner": record["user_id"], "request": record["request_id"], "plan": record["id"],
                    "preview": record["preview"], "input": record["snapshot"], "fingerprint": record["fingerprint"],
                    "children":[[r["id"],r["request_id"],r["provider_plan_id"],r["provider_hash"],r["request_fingerprint"],
                                 _digest(db.jload(r["spec"], {})),r["expires_at"]] for r in rows]})


def bind_review(record, receipts, expires_at):
    w, plan = _actor(record["user_id"]), record["preview"]
    options = plan.get("delivery_budget") or {}
    currency = options.get("account_currency")
    if (options.get("budget_type") != "daily" or options.get("budget_object") not in {"campaign","adset"}
            or not isinstance(currency,str) or not re.fullmatch("[A-Z]{3}", currency)
            or options.get("currency") != currency or plan.get("budget_currency") != currency):
        _reject("Булка не подтвердила валюту кабинета и дневной бюджет этого плана.")
    by_slot = plan.get("campaign_budget_policy") == 1
    if by_slot:
        amounts = {str(pair["slot_index"]):str(_number(pair.get("daily_budget_per_campaign"))) for pair in plan["pairs"]}
        total = sum(map(Decimal, amounts.values()), Decimal(0))
    else:
        amounts = {cab:str(_number(row.get("daily_budget_per_campaign"))) for cab,row in plan["per_ad"].items()}
        total = sum((Decimal(amounts[pair["ad_account_id"]]) for pair in plan["pairs"]), Decimal(0))
    if total != _number(plan.get("estimated_total_budget")):
        _reject("Сумма по кабинетам отличается от суммы предпросмотра.")
    mode = plan["spec"]["start"]
    midnight = wizard._midnight_deadline(plan, receipts) if mode=="tonight" else None
    if mode not in {"now","tonight"} or mode=="tonight" and (not midnight or midnight<=time.time()):
        _reject("Булка не подтвердила будущую московскую полночь.")
    public = {"version":1,"start":mode,"start_at":datetime.fromtimestamp(midnight,timezone.utc).isoformat() if midnight else None,
              "expires_at":expires_at,"amount":format(total, ".2f"),"currency":currency,
              "campaign_count":len(plan["pairs"]),"adsets_per_campaign":plan["adsets"]}
    if Decimal(public["amount"])!=total:
        _reject("Точный бюджет нельзя выразить в указанных единицах валюты.")
    rows = _children(record)
    freeze = {"review":public, "scope":_scope_snapshot(record,w), "daily_by_slot" if by_slot else "daily":amounts, "level":options["budget_object"],
              "group_id":plan["campaign"].get("group_id"),"plan_digest":_frozen_digest(record,rows)}
    public["review_hash"] = _digest(freeze)
    with db.transaction():
        current = wizard._load(w, record["id"])
        previous = current.get("delivery_review")
        if previous is not None and previous != freeze:
            _reject("Доступ или параметры изменились. Подготовьте новый план запуска.")
        if previous is None:
            current["delivery_review"] = freeze
            db.set_setting(wizard.PREFIX+record["id"],db.jdump(current))
    return public


def _guard_receipt(record, entry, *, check_time=True):
    frozen = record.get("delivery_review") or {}
    public = frozen.get("review") or {}
    raw = {**frozen, "review": {k:v for k,v in public.items() if k != "review_hash"}}
    if (not requested(record) or entry["version"] != 1 or entry["user_id"] != record["user_id"]
            or entry["deadline"] != public.get("expires_at") or entry["approved_at"] >= entry["deadline"]
            or _digest(raw) != entry["review_hash"] or public.get("review_hash") != entry["review_hash"]
            or _frozen_digest(record, _children(record)) != frozen.get("plan_digest")):
        _reject("Не подтверждена неизменность согласия на этот план.")
    activation = _approved_activation(entry)
    if activation:
        review = activation["review"]
        if (review["public"]["plan_id"] != record["id"] or review["user_id"] != entry["user_id"]
                or review["original_hash"] != entry["review_hash"]
                or review["manifest_hash"] != _digest(record["attached"])
                or review["public"].get("start_at") != public.get("start_at")
                or not _valid_remaining_time(public, review["public"]["expires_at"])
                or not entry["deadline"] <= review["finished_at"] <= activation["approved_at"] < review["public"]["expires_at"]
                or _digest(review) != activation["review_hash"]):
            _reject("Не подтверждена неизменность согласия на включение оставшихся кампаний.")
    if check_time and time.time() >= _effective_deadline(entry, activation):
        _reject("Время подтверждённого плана истекло.")
    return frozen


def _policy(w, record, campaign):
    plan=record["preview"]
    selected=plan.get("rule_version_id")
    if selected is None:
        return
    for cab in record["ad_accounts"]:
        alias=record["delivery_review"]["scope"]["cabinets"][cab]["alias"]
        try:
            policy=rule_presets.validate_launch(w.user["tg_id"],selected,campaign,alias,cab)
        except rule_presets.PolicyError as error:
            _reject(str(error))
        approved=plan["per_ad"][cab].get("rule_policy") or {}
        if any(policy.get(k)!=approved.get(k) for k in ("version_id","config_hash","owner_id","mode")):
            _reject("Закреплённые правила запуска изменились.")


async def _authority(w, record, frozen):
    if obsolete_budget(record):
        _reject(OBSOLETE_BUDGET)
    plan = record["preview"]
    if _scope_snapshot(record,w) != frozen["scope"]:
        raise HTTPException(403, "Владелец, профиль или привязка кабинета изменились.")
    current = await shared._campaign_access(w, int(plan["campaign"]["id"]))
    if (current.get("state") != "active" or current.get("group_id") != frozen["group_id"]
            or launcher.campaign_link(current) != plan["link"]):
        _reject("Группа, состояние или ссылка кампании Keitaro изменились.")
    provider = wizard.Provider(w, record["account"],record["ad_accounts"], record["snapshot"])
    chosen = await provider.preset(plan["preset"])
    options = await provider.options(plan["preset"])
    if (chosen["version"] != record["version"] or options.get("budget_object") != frozen["level"]
            or options.get("budget_type") != "daily" or options.get("account_currency") != frozen["review"]["currency"]
            or options.get("currency") != frozen["review"]["currency"]
            or provider.budget_override != plan.get("adset_daily_budget")):
        _reject("Изменились версия пресета, валюта или бюджет.")
    if plan["spec"].get("page_id") and plan["spec"]["page_id"] not in {v["id"] for v in options["pages"]}:
        _reject("Выбранная страница больше не доступна во всех кабинетах плана.")
    if "daily_by_slot" in frozen:
        allocations = await provider.campaign_budgets(chosen, plan["adsets"], len(plan["pairs"]), reviewed=plan["pairs"])
        if not allocations or any(any(pair.get(key) != value for key, value in allocation.items())
                                  for pair, allocation in zip(plan["pairs"], allocations)):
            _reject("Бюджет пары больше не соответствует предпросмотру.")
    elif not provider.budget_override:
        current_daily = shared._daily_campaign_budget(chosen,None,plan["adsets"])
        if current_daily is None or any(current_daily != Decimal(v) for v in frozen["daily"].values()):
            _reject("Текущий фиксированный бюджет не совпадает с предпросмотром.")
    _policy(w,record,current)
    await gateway.require_write_capability(gateway.Scope.resolve(provider.alias,record["ad_accounts"][0]))


async def approve(w, record, consent):
    if (not isinstance(consent,dict) or set(consent)!={"version","confirm","review_hash"} or type(consent["version"]) is not int
            or consent["version"]!=1 or consent["confirm"] is not True or not isinstance(consent["review_hash"],str)):
        raise HTTPException(422,"Для начала показов явно подтвердите сумму и время в предпросмотре.")
    frozen = record.get("delivery_review")
    if not frozen or consent["review_hash"] != frozen["review"]["review_hash"]:
        _reject("Подтверждение относится к другому предпросмотру.")
    entry = _entry(record["id"])
    if obsolete_budget(record) and (not entry or entry["finished_at"] is None):
        _reject(OBSOLETE_BUDGET)
    if entry is None:
        if record.get("confirmed") or record.get("attached"):
            _reject("У этого плана уже есть другой результат подтверждения.")
        receipts = await wizard._receipts(w,record)
        wizard._preview(record,receipts)
        await _authority(w,record,frozen)
        deadline = float(frozen["review"]["expires_at"])
        with db.transaction():
            saved = wizard._load(w,record["id"])
            if saved.get("delivery_review")!=frozen or _scope_snapshot(saved,w)!=frozen["scope"] or deadline<=time.time():
                _reject("Время или права на этот план изменились.")
            if not _entry(record["id"]):
                if saved["confirmed"] or any(r["status"]!="prepared" or r.get("job_id") for r in _children(saved)):
                    _reject("Дочерние планы больше не готовы к первому подтверждению.")
                now=time.time()
                db.exe("""INSERT INTO bulka_delivery_consents(plan_id,user_id,version,review_hash,approved_at,deadline,state,next_at)
                          VALUES (?,?,1,?,?,?,'queued',?)""",(record["id"],w.user["tg_id"],consent["review_hash"],now,deadline,now))
                saved["confirmed"]=True
                db.set_setting(wizard.PREFIX+record["id"],db.jdump(saved))
                db.audit(w.user["tg_id"],"bulka_start_approved",{"plan":record["id"],"review_hash":consent["review_hash"]})
        wake()
    saved=wizard._load(w,record["id"])
    if _entry(record["id"])["review_hash"] != consent["review_hash"]:
        _reject("Этот идентификатор уже связан с другим согласием.")
    view=await wizard._progress(w,saved)
    return {"plan":{**saved["preview"],"launch_review":frozen["review"]},"batch":view["batch"],"progress":view}


def _approved_activation(entry):
    return db.jload(entry["evidence"], {}).get("remaining_activation")


def _effective_deadline(entry, activation):
    return activation["review"]["public"]["expires_at"] if activation else entry["deadline"]


def _scheduled_start(review):
    return bulka.midnight_start({"start": review.get("start"), "timezone": "Europe/Moscow",
                                 "creation": "immediate_paused", "dispatch_at": None,
                                 "start_time": review.get("start_at")})


def _valid_remaining_time(review, deadline=None):
    if review.get("start") == "now":
        return review.get("start_at") is None
    midnight = _scheduled_start(review)
    if not midnight:
        return False
    return time.time() < midnight.timestamp() if deadline is None else deadline <= midnight.timestamp()


def _paused_slots(record, entry, evidence):
    slots, observed = evidence.get("slots", {}), evidence.get("observations", {})
    if (entry["state"] != "expired" or entry["finished_at"] is None or entry["finished_at"] < entry["deadline"]
            or entry["next_at"] is not None or entry["lease"] is not None or entry["lease_until"] is not None
            or evidence.get("remaining_activation") or record.get("activated_at") or not record.get("confirmed")
            or not _valid_remaining_time(record.get("delivery_review", {}).get("review", {}))
            or not slots or set(slots) != set(observed) or set(slots) != set(record.get("attached", {}))
            or evidence.get("manifest") != record["attached"]):
        return []
    if any(v.get("delivery_status") not in {"ACTIVE", "PAUSED"} or not v.get("observed_at")
           or v.get("last_verified_only") or v.get("campaign_id") != slots[k].get("campaign_id")
           for k, v in observed.items()):
        return []
    return [str(pair["slot_index"]) for pair in record["preview"]["pairs"]
            if observed.get(str(pair["slot_index"]), {}).get("delivery_status") == "PAUSED"]


async def _remaining_tree(w, record, frozen, evidence, paused_slots, *, approved=False, cabinet_snapshot=None):
    groups, trees = await _manifest(w, record, frozen, evidence, cabinet_snapshot=cabinet_snapshot)
    for pair in record["preview"]["pairs"]:
        slot, ad = str(pair["slot_index"]), pair["ad_account_id"]
        if cabinet_snapshot and ad != cabinet_snapshot[0]:
            continue
        ids = groups[slot]
        campaign = ids["campaigns"][0]
        scope = frozen["scope"]["cabinets"][ad]
        if slot in paused_slots:
            target_scope = gateway.Scope.resolve(scope["alias"], ad)
            root_request = operations._id(_operation_key(record, slot, "campaigns"))
            family = [{"id": identity} for members in ids.values() for identity in members]
            if asdict(target_scope) != scope or operations.pending_conflict(target_scope, family, exclude=root_request):
                _reject("У оставшейся кампании изменилась привязка или есть операция, ожидающая сверки.")
        for level, members in ids.items():
            key = _operation_key(record, slot, level)
            rid = operations._id(key)
            op = operations._record(rid)
            states = {trees[ad][level][i]["status"] for i in members}
            if level == "campaigns" and slot in paused_slots:
                if op is None and states == {"PAUSED"}:
                    continue
                # A local draft may have timed out before the transaction that marks it sent.
                if not approved and not (op and op.get("phase") == "new" and not op.get("plan_id")
                                         and not op.get("result") and states == {"PAUSED"}):
                    _reject("По оставшейся кампании уже есть команда включения или изменился её статус.")
            expected = {"account": scope["alias"], "targets": [{"level": level, "id": i} for i in sorted(members)],
                        "params": {"status": "ACTIVE"}}
            if (not op or op.get("logical_key") != key or op.get("scope") != scope or op.get("campaign") != campaign
                    or op.get("operation") != "status" or op.get("payload") != expected):
                _reject("Квитанция включения не соответствует составу исходного плана.")
            if level == "campaigns" and slot in paused_slots and (
                    op.get("phase") == "sent" or op.get("phase") == "new" and states == {"PAUSED"}):
                continue  # perform reads sent receipts, and verifies a fresh review before any first execute.
            result = op.get("result") or {}
            if (op.get("phase") != "applied" or states != {"ACTIVE"} or result.get("provider") != "bulka"
                    or result.get("request_id") != rid or not result.get("plan_id") or result["plan_id"] != op.get("plan_id")
                    or result.get("ids") != sorted(members)):
                _reject("Включение объявлений, адсетов или ранее запущенной кампании не подтверждено.")
    return groups


def _require_paused_slots(record, entry, evidence):
    slots = _paused_slots(record, entry, evidence)
    if not slots:
        _reject("Нет подтверждённых кампаний для отдельного включения.")
    return slots


async def review_remaining_activation(w, record):
    w = _actor(w.user["tg_id"])
    entry = _entry(record["id"])
    if not entry:
        _reject("Нет исходного подтверждения запуска.")
    evidence = db.jload(entry["evidence"], {})
    slots = _require_paused_slots(record, entry, evidence)
    frozen = _guard_receipt(record, entry, check_time=False)
    await _authority(w, record, frozen)
    groups = await _remaining_tree(w, record, frozen, evidence, slots)
    campaigns, total = [], Decimal(0)
    for pair in record["preview"]["pairs"]:
        slot = str(pair["slot_index"])
        if slot in slots:
            amount = _number((frozen["daily_by_slot"][slot] if "daily_by_slot" in frozen else
                              frozen["daily"][pair["ad_account_id"]]))
            if Decimal(format(amount, ".2f")) != amount:
                _reject("Дневной бюджет оставшейся кампании нельзя показать точно.")
            total += amount
            campaigns.append({"campaign_id": groups[slot]["campaigns"][0], "creative_name": pair["creative_filename"],
                              "daily_budget": format(amount, ".2f")})
    public = {"plan_id": record["id"], "currency": frozen["review"]["currency"], "amount": format(total, ".2f"),
              "campaigns": campaigns, "expires_at": time.time() + shared.PLAN_TTL_SECONDS}
    if frozen["review"]["start"] == "tonight":
        midnight = _scheduled_start(frozen["review"])
        if not midnight or midnight.timestamp() <= time.time():
            _reject("Время старта прошло. Включение по этому расписанию невозможно.")
        public.update(start_at=frozen["review"]["start_at"], expires_at=min(public["expires_at"], midnight.timestamp()))
    review = {"public": public, "original_hash": entry["review_hash"], "finished_at": entry["finished_at"],
              "user_id": entry["user_id"], "slots": slots, "manifest_hash": _digest(groups)}
    with db.transaction():
        current = wizard._load(w, record["id"])
        if current != record or _entry(record["id"]) != entry or _scope_snapshot(current, w) != frozen["scope"]:
            _reject("Права или исходная квитанция изменились. Обновите просмотр.")
        evidence["remaining_review"] = review
        db.exe("UPDATE bulka_delivery_consents SET evidence=? WHERE plan_id=?", (db.jdump(evidence), record["id"]))
    return {**public, "review_hash": _digest(review)}


async def approve_remaining_activation(w, record, body):
    start_at = record.get("delivery_review", {}).get("review", {}).get("start_at")
    fields = {"confirm", "review_hash", "start_at"} if start_at else {"confirm", "review_hash"}
    if (not isinstance(body, dict) or set(body) != fields or body.get("start_at") != start_at or body["confirm"] is not True
            or not isinstance(body["review_hash"], str)):
        raise HTTPException(422, "Явно подтвердите просмотр включения оставшихся кампаний.")
    w = _actor(w.user["tg_id"])
    entry = _entry(record["id"])
    if not entry:
        _reject("Нет исходного подтверждения запуска.")
    evidence = db.jload(entry["evidence"], {})
    activation = evidence.get("remaining_activation")
    if activation and activation["review_hash"] == body["review_hash"]:
        return await wizard._progress(w, record)
    slots = _require_paused_slots(record, entry, evidence)
    frozen = _guard_receipt(record, entry, check_time=False)
    review = evidence.get("remaining_review")
    if (not review or review["slots"] != slots or _digest(review) != body["review_hash"]
            or review["public"].get("start_at") != start_at
            or not _valid_remaining_time(frozen["review"], review["public"]["expires_at"])
            or time.time() >= review["public"]["expires_at"]):
        _reject("Подтверждение относится к другому или истёкшему просмотру.")
    await _authority(w, record, frozen)
    groups = await _remaining_tree(w, record, frozen, evidence, slots)
    if review["manifest_hash"] != _digest(groups):
        _reject("Состав объектов после просмотра изменился.")
    with db.transaction():
        current = wizard._load(w, record["id"])
        latest = _entry(record["id"])
        already = _approved_activation(latest)
        if not (already and already["review_hash"] == body["review_hash"]):
            now = time.time()
            if (current != record or latest != entry or _scope_snapshot(current, w) != frozen["scope"]
                    or now >= review["public"]["expires_at"]):
                _reject("Время, права или исходная квитанция изменились.")
            evidence.pop("remaining_review")
            evidence["remaining_activation"] = {"review": review, "review_hash": body["review_hash"], "approved_at": now}
            db.exe("""UPDATE bulka_delivery_consents SET evidence=?,state='queued',detail=?,next_at=?,finished_at=NULL,attempts=0
                      WHERE plan_id=?""", (db.jdump(evidence), "В очереди включение оставшихся кампаний.", now, record["id"]))
            db.audit(w.user["tg_id"], "bulka_remaining_approved", {"plan": record["id"], "review_hash": body["review_hash"]})
    wake()
    return await wizard._progress(w, wizard._load(w, record["id"]))


def progress(record, result, entry, *, worker_pending=False):
    if not requested(record):
        return result
    result["can_activate"]=False
    result["can_resume"]=False
    result["can_review_remaining_activation"]=False
    result.pop("resume_snapshot",None)
    if record.get("delivery_review"):
        result["launch_review"]=record["delivery_review"]["review"]
    if not entry:
        return result
    result["can_discard_preview"]=False
    state=entry["state"]
    if worker_pending and state == "verification_required":
        state = "verifying"
    e=db.jload(entry["evidence"],{})
    result["can_review_remaining_activation"] = writes.allowed() and bool(_paused_slots(record, entry, e))
    slots=e.get("slots",{})
    failed=state in {"verification_required","expired","blocked","verifying"}
    observations=e.get("observations",{}) if failed else {}
    jobs=(result.get("batch") or {}).get("jobs",[])
    values_by_slot={}
    for job in jobs:
        key=str(job["n"])
        slot=slots.get(key,{})
        observed=observations.get(key,slot)
        uncertain=job.get("job_id") or e.get("before") and job.get("status") in {"submitted", "requires_verification"}
        status=observed.get("delivery_status","UNKNOWN" if uncertain else None)
        values_by_slot[key]={"delivery_status":status,"delivery_observed_at":observed.get("observed_at"),
                             "campaign_id":slot.get("campaign_id") or observed.get("campaign_id"),
                             "observed_root_status":observed.get("observed_root_status"),"last_verified_only":observed.get("last_verified_only",False)}
    states=[s["delivery_status"] for s in values_by_slot.values()]
    active=states.count("ACTIVE")
    delivery = ("ACTIVE" if states and active==len(states) else "PARTIAL" if active else "UNKNOWN" if "UNKNOWN" in states
                else "PAUSED" if states and all(s=="PAUSED" for s in states) else None)
    if active and active<len(record["preview"]["pairs"]) and state in {"blocked","expired","verification_required"}:
        state="partial"
    status={"queued":"queued","active":"done","scheduled":"done","expired":"expired","blocked":"failed",
            "partial":"partial","verification_required":"requires_verification"}.get(state,"running")
    if delivery=="UNKNOWN" and state in {"expired","blocked"}:
        status="requires_verification"
    public=(record.get("delivery_review") or {}).get("review") or {}
    values={"launch_state":state,"launch_detail":entry["detail"],"delivery_status":delivery,"start_at":public.get("start_at"),
            "status":status,"activation_status":state,"confirm_version":1}
    result.update(values)
    if result.get("batch"):
        result["batch"].update(values)
        for job in result["batch"].get("jobs",[]):
            job.update(values_by_slot[str(job["n"])])
    return result


class LeaseLost(Exception):
    pass


def _due(plan_id=None):
    args=[time.time(),time.time()]
    sql="SELECT * FROM bulka_delivery_consents WHERE next_at<=? AND (lease IS NULL OR lease_until<=?)"
    if plan_id:
        sql+=" AND plan_id=?"
        args.append(plan_id)
    return db.one(sql+" ORDER BY next_at,approved_at LIMIT 1",tuple(args))


def _claim(plan_id):
    with db.transaction():
        row=_due(plan_id)
        if not row:
            return None
        token=secrets.token_hex(16)
        db.exe("UPDATE bulka_delivery_consents SET lease=?,lease_until=? WHERE plan_id=?",
               (token,time.time()+LEASE_SECONDS,row["plan_id"]))
        return row["plan_id"],token


def _leased(pid, token):
    entry=_entry(pid)
    if not entry or entry["lease"]!=token or entry["lease_until"]<=time.time():
        raise LeaseLost()
    return entry


def _save(pid, token, *, state=None, detail=None, evidence=None):
    with db.transaction():
        row=_leased(pid,token)
        if evidence is not None and evidence.get("remaining_activation") != _approved_activation(row):
            _reject("Подтверждение включения оставшихся кампаний изменилось.")
        db.exe("UPDATE bulka_delivery_consents SET state=?,detail=?,evidence=?,lease_until=? WHERE plan_id=? AND lease=?",
               (state or row["state"],row["detail"] if detail is None else detail[:260],
                row["evidence"] if evidence is None else db.jdump(evidence),time.time()+LEASE_SECONDS,pid,token))


def _release(pid, token, state, detail, *, retry=False, retry_after=None):
    with db.transaction():
        entry=_leased(pid,token)
        deadline=_effective_deadline(entry,_approved_activation(entry))
        number=entry["attempts"]+1 if retry else entry["attempts"]
        when=None
        if retry and number<MAX_ATTEMPTS and time.time()<deadline:
            delay=max(retry_after or 0,min(120,5*2**min(number-1,5)))
            when=min(deadline,time.time()+delay)
        elif retry:
            state="verification_required"
            detail="Автоматическая сверка завершена. Проверьте квитанцию Булки. "+detail
        db.exe("""UPDATE bulka_delivery_consents SET state=?,detail=?,next_at=?,attempts=?,lease=NULL,
                  lease_until=NULL,finished_at=? WHERE plan_id=? AND lease=?""",
               (state,detail[:260],when,number,time.time() if when is None else None,pid,token))


def _local(pid, token):
    entry=_leased(pid,token)
    w=_actor(entry["user_id"])
    rec=wizard._load(w,pid)
    frozen=_guard_receipt(rec,entry)
    if _scope_snapshot(rec,w)!=frozen["scope"]:
        raise HTTPException(403,"Привязка кабинета или права владельца изменились после согласия.")
    _policy(w,rec,rec["preview"]["campaign"])
    evidence=db.jload(entry["evidence"],{})
    for slot,ids in (evidence.get("manifest") or {}).items():
        _check_registration(ids["campaigns"][0],evidence.get("slots",{}).get(slot))
    return w,rec,frozen


async def _check(pid,token):
    w,record,frozen=_local(pid,token)
    await _authority(w,record,frozen)
    _local(pid,token)
    _save(pid,token)
    return w,record,frozen


async def _trees(record,frozen):
    result={}
    for cab, expected in frozen["scope"]["cabinets"].items():
        scope=gateway.Scope.resolve(expected["alias"],cab)
        if asdict(scope)!=expected:
            _reject("Привязка профиля или кабинета изменилась.")
        result[cab]=await gateway.live(scope)
    return result


def _operation_key(record,slot,level):
    digest=record["delivery_review"]["review"]["review_hash"]
    return f"consented-start:{record['id']}:{digest}:{slot}:{level}"


def _physical_budget(plan,frozen,pair,ids,tree):
    currency=frozen["review"]["currency"]
    ad = pair["ad_account_id"]
    value = Decimal(frozen["daily_by_slot"][str(pair["slot_index"])] if "daily_by_slot" in frozen else frozen["daily"][ad])
    cbo=frozen["level"]=="campaign"
    for level,group in ids.items():
        for i in group:
            row=tree[level][i]
            if row.get("currency")!=currency or row.get("account_id")!=ad:
                _reject("Изменилась валюта или принадлежность созданного объекта.")
            if level=="ads":
                continue
            if "daily_budget" not in row or "lifetime_budget" not in row:
                _reject("Булка не вернула оба поля бюджета созданного объекта.")
            if row.get("lifetime_budget") not in (None,0,"0"):
                _reject("У созданного объекта появился бюджет на весь срок.")
            wanted=(value if cbo and level=="campaigns" else value/plan["adsets"] if not cbo and level=="adsets" else Decimal(0))
            actual=db.daily_limit_amount(row.get("daily_budget") if row.get("daily_budget") is not None else 0)
            if actual!=wanted:
                _reject("Фактический дневной бюджет созданного объекта отличается от согласованного.")
            if level=="adsets" and frozen["review"]["start"]=="tonight":
                verified=bulka.midnight_start({"start":"tonight","timezone":"Europe/Moscow","creation":"immediate_paused",
                    "dispatch_at":None,"start_time":row.get("start_time")})
                if not verified or verified!=datetime.fromisoformat(frozen["review"]["start_at"]):
                    _reject("Адсет не подтвердил согласованную будущую московскую полночь.")


async def _manifest(w,record,frozen,evidence, *, final=False, cabinet_snapshot=None):
    if cabinet_snapshot is None:
        trees=await _trees(record,frozen)
    else:
        cabinet, tree = cabinet_snapshot
        if cabinet not in frozen["scope"]["cabinets"] or not evidence.get("manifest"):
            _reject("Привязка профиля или кабинета изменилась.")
        trees = {cabinet: tree}
    expected=evidence.get("manifest")
    groups={}
    seen=set()
    for pair in record["preview"]["pairs"]:
        slot,ad=str(pair["slot_index"]),pair["ad_account_id"]
        if cabinet_snapshot and ad != cabinet:
            continue
        tree=trees[ad]
        _,ids,_=await wizard._created(w,record,pair,activating=True,tree=tree)
        _check_registration(ids["campaigns"][0],evidence.get("slots",{}).get(slot))
        before=evidence.get("before",{}).get(ad)
        if before is None:
            _reject("Отсутствует исходная сверка состава кабинета.")
        _physical_budget(record["preview"],frozen,pair,ids,tree)
        for level,items in ids.items():
            if seen.intersection(items) or set(before).intersection(items):
                _reject("Булка вернула повторный ID или объект, существовавший до этого запуска.")
            seen.update(items)
            op=operations._record(operations._id(_operation_key(record,slot,level))) or {}
            for identity in items:
                state=tree[level][identity]["status"]
                if state=="ACTIVE" and op.get("phase") not in {"sent","applied"}:
                    _reject("Объект включён вне согласованной операции. Запуск остановлен.")
                if state!="ACTIVE" and (final or op.get("phase")=="applied"):
                    _reject("Текущий переключатель расходится с подтверждённой операцией.")
        groups[slot]=ids
    if cabinet_snapshot and expected is not None:
        expected = {str(p["slot_index"]): expected.get(str(p["slot_index"]))
                    for p in record["preview"]["pairs"] if p["ad_account_id"] == cabinet}
    if expected is not None and groups!=expected:
        _reject("Состав новых объектов изменился после первой сверки.")
    return groups,trees


async def _create_all(pid,token,w,record,frozen,evidence):
    if "before" not in evidence:
        rows=_children(record)
        if any(r["status"]!="prepared" or r.get("job_id") or db.jload(r["receipt"],{}).get("submission_attempted") for r in rows):
            _reject("Уже была отправка без зарегистрированного исходного состава кабинетов.")
        trees=await _trees(record,frozen)
        evidence["before"]={cab:sorted({i for level in ("ads","adsets","campaigns") for i in tree[level]})
                            for cab,tree in trees.items()}
        _local(pid,token)
        _save(pid,token,evidence=evidence,state="creating",detail="Булка создаёт проверенные пары на паузе.")
    receipts=await wizard._receipts(w,record)
    for row in receipts:
        if row.get("status") in {"submitting","unknown","preparing"}:
            raise Waiting("Булка сверяет предыдущую отправку. Повторный запуск не отправлен.",uncertain=True)
        if row.get("status") not in {"prepared","submitted"} or row.get("provider_status") in {"failed","cancelled","canceled","rejected"}:
            _reject("Создание одной из согласованных пар завершилось отказом.")
    for i,row in enumerate(receipts):
        if row["status"]=="prepared":
            result=await native._confirm(native.ConfirmInput(plan_id=row["plan_id"]),w,wizard=True,
                                         execution_guard=lambda:_local(pid,token), before_submit=lambda:_check(pid,token))
            receipts[i]=result
            if result.get("status") in {"unknown","submitting"}:
                raise Waiting("Ответ о создании ещё не подтверждён. Повторная отправка запрещена.",uncertain=True)
            if result.get("status")!="submitted" or result.get("provider_status") in {"failed","cancelled","canceled","rejected"}:
                _reject("Булка не подтвердила создание одной из пар.")
    if any(row.get("provider_status")!="completed" for row in receipts):
        raise Waiting("Ожидается завершение создания всех согласованных пар.")


def _registration(cid):
    return db.one("""SELECT campaign_id,account,ad_account,keitaro_campaign_id,created_by,managed,rule_version_id,
                     rule_mode,rule_revision,deleted_at FROM fb_campaigns WHERE campaign_id=?""",(cid,))


def _check_registration(cid,slot):
    current=_registration(cid)
    if current!=(slot.get("registration") if slot else None):
        _reject("Учёт кампании, закреплённый владелец или версия правил изменились.")


def _register_verified_ads(alias, cabinet, ids, tree):
    campaign = tree["campaigns"][ids["campaigns"][0]]
    for ad_id in ids["ads"]:
        ad = tree["ads"][ad_id]
        adset = tree["adsets"][ad["adset_id"]]
        scope = (alias, cabinet, adset["id"], campaign["id"])
        previous = db.one("SELECT account_id,ad_account_id,adset_id,campaign_id,currency FROM fb_ads WHERE ad_id=?", (ad_id,))
        if previous:
            saved_scope = tuple(previous[key] for key in ("account_id", "ad_account_id", "adset_id", "campaign_id"))
            if saved_scope != scope or previous["currency"] not in (None, "", ad["currency"]):
                _reject("Сохранённая привязка объявления расходится с подтверждённым запуском.")
            if not previous["currency"]:
                db.exe("UPDATE fb_ads SET currency=? WHERE ad_id=?", (ad["currency"], ad_id))
            continue
        db.exe("""INSERT INTO fb_ads(ad_id,account_id,ad_account_id,adset_id,campaign_id,currency,
                   name,adset_name,campaign_name,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
               (ad_id, *scope, ad["currency"], ad.get("name"), adset.get("name"), campaign.get("name"), db.now()))


def _reserve(w,record,frozen,groups,trees,evidence,pid,token):
    if evidence.get("slots"):
        return
    with db.transaction():
        _local(pid,token)
        saved=wizard._load(w,pid)
        plan=saved["preview"]
        slots={}
        for pair in plan["pairs"]:
            slot,ad=str(pair["slot_index"]),pair["ad_account_id"]
            cid=groups[slot]["campaigns"][0]
            _check_registration(cid,None)
            selected=plan.get("rule_version_id")
            assigned=plan["per_ad"][ad].get("rule_policy")
            if selected is not None and not assigned:
                _reject("У согласованного запуска утрачены закреплённые правила.")
            alias = frozen["scope"]["cabinets"][ad]["alias"]
            autopilot.manage(cid,alias,ad,trees[ad]["campaigns"][cid].get("name") or pair["creative_filename"],
                             int(plan["campaign"]["id"]),saved["user_id"],managed=False)
            if assigned:
                rule_presets.attach_launch_policy(saved["user_id"],cid,assigned)
                _register_verified_ads(alias, ad, groups[slot], trees[ad])
            slots[slot]={"campaign_id":cid,"delivery_status":"PAUSED","observed_at":trees[ad]["at"],"registration":_registration(cid)}
        evidence.update(slots=slots,manifest=groups)
        _save(pid,token,evidence=evidence)
        saved["attached"]=groups
        db.set_setting(wizard.PREFIX+pid,db.jdump(saved))


def _parent_intent(pid,token,record,evidence,slot):
    with db.transaction():
        _local(pid,token)
        item=evidence["slots"][slot]
        preview=record["preview"]
        if "rule_version_id" not in preview or preview.get("rule_version_id") is not None:
            db.exe("UPDATE fb_campaigns SET managed=1 WHERE campaign_id=?",(item["campaign_id"],))
        item.update(delivery_status="UNKNOWN",observed_at=None,registration=_registration(item["campaign_id"]))
        _save(pid,token,evidence=evidence)


async def _verify_slot(w,record,pair,frozen,evidence,pid,token, *, sequence):
    slot,ad=str(pair["slot_index"]),pair["ad_account_id"]
    scope=gateway.Scope.resolve(frozen["scope"]["cabinets"][ad]["alias"],ad)
    tree = sequence.tree if sequence.scope == scope else await gateway.live(scope)
    _,ids,_=await wizard._created(w,record,pair,activating=True,tree=tree)
    if ids!=evidence["manifest"][slot]:
        _reject("Состав включённой кампании не совпадает с исходным планом.")
    _physical_budget(record["preview"],frozen,pair,ids,tree)
    if not all(tree[level][i]["status"]=="ACTIVE" for level,items in ids.items() for i in items):
        _reject("Включение кампании и её дочерних объектов ещё не подтверждено.")
    evidence["slots"][slot].update(delivery_status="ACTIVE",observed_at=tree["at"])
    _save(pid,token,evidence=evidence)


async def _observe_failure(pid,token, *, online=True):
    entry=_leased(pid,token)
    evidence=db.jload(entry["evidence"],{})
    if "before" not in evidence:
        return
    observations={}
    for slot,item in evidence.get("slots",{}).items():
        observations[slot]={"campaign_id":item["campaign_id"],"delivery_status":"UNKNOWN"}
        if item.get("delivery_status")=="ACTIVE" and item.get("observed_at"):
            observations[slot].update(delivery_status="ACTIVE",observed_at=item["observed_at"],last_verified_only=True)
    evidence["observations"]=observations
    _save(pid,token,evidence=evidence)
    if not online:
        return
    try:
        w=_actor(entry["user_id"])
        record=wizard._load(w,pid)
        frozen=_guard_receipt(record,entry,check_time=False)
        if _scope_snapshot(record,w)!=frozen["scope"]:
            return
        cab=record["ad_accounts"][0]
        scope=gateway.Scope.resolve(frozen["scope"]["cabinets"][cab]["alias"],cab)
        grants=await gateway.request(scope,"GET","granted")
        if not all(isinstance(grants.get(k),list) and scope.alias in grants[k] for k in ("base","granted","fence")):
            return
        trees=await _trees(record,frozen)
    except (HTTPException,gateway.Unavailable):
        return
    for pair in record["preview"]["pairs"]:
        slot,ad=str(pair["slot_index"]),pair["ad_account_id"]
        row=native._plan_for_request(record["user_id"],wizard._child_request(record,pair["slot_index"]))
        if not row or not row["job_id"]:
            continue
        out={"delivery_status":"UNKNOWN"}
        tree=trees[ad]
        try:
            _,ids,_=await wizard._created(w,record,pair,activating=True,tree=tree)
            cid=ids["campaigns"][0]
            if (cid in evidence["before"].get(ad,[]) or
                any(set(v)&set(evidence["before"].get(ad,[])) for v in ids.values()) or
                slot in evidence.get("manifest",{}) and evidence["manifest"][slot]!=ids):
                _reject("Состав не совпадает с исходной сверкой.")
            out.update(campaign_id=cid,observed_root_status=tree["campaigns"][cid]["status"],observed_at=tree["at"])
            _physical_budget(record["preview"],frozen,pair,ids,tree)
            rid=operations._id(_operation_key(record,slot,"campaigns"))
            op=operations._record(rid) or {}
            if op.get("phase")=="sent" and slot in evidence.get("slots",{}):
                scope=gateway.Scope.resolve(frozen["scope"]["cabinets"][ad]["alias"],ad)
                wire=await gateway.request(scope,"GET","v2/requests/"+rid)
                await operations._settle(scope,op,wire)
                op=operations._record(rid)
            if out["observed_root_status"]=="PAUSED" and op.get("phase") not in {"sent","applied"}:
                out["delivery_status"]="PAUSED"
            elif (op.get("phase")=="applied" and slot in evidence.get("slots",{})
                  and all(tree[level][i]["status"]=="ACTIVE" for level,items in ids.items() for i in items)):
                _check_registration(cid,evidence["slots"][slot])
                out["delivery_status"]="ACTIVE"
        except gateway.TemporaryUnavailable:
            observations[slot]=out
            break
        except (HTTPException,gateway.Unavailable):
            pass
        observations[slot]=out
    _save(pid,token,evidence=evidence)
    if (len(observations)==len(record["preview"]["pairs"]) and all(
        obs.get("delivery_status")=="ACTIVE" and not obs.get("last_verified_only") and obs.get("observed_at")
        for obs in observations.values())):
        for slot,obs in observations.items():
            if slot not in evidence.get("slots",{}):
                return False
            evidence["slots"][slot].update(delivery_status="ACTIVE",observed_at=obs["observed_at"])
        _save(pid,token,evidence=evidence)
        return True
    return False


def _finish(w,pid,token,state):
    with db.transaction():
        _local(pid,token)
        saved=wizard._load(w,pid)
        saved["activated_at"]=db.now()
        db.set_setting(wizard.PREFIX+pid,db.jdump(saved))
        db.audit(w.user["tg_id"],"bulka_start_verified",{"plan":pid,"state":state})
        _release(pid,token,state, "Включение подтверждено. Адсеты начнут работу по московской полуночи." if state=="scheduled"
                 else "Булка подтвердила включение новых объектов.")


def _finish_observed(pid,token):
    with db.transaction():
        entry=_leased(pid,token)
        w=_actor(entry["user_id"])
        record=wizard._load(w,pid)
        frozen=_guard_receipt(record,entry,check_time=False)
        if _scope_snapshot(record,w)!=frozen["scope"]:
            raise HTTPException(403,"Доступ к кабинету изменился.")
        for slot in db.jload(entry["evidence"],{})["slots"].values():
            _check_registration(slot["campaign_id"],slot)
        start=frozen["review"]["start_at"]
        state="scheduled" if start and datetime.fromisoformat(start).timestamp()>time.time() else "active"
        record["activated_at"]=db.now()
        db.set_setting(wizard.PREFIX+pid,db.jdump(record))
        db.audit(w.user["tg_id"],"bulka_start_reconciled",{"plan":pid,"state":state})
        _release(pid,token,state,"По квитанциям и текущим состояниям подтверждено ранее выполненное включение.")


async def _work(pid,token):
    entry=_leased(pid,token)
    activation=_approved_activation(entry)
    if time.time()>=_effective_deadline(entry,activation):
        if await _observe_failure(pid,token):
            _finish_observed(pid,token)
            return
        _release(pid,token,"expired","Согласованное время истекло. Новые команды не отправлены.")
        return
    w,record,frozen=await _check(pid,token)
    evidence=db.jload(entry["evidence"],{})
    if activation:
        slots=activation["review"]["slots"]
        levels=("campaigns",)
        groups=await _remaining_tree(w,record,frozen,evidence,slots,approved=True)
    else:
        levels=("ads","adsets","campaigns")
        await _create_all(pid,token,w,record,frozen,evidence)
        _save(pid,token,state="verifying",detail="Идентификаторы, бюджеты и время старта сверяются в кабинете.")
        groups,trees=await _manifest(w,record,frozen,evidence)
        _reserve(w,record,frozen,groups,trees,evidence,pid,token)
    _save(pid,token,evidence=evidence,state="activating",detail="Булка включает проверенные объекты. Кампании включаются последними.")
    sequence = operations.StatusSequence()
    level_names = {"ads": "объявления", "adsets": "адсеты", "campaigns": "кампанию"}
    targets = [pair for pair in record["preview"]["pairs"] if not activation or str(pair["slot_index"]) in slots]
    for level in levels:
        for index, pair in enumerate(targets, 1):
            slot,ad=str(pair["slot_index"]),pair["ad_account_id"]
            _save(pid, token, detail=f"Включаем {level_names[level]}. Кампания {index} из {len(targets)}.")
            ids=groups[slot]
            key=_operation_key(record,slot,level)
            scope=gateway.Scope.resolve(frozen["scope"]["cabinets"][ad]["alias"],ad)
            async def before_execute():
                await _check(pid,token)
                if activation:
                    await _remaining_tree(w,record,frozen,evidence,slots,approved=True)
                elif len(frozen["scope"]["cabinets"]) > 1:
                    await _manifest(w,record,frozen,evidence)
                _local(pid,token)
            async def validate_status_snapshot(tree):
                if not activation:
                    await _manifest(w,record,frozen,evidence,cabinet_snapshot=(ad,tree))
                    _local(pid,token)
                    if level=="campaigns":
                        _parent_intent(pid,token,record,evidence,slot)
                    return
                await _remaining_tree(w,record,frozen,evidence,slots,approved=True,cabinet_snapshot=(ad,tree))
                _, current, _ = await wizard._created(w,record,pair,activating=True,tree=tree)
                if (current != ids or tree["campaigns"][ids["campaigns"][0]]["status"] != "PAUSED"
                        or any(tree[kind][identity]["status"] != "ACTIVE" for kind in ("ads","adsets") for identity in ids[kind])):
                    _reject("Состав или статус оставшейся кампании изменился перед включением.")
                _physical_budget(record["preview"],frozen,pair,ids,tree)
                _parent_intent(pid,token,record,evidence,slot)
            def guard():
                _local(pid,token)
            try:
                await operations.perform(scope,key,ids["campaigns"][0],"status",level,ids[level],{"status":"ACTIVE"},guard,
                                         before_execute=before_execute, sequence=sequence,
                                         validate_status_snapshot=validate_status_snapshot)
            except gateway.Unavailable as error:
                op=operations._record(operations._id(key)) or {}
                if op.get("phase")=="sent":
                    raise Waiting("Ожидается квитанция включения. Повторная отправка запрещена.",
                                  uncertain=True,retry_after=getattr(error,"retry_after",None)) from None
                if isinstance(error,gateway.TemporaryUnavailable):
                    raise Waiting(str(error),retry_after=error.retry_after) from None
                _reject(str(error))
            if level=="campaigns":
                await _verify_slot(w,record,pair,frozen,evidence,pid,token,sequence=sequence)
    await _check(pid,token)
    await _manifest(w,record,frozen,evidence,final=True)
    _finish(w,pid,token,"scheduled" if frozen["review"]["start"]=="tonight" else "active")


async def run_due(plan_id=None):
    claim=_claim(plan_id)
    if not claim:
        return False
    pid,token=claim
    try:
        try:
            await _work(pid,token)
        except Waiting as error:
            if await _observe_failure(pid,token,online=not error.retry_after):
                _finish_observed(pid,token)
                return True
            _release(pid,token,"verification_required" if error.uncertain else "verifying",str(error),retry=True,retry_after=error.retry_after)
        except gateway.TemporaryUnavailable as error:
            await _observe_failure(pid,token,online=False)
            _release(pid,token,"verifying",str(error),retry=True,retry_after=error.retry_after)
        except HTTPException as error:
            if error.status_code in {429,502,503,504}:
                retry_after=bulka._retry_after((error.headers or {}).get("Retry-After"))
                await _observe_failure(pid,token,online=False)
                _release(pid,token,"verifying",str(error.detail),retry=True,retry_after=retry_after)
                return True
            entry=_leased(pid,token)
            state="expired" if time.time()>=_effective_deadline(entry,_approved_activation(entry)) else "blocked"
            await _observe_failure(pid,token)
            _release(pid,token,state,str(error.detail))
        except (gateway.Unavailable,rule_presets.PolicyError,bulka.BulkaError) as error:
            await _observe_failure(pid,token)
            _release(pid,token,"blocked",str(error))
        except Exception as error:
            db.audit(None,"bulka_delivery_error",{"plan":pid,"type":type(error).__name__})
            _release(pid,token,"verification_required","Сбой проверки квитанции. Сохранённые отправки требуют сверки.",retry=True)
    except LeaseLost:
        pass
    except Exception as error:
        db.audit(None,"bulka_delivery_recovery_error",{"plan":pid,"type":type(error).__name__})
        try:
            _release(pid,token,"verification_required","Не удалось завершить сверку сохранённой квитанции.",retry=True)
        except LeaseLost:
            pass
    return True


def wake():
    global _task
    if _task is not None and not _task.done() or not _due():
        return
    _task=asyncio.get_running_loop().create_task(run_due())

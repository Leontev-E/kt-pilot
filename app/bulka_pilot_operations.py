"""Reconcile cabinet-scoped Bulka operations against their durable wire receipt and live hierarchy."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import json
import re
import time

from . import bulka_autopilot as gateway
from . import db, writes


_PREFIX = "ktp.bulka.operation:"
_LEVELS = {"campaigns", "adsets", "ads"}
# Cabinet currencies recognized by Bulka's cabinet_financials and billing catalogues.
_CABINET_CURRENCIES = frozenset(
    "AED ARS AUD BDT BOB BRL CAD CHF CLP CNY COP CRC CZK DKK DZD EGP EUR GBP GTQ HKD HNL HUF IDR ILS INR ISK "
    "JPY KES KRW LKR MOP MXN MYR NGN NIO NOK NZD PEN PHP PKR PLN PYG QAR RON RSD RUB SAR SEK SGD THB TRY TWD "
    "UAH USD UYU VND ZAR".split()
)


def _fail(reason):
    raise gateway.Unavailable(reason)


def _id(key):
    if not isinstance(key, str) or not key or len(key) > 400:
        _fail("Не задан постоянный идентификатор подтверждённой операции КТ.")
    return "ktp-and-op-" + hashlib.sha256(key.encode()).hexdigest()


def _record(request_id):
    value = db.get_setting(_PREFIX + request_id)
    if not value:
        return None
    result = db.jload(value)
    if not isinstance(result, dict) or result.get("request_id") != request_id:
        _fail("Квитанция операции Булки повреждена. Требуется сверка.")
    return result


def _save(record):
    db.set_setting(_PREFIX + record["request_id"], db.jdump(record))


def _pending_records(scope,targets,exclude=None):
    target_ids = {row["id"] for row in targets}
    for row in db.q("SELECT value FROM settings WHERE substr(key,1,?)=?", (len(_PREFIX), _PREFIX)):
        record = db.jload(row["value"], {})
        if record.get("phase") not in {"sent","partial"} or record.get("request_id") == exclude:
            continue
        given = record.get("scope", {})
        if given.get("alias") != scope.alias or given.get("cabinet") != scope.cabinet:
            continue
        ids = set(record.get("partial_targets",[])) if record["phase"]=="partial" else set(record.get("protected", []))
        if ids & target_ids:
            yield record


def pending_conflict(scope,targets,*,exclude=None):
    return next(_pending_records(scope,targets,exclude),None) is not None


def _target(snapshot, scope, level, identity, *, currency="USD"):
    row = snapshot.get(level, {}).get(identity)
    if (level not in _LEVELS or not isinstance(row, dict) or row.get("id") != identity
            or row.get("account_id") != scope.cabinet or not isinstance(row.get("currency"), str)
            or row["currency"] not in _CABINET_CURRENCIES or currency is not None and row["currency"] != currency):
        _fail("Булка не подтвердила объект, кабинет и ожидаемую валюту.")
    return row


def _receipt_currency(record):
    # Status journals created before cabinet currency was pinned admitted only USD.
    code = record.get("currency", "USD") if record["operation"] == "status" else "USD"
    if not isinstance(code, str) or code not in _CABINET_CURRENCIES:
        _fail("В сохранённой квитанции отсутствует подтверждённая валюта кабинета.")
    return code


def _active_children(tree, level, parent_field, parent):
    return [v for v in tree[level].values() if v.get(parent_field) == parent
            and v.get("status") not in {"DELETED", "ARCHIVED"}]


def _parent_for(campaign, identity):
    return campaign.get(identity) if isinstance(campaign,dict) else campaign


def _budget_minor(record, identity):
    params=record['payload']['params']
    if params['mode']=='absolute':return int(Decimal(params['value'])*100)
    current=Decimal(record['daily_minor'][identity])
    return int((current*(1+Decimal(params['value'])/100)).quantize(Decimal(1),rounding=ROUND_HALF_UP))


def _status_pending(scope,campaign):
    ids=set(campaign.values()) if isinstance(campaign,dict) else {campaign}
    return any(r['campaign_id'] in ids for r in db.q("SELECT campaign_id FROM fb_proposals WHERE account=? AND status='bulka_pending'",(scope.alias,)))


def _input_proof(tree, scope, campaign, operation, targets, params, *, roi_paused_ads=None,require_paused_parent=False):
    selected = []
    currency = None if operation == "status" else "USD"
    for target in targets:
        level, identity = target["level"], target["id"]
        row = _target(tree, scope, level, identity, currency=currency)
        currency = row["currency"]
        if (identity if level == "campaigns" else row.get("campaign_id")) != _parent_for(campaign,identity):
            _fail("Цель больше не принадлежит выбранной кампании Булки.")
        if row.get("status") not in {"ACTIVE", "PAUSED"}:
            _fail("Булка не подтвердила текущий переключатель цели.")
        selected.append(row)
    protected = set(campaign.values()) if isinstance(campaign,dict) else {campaign}
    protected.update(r['id'] for r in selected)
    before = {"protected": sorted(protected), "states": {r["id"]: r["status"] for r in selected}}
    if operation == "status":
        before["currency"] = currency
    if require_paused_parent:
        if any(_target(tree,scope,"adsets",r.get("adset_id"),currency=currency).get("status")!="PAUSED" for r in selected):
            _fail("Родитель копии не на паузе; подготовка объявлений остановлена.")
    if operation == "console.budget":
        if any(not gateway._number(r.get("daily_budget")) or Decimal(str(r["daily_budget"])) <= 0
               or r.get("lifetime_budget") not in (None, 0) for r in selected):
            _fail("Дневной бюджет USD каждого выбранного объекта не подтверждён.")
        before['daily_minor']={r['id']:int(Decimal(str(r['daily_budget']))*100) for r in selected}
    if operation == "delete":
        target = targets[0]
        if target["level"] == "campaigns":
            if (_active_children(tree, "adsets", "campaign_id", campaign)
                    or _active_children(tree, "ads", "campaign_id", campaign)):
                _fail("В кампании появились дочерние объекты. Удаление пустой кампании отменено.")
        elif roi_paused_ads is not None:
            children=_active_children(tree,"ads","adset_id",target["id"])
            if (not children or {r["id"] for r in children}!=set(roi_paused_ads) or
                    any(_target(tree,scope,"ads",r["id"]).get("status")!="PAUSED" or
                        r.get("campaign_id")!=campaign for r in children)):
                _fail("Удаление по ROI требует подтверждённой паузы каждого объявления именно этого адсета.")
        elif any(r["status"] != "PAUSED" for r in selected):
            _fail("Подтверждённое удаление адсета требует его текущего состояния PAUSED.")
        before["children"] = [r["id"] for r in _active_children(tree, "ads", "adset_id", target["id"])]
    if operation == "console.duplicate":
        target = targets[0]
        children = _active_children(tree, "ads", "adset_id" if target["level"] == "adsets" else "campaign_id", target["id"])
        if not children:
            _fail("У источника копирования нет подтверждённых объявлений.")
        source = {}
        for ad in children:
            ad = _target(tree,scope,"ads",ad["id"])
            name, state = ad.get("name"), ad.get("status")
            if not name or state not in {"ACTIVE","PAUSED"} or (name in source and source[name]!=state):
                _fail("Нельзя однозначно восстановить переключатели исходных объявлений.")
            source[name]=state
        before.update(source_ads=source, source_count=len(children),
                      existing_ids=sorted(set(tree["campaigns"]) | set(tree["adsets"]) | set(tree["ads"])))
    return before


def _review_matches(receipt, record, scope):
    payload, operation = record["payload"], record["operation"]
    summary = receipt.get("summary")
    if (receipt.get("request_id") != record["request_id"] or receipt.get("connection_id") != scope.connection
            or receipt.get("operation") != operation or receipt.get("review") != payload
            or not re.fullmatch(r"pbr_[a-f0-9]{64}", str(receipt.get("plan_id","")))
            or (record.get("plan_id") and record["plan_id"] != receipt["plan_id"])
            or not isinstance(summary,dict) or summary.get("requires_confirmation") is not True):
        _fail("Квитанция Булки не соответствует профилю и сохранённому действию.")
    targets, params = payload["targets"], payload["params"]
    changes = summary.get("changes")
    if not isinstance(changes,list) or len(changes)!=len(targets) or not all(isinstance(v,dict) for v in changes):
        _fail("План Булки не подтвердил точные цели.")
    expected = {(r["id"],r["level"]) for r in targets}
    currency = _receipt_currency(record)
    if {(r.get("id"),r.get("level")) for r in changes} != expected or any(r.get("currency")!=currency for r in changes):
        _fail("Состав целей или валюта изменились.")
    if not isinstance(summary.get("step_count"),int) or not 1<=summary["step_count"]<=10000:
        _fail("Отсутствует число проверенных шагов Булки.")
    if operation!="console.duplicate" and summary["step_count"]!=len(targets):
        _fail("Число шагов расходится с выбранными объектами.")
    for change in changes:
        if operation in {"status","delete"}:
            if (str(change.get("account_id","")).removeprefix("act_")!=scope.cabinet
                    or change.get("before_status")!=record["states"][change["id"]]
                    or change.get("after_status")!=params.get("status")
                    or change.get("delete") is not (operation=="delete")
                    or summary.get("destructive") is not (operation=="delete")):
                _fail("Булка не подтвердила состояние или признаки удаления цели.")
        elif operation=="console.budget":
            if (change.get("field")!="daily_budget" or change.get("before_minor")!=record['daily_minor'][change['id']]
                    or not gateway._number(change.get("after_minor"),whole=True)
                    or int(change["after_minor"])!=_budget_minor(record,change["id"])):
                _fail("Изменились уровень или единицы проверяемого бюджета.")
        elif operation=="console.duplicate":
            if (change.get("copies")!=params["copies"] or change.get("status")!="PAUSED" or change.get("scope_preserved") is not True
                    or (change["level"]=="adsets" and change.get("target_parent_id")!=record["campaign"])):
                _fail("План копирования не подтвердил родителя, количество и PAUSED.")


def _readback(tree, scope, receipt, record):
    operation, payload = record["operation"],record["payload"]
    targets,params=payload["targets"],payload["params"]
    steps=receipt["summary"]["step_count"]
    owner_accepted=(receipt.get("status")==receipt.get("execution_state")=="reconciled"
                    and (receipt.get("reconciliation") or {}).get("accepted") is True)
    if (receipt.get("unknown_outcome") is not False or
            (not owner_accepted and (receipt.get("status")!="completed" or receipt.get("execution_state")!="completed"
                                     or receipt.get("completed_steps")!=steps))):
        _fail("Исполнение Булки ещё не подтверждено. Повторная отправка заблокирована.")
    events=receipt.get("events") or []
    attempts=[r for r in events if r.get("status")=="attempted"]
    acknowledgements=[r for r in events if r.get("status")=="acknowledged"]
    by_step={r.get("step"):r for r in acknowledgements}
    all_steps={r.get("step") for r in attempts}
    if (len(attempts)!=steps or len(all_steps)!=steps or not set(by_step)<=all_steps or
            ((not owner_accepted or operation=="console.duplicate") and
             (len(acknowledgements)!=steps or len(by_step)!=steps or all_steps!=set(by_step)))):
        _fail("Квитанция не содержит полного набора попыток и подтверждений.")
    if operation=="console.duplicate":
        return _copied(tree,scope,receipt,record,attempts,by_step)
    ids=[t["id"] for t in targets]
    if ({r.get("path") for r in attempts}!=set(ids) or
            any(r.get("method")!=("DELETE" if operation=="delete" else "POST") for r in attempts)):
        _fail("Пути записей не соответствуют проверенным целям.")
    for t in targets:
        level,identity=t["level"],t["id"]
        if operation=="delete":
            remaining=tree[level].get(identity)
            if remaining and remaining.get("status")!="DELETED":
                _fail("После квитанции объект всё ещё присутствует в кабинете.")
            descendants=(("ads","adset_id"),) if level=="adsets" else (("ads","campaign_id"),("adsets","campaign_id"))
            if any(_active_children(tree,kind,field,identity) for kind,field in descendants):
                _fail("После удаления остались дочерние объекты.")
            continue
        observed=_target(tree,scope,level,identity,currency=_receipt_currency(record))
        if (identity if level=="campaigns" else observed.get("campaign_id"))!=_parent_for(record["campaign"],identity):
            _fail("Изменилась принадлежность объекта при подтверждении.")
        if operation=="console.budget":
            if (not gateway._number(observed.get("daily_budget")) or Decimal(str(observed["daily_budget"]))*100!=_budget_minor(record,identity)
                    or observed.get("lifetime_budget") not in (None,0)):
                _fail("Текущий дневной бюджет не совпал с запрошенным.")
        elif observed.get("status")!=params["status"]:
            _fail("Текущий переключатель не совпал с запрошенным.")
    return {"provider":"bulka","ids":ids,"request_id":record["request_id"],"plan_id":receipt["plan_id"]}


def _no_effect(tree,scope,record):
    operation=record["operation"]
    currency = _receipt_currency(record)
    for t in record["payload"]["targets"]:
        row=tree[t['level']].get(t['id'])
        if (not row or row.get('account_id')!=scope.cabinet or row.get('currency')!=currency
                or row.get('status')!=record['states'][t['id']]):
            return False
        if operation=="status" and (row.get("id") != t["id"] or
                (t["id"] if t["level"]=="campaigns" else row.get("campaign_id")) != _parent_for(record["campaign"],t["id"])):
            return False
        if operation=='console.budget':
            if not gateway._number(row.get('daily_budget')) or Decimal(str(row['daily_budget']))*100!=record['daily_minor'][t['id']]:
                return False
        if operation=='delete':
            field='adset_id' if t['level']=='adsets' else 'campaign_id'
            if {r['id'] for r in _active_children(tree,'ads',field,t['id'])}!=set(record.get('children',[])):
                return False
            if t['level']=='campaigns' and _active_children(tree,'adsets','campaign_id',t['id']):return False
    if operation=='console.duplicate':
        old=set(record['existing_ids'])
        for kind in ('campaigns','adsets','ads'):
            if set(tree[kind])-old:return False
    return True


def _release(record,phase,receipt):
    with db.transaction():
        latest=_record(record['request_id'])
        if latest and latest.get('phase') not in ('applied','rejected','reconciled_no_effect'):
            latest['phase']=phase
            if phase=='partial':
                roots={r['id'] for r in record['payload']['targets']}
                roots.update(e['id'] for e in receipt.get('events',[]) if e.get('status')=='acknowledged' and gateway.identifier(e.get('id')))
                latest['partial_targets']=sorted(roots)
            _save(latest)


class StatusSequence:
    """Pass the last verified read to the next review in the same cabinet, never to dispatch."""

    def __init__(self):
        self.scope = self.tree = None

    def take(self, scope):
        tree = self.tree if self.scope == scope else None
        self.scope = self.tree = None
        return tree


async def _settle(scope,record,receipt, *, sequence=None):
    _review_matches(receipt,record,scope)
    state=receipt.get('status')
    terminal=(state==receipt.get('execution_state') and receipt.get('unknown_outcome') is False)
    count=receipt.get('completed_steps')
    ack=sum(e.get('status')=='acknowledged' for e in receipt.get('events',[]))
    expiry=receipt.get('expires_at')
    if terminal and count==ack==0 and (state=='failed' or
            (state=='reviewed' and isinstance(expiry,(int,float)) and expiry<=time.time() and not receipt.get('events'))):
        _release(record,'rejected',receipt);_fail("Булка подтвердила отсутствие выполненных шагов; запрос не повторён.")
    if terminal and state=='reconciled' and (receipt.get('reconciliation') or {}).get('accepted') is False:
        none=_no_effect(await gateway.live(scope),scope,record)
        phase=('rejected' if count==ack==0 else 'reconciled_no_effect') if none else 'partial'
        _release(record,phase,receipt)
        _fail("Сверка завершена. Текущее состояние целей совпадает с исходным." if none else
              "Результат сверки частичный. Проверьте именно затронутые объекты.")
    if state=='failed' and terminal and ack:
        _release(record,'partial',receipt);_fail("Булка выполнила только часть шагов. Требуется сверка затронутых объектов.")
    try:
        tree = await gateway.live(scope)
        result=_readback(tree,scope,receipt,record)
    except gateway.Unavailable:
        if state=='reconciled' and terminal:_release(record,'partial',receipt)
        raise
    with db.transaction():
        scope.check();latest=_record(record['request_id'])
        if latest.get("phase") in {"rejected","reconciled_no_effect"}:_fail("Решение уже закрыто другой сверкой.")
        latest.update(phase="applied",result=result);_save(latest)
    if sequence is not None:
        sequence.scope, sequence.tree = scope, tree
    return result


async def reconcile_pending(scope,targets):
    for record in list(_pending_records(scope,targets))[:12]:
        try:
            receipt=await gateway.request(scope,"GET","v2/requests/"+record['request_id'])
            await _settle(scope,record,receipt)
        except gateway.Unavailable:
            continue
    return pending_conflict(scope,targets)


def _copied(tree, scope, receipt, record, attempts, acknowledged):
    details=(receipt.get("result") or {}).get("events") or []
    verified={r["step"]:r["readback"] for r in details if r.get("readback_status")=="verified" and isinstance(r.get("readback"),dict)}
    old=set(record["existing_ids"]);created={};ads=[]
    edges={"campaign":"campaigns","adset":"adsets","creative":"adcreatives","ad":"ads"}
    for attempt in attempts:
        kind=attempt.get("kind");step=attempt.get("step");identity=acknowledged[step].get("id")
        if (kind not in edges or attempt.get("method")!="POST" or attempt.get("path")!="act_"+scope.cabinet+"/"+edges[kind]
                or not gateway.identifier(identity) or identity in old or identity in created):
            _fail("Не подтверждён новый идентификатор копии именно в этом кабинете.")
        created[identity]=kind
        if kind=="creative":continue
        fresh=_target(tree,scope,edges[kind],identity);proof=verified.get(step) or {}
        if (proof.get("id")!=identity or str(proof.get("account_id","")).removeprefix("act_")!=scope.cabinet
                or proof.get("status")!="PAUSED" or fresh.get("status")!="PAUSED"
                or any(fresh.get(k)!=proof.get(k) for k in ("name","campaign_id","adset_id"))):
            _fail("Квитанция и текущая иерархия не подтверждают PAUSED-копию.")
    target=record["payload"]["targets"][0];count=record["payload"]["params"]["copies"]
    sets={k for k,v in created.items() if v=="adset"}
    campaigns={k for k,v in created.items() if v=="campaign"}
    roots=sets if target["level"]=="adsets" else campaigns
    if len(roots)!=count or not sets or (target["level"]=="adsets" and campaigns):
        _fail("Число созданных объектов расходится с запросом.")
    allowed_campaigns=campaigns or {record["campaign"]}
    if any(tree["adsets"][s].get("campaign_id") not in allowed_campaigns for s in sets):
        _fail("Новые адсеты принадлежат другой кампании.")
    for identity,kind in created.items():
        if kind!="ad":continue
        obj=tree["ads"][identity];parent=obj.get("adset_id")
        desired=record["source_ads"].get(obj.get("name"))
        if not desired or parent not in sets or obj.get("campaign_id")!=tree["adsets"][parent].get("campaign_id"):
            _fail("Не удалось подтвердить объявления копии и переключатели их источника.")
        ads.append({"id":identity,"adset_id":parent,"campaign_id":obj["campaign_id"],"ad_account_id":scope.cabinet,"_source_status":desired})
    if len(ads)!=record["source_count"]*count or any(not any(a["adset_id"]==s for a in ads) for s in sets):
        _fail("Число дочерних объявлений не подтверждено.")
    return {"provider":"bulka","ids":sorted(roots),"adsets":sorted(sets),"ads":ads,"request_id":record["request_id"],"plan_id":receipt["plan_id"]}


async def perform(scope, key, campaign, operation, level, ids, params, guard, *, empty_campaign=False,before_execute=None,
                  validate_status_snapshot=None,roi_paused_ads=None,require_paused_parent=False,creation_policy=None,sequence=None):
    rid=_id(key)
    valid_parents = (operation in {"console.budget","status"} and set(campaign)==set(ids) and all(gateway.identifier(i) for i in campaign.values())
                     if isinstance(campaign,dict) else gateway.identifier(campaign))
    if (level not in _LEVELS or not valid_parents or not 1<=len(ids)<=50
            or any(not gateway.identifier(i) for i in ids) or len(set(ids))!=len(ids)):
        _fail("Нужны уникальные идентификаторы целей и их кампании.")
    targets=[{"level":level,"id":v} for v in sorted(ids)]
    payload={"account":scope.alias,"targets":targets,"params":params}
    def authorize():
        scope.check();writes.require_enabled();guard()
        if roi_paused_ads is not None:
            from .profit_hold import RULE
            proposal=db.one("SELECT account,campaign_id,adset_id,rule,action,status FROM fb_proposals WHERE id=?",
                            (key.removeprefix("profitdelete:proposal:"),))
            if (not proposal or (proposal['account'],proposal['campaign_id'],proposal['adset_id'])!=(scope.alias,campaign,ids[0])
                    or proposal['rule']!=RULE or proposal['action']!='delete_adset'
                    or proposal['status'] not in ('executing','answering','approved')):
                _fail("Решение на удаление по ROI больше не подтверждено.")
    authorize()
    initial = sequence.take(scope) if sequence is not None and operation == "status" else None
    record=_record(rid)
    if record is None:
        proof=_input_proof(initial if initial is not None else await gateway.live(scope),scope,campaign,operation,targets,params,
                           roi_paused_ads=roi_paused_ads,require_paused_parent=require_paused_parent)
        if pending_conflict(scope,[{"id":i} for i in proof["protected"]]):
            await reconcile_pending(scope,[{"id":i} for i in proof["protected"]])
        with db.transaction():
            record=_record(rid)
            if record is None:
                if pending_conflict(scope,[{"id":i} for i in proof["protected"]]):
                    _fail("Предыдущая операция в этой кампании ожидает сверки.")
                if _status_pending(scope,campaign):
                    _fail("В этой кампании ожидается квитанция изменения статуса.")
                record={"request_id":rid,"logical_key":key,"created_at":db.now(),"scope":asdict(scope),"operation":operation,"campaign":campaign,"creation_policy":creation_policy,
                        "roi_paused_ads":sorted(roi_paused_ads) if roi_paused_ads is not None else None,
                        "payload":deepcopy(payload),"phase":"new",**proof}
                _save(record)
    if (record.get("scope")!=asdict(scope) or record.get("payload")!=payload or record.get("campaign")!=campaign
            or record.get("operation")!=operation or (record.get("creation_policy") is not None and record["creation_policy"]!=creation_policy)
            or record.get("roi_paused_ads")!=(sorted(roi_paused_ads) if roi_paused_ads is not None else None)):
        _fail("Это подтверждение связано с другим действием, кабинетом или владельцем.")
    if record["phase"]=="applied":return record["result"]
    if record["phase"] in {"rejected","reconciled_no_effect"}:_fail("Предыдущее решение закрыто по результату сверки. Команда не повторена.")
    await gateway.require_write_capability(scope)
    if record["phase"]=="new":
        review=await gateway.request(scope,"POST","v2/review",body={"request_id":rid,"operation":operation,"payload":payload},guard=authorize)
        _review_matches(review,record,scope)
        if (review.get('status')=='reviewed' and isinstance(review.get('expires_at'),(int,float))
                and review['expires_at']<=time.time()):
            return await _settle(scope,record,review)
        if review.get("status")!="reviewed" or review.get("execution_state")!="reviewed" or review.get("unknown_outcome") is not False:
            _fail("Результат предыдущей попытки требует сверки.")
        # Re-read the entire child set at the last possible point before a campaign deletion.
        if empty_campaign or (require_paused_parent and operation != "status"):
            _input_proof(await gateway.live(scope),scope,campaign,operation,targets,params,require_paused_parent=require_paused_parent)
        if before_execute is not None:
            await before_execute()
        if operation == "status":
            live = await gateway.live(scope)
            fresh = _input_proof(live, scope, campaign, operation, targets, params,
                                 require_paused_parent=require_paused_parent)
            if fresh["currency"] != _receipt_currency(record) or fresh["states"] != record["states"]:
                _fail("Валюта кабинета или переключатель изменились после предпросмотра.")
            if validate_status_snapshot is not None:
                await validate_status_snapshot(live)
        if roi_paused_ads is not None:
            final=_input_proof(await gateway.live(scope),scope,campaign,operation,targets,params,roi_paused_ads=roi_paused_ads)
            if final['states']!=record['states']:_fail("Переключатель адсета изменился с момента проверки удаления по ROI.")
        with db.transaction():
            record=_record(rid)
            dispatch=record["phase"]=="new"
            if dispatch:
                authorize()
                if (pending_conflict(scope,[{"id":i} for i in record["protected"]],exclude=rid)
                        or _status_pending(scope,campaign)):
                    _fail("Другая запись этой кампании ожидает сверки.")
                record.update(phase="sent",plan_id=review["plan_id"]);_save(record)
        if dispatch:
            body={"request_id":rid,"plan_id":record["plan_id"],"confirm":True}
            if operation=="delete":body["destructive_ack"]="DELETE_EXACT_REVIEWED_OBJECTS"
            receipt=await gateway.request(scope,"POST","v2/execute",body=body,guard=authorize)
        else:
            receipt=await gateway.request(scope,"GET","v2/requests/"+rid)
    else:
        receipt=await gateway.request(scope,"GET","v2/requests/"+rid)
    return await _settle(scope,record,receipt,sequence=sequence)


async def budget(scope,key,campaign,ids,amount,guard,*,level="adsets"):
    try:
        value=Decimal(str(amount))
        if not value.is_finite() or not 0<value<=10_000_000_000 or value!=value.quantize(Decimal("0.01")):
            raise InvalidOperation()
    except (ValueError,InvalidOperation):
        _fail("Укажите подтверждённый положительный дневной бюджет в USD.")
    if level not in {"campaigns","adsets"}:_fail("Бюджет принадлежит кампании или адсету.")
    return await perform(scope,key,campaign,"console.budget",level,ids,{"mode":"absolute","value":format(value,".2f"),"currency":"USD"},guard)


async def member_budget(scope,key,ids,action,amount,guard):
    if not ids or not all(gateway.identifier(i) for i in ids) or len(set(ids))!=len(ids) or len(ids)>50:
        _fail("Укажите 1–50 уникальных адсетов в выбранном кабинете.")
    if action not in {"set","up","down"}:_fail("Действие бюджета должно быть set, up или down.")
    guard()
    existing=_record(_id(key))
    if existing:
        parents=existing['campaign']
    else:
        tree=await gateway.live(scope)
        parents={i:_target(tree,scope,"adsets",i).get("campaign_id") for i in ids}
    if action=="set":return await budget(scope,key,parents,ids,amount,guard)
    try:
        pct=Decimal(str(amount))
        if not pct.is_finite() or pct<=0 or pct>(Decimal('99.99') if action=='down' else Decimal('1000')):
            raise InvalidOperation()
    except (ValueError,InvalidOperation):
        _fail("Укажите допустимое положительное изменение дневного бюджета в процентах.")
    if action=="down":pct=-pct
    return await perform(scope,key,parents,"console.budget","adsets",ids,{"mode":"percent","value":format(pct.normalize(),"f")},guard)


async def status(scope,key,campaign,level,ids,desired,guard,*,require_paused_parent=False):
    if desired not in {"ACTIVE","PAUSED"}:_fail("Неизвестный переключатель.")
    return await perform(scope,key,campaign,"status",level,ids,{"status":desired},guard,require_paused_parent=require_paused_parent)


async def member_status(scope,key,level,ids,desired,guard):
    if level not in _LEVELS or not isinstance(ids,list) or not 1<=len(ids)<=50 or not all(gateway.identifier(v) for v in ids) or len(set(ids))!=len(ids):
        _fail("Укажите уровень и уникальные ID целей кабинета.")
    guard()
    existing=_record(_id(key))
    if existing:
        parents=existing['campaign']
    else:
        tree=await gateway.live(scope)
        parents={i:i if level=='campaigns' else _target(tree,scope,level,i,currency=None).get('campaign_id') for i in ids}
    return await status(scope,key,parents,level,ids,desired,guard)


async def duplicate(scope,key,campaign,level,source,count,name,guard,*,creation_policy=None):
    if type(count) is not int or not 1<=count<=20 or level not in {"campaigns","adsets"} or not name.strip():
        _fail("Нужно от 1 до 20 именованных копий кампании или адсета.")
    return await perform(scope,key,campaign,"console.duplicate",level,[source],
                         {"copies":count,"name":name,"creative_mode":"copy"},guard,creation_policy=creation_policy)


async def delete(scope,key,campaign,level,target,guard,*,before_execute=None,roi_paused_ads=None):
    if level not in {"campaigns","adsets"}:_fail("Неизвестный уровень удаления.")
    if roi_paused_ads is not None and (level!="adsets" or not key.startswith("profitdelete:proposal:")
            or before_execute is None or not isinstance(roi_paused_ads,(tuple,list)) or not roi_paused_ads
            or not all(gateway.identifier(i) for i in roi_paused_ads) or len(set(roi_paused_ads))!=len(roi_paused_ads)):
        _fail("Для удаления по ROI нужен точный перечень объявлений и подтверждённое решение 72 часов.")
    return await perform(scope,key,campaign,"delete",level,[target],{},guard,
                         empty_campaign=level=="campaigns",before_execute=before_execute,roi_paused_ads=roi_paused_ads)


async def reconcile_delete(scope,key,campaign,level,target):
    scope.check()
    rid=_id(key);record=_record(rid)
    if not record:return None
    expected={"account":scope.alias,"targets":[{"level":level,"id":target}],"params":{}}
    if (record.get("scope")!=asdict(scope) or record.get("operation")!="delete"
            or record.get("payload")!=expected or record.get("campaign")!=campaign):
        _fail("Квитанция удаления относится к другой цели.")
    if record["phase"] not in {"sent","partial","applied"}:return None
    receipt=await gateway.request(scope,"GET","v2/requests/"+rid)
    return await _settle(scope,record,receipt,sequence=sequence)


def unrecorded_empty_deletions():
    pending=[]
    for row in db.q("SELECT value FROM settings WHERE substr(key,1,?)=?",(len(_PREFIX),_PREFIX)):
        record=db.jload(row['value'],{}) or {}
        identity=record.get('campaign')
        if (record.get('operation')=='delete' and isinstance(identity,str)
                and record.get('logical_key')=='delete:empty:'+identity
                and record.get('phase') in {'sent','applied'}):
            current=db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND managed=1 AND deleted_at IS NULL",(identity,))
            if current and current['account']==record['scope']['alias'] and current['ad_account']==record['scope']['cabinet']:
                pending.append(current)
    return pending


async def copy_adset_flow(view, count, launch_at, caller, only_tests, expected, *, confirmed, operation_id, existing_ids):
    """Prepare only the children proved by the reviewed copy, leaving their parent PAUSED until the saved start."""
    from . import autopilot as ap, policy, profit_hold, rules
    scope=gateway.Scope.resolve(view.account,view.ad_account)
    if getattr(view,"bulka_scope",None) is not None and view.bulka_scope!=scope:
        _fail("Привязка Булки изменилась после выбора источника копии.")
    if existing_ids:
        matches=[]
        for row in db.q("SELECT value FROM settings WHERE substr(key,1,?)=?",(len(_PREFIX),_PREFIX)):
            rec=db.jload(row['value'],{}) or {}
            if (rec.get("scope")==asdict(scope) and rec.get("operation")=="console.duplicate"
                    and rec.get("payload",{}).get("targets")==[{"level":"adsets","id":view.adset_id}]
                    and set((rec.get("result") or {}).get("ids",[]))==set(existing_ids)):
                matches.append(rec["logical_key"])
        if len(matches)!=1:_fail("Для восстановления нужны точные ID и собственная квитанция ранее созданных копий.")
        key=matches[0]
    else:
        key="copy:"+scope.alias+":"+view.adset_id+":"+str(operation_id or (caller+":"+str(launch_at)))
    def guard():
        reason=policy.direct_error(view.campaign_id,"copy",expected,confirmed=confirmed)
        if reason:_fail(reason)
        row=db.one("SELECT account,ad_account,managed,deleted_at FROM fb_campaigns WHERE campaign_id=?",(view.campaign_id,))
        if (not row or not row["managed"] or row["deleted_at"] or row["account"]!=scope.alias or row["ad_account"]!=scope.cabinet):
            _fail("Кампания копии больше не назначена этому кабинету.")
    guard()
    before=await gateway.live(scope)
    if reason:=await ap._parent_block_reason(view,before):_fail(reason)
    if reason:=profit_hold.copy_block_reason(view):_fail(reason)
    policy_keys=("version_id","assignment_revision","mode","legacy")
    signature={k:expected[k] for k in policy_keys} if isinstance(expected,dict) and all(k in expected for k in policy_keys) else None
    result=await duplicate(scope,key,view.campaign_id,"adsets",view.adset_id,count,(view.name or view.adset_id)[:190]+" copy",guard,creation_policy=signature)
    record=_record(result["request_id"])
    if record.get("setup_finished"):return result["ids"],""
    ids, child_rows=result["ids"],result["ads"]
    bundle=view.bundle or view.adset_id
    with db.transaction():
        guard()
        sequence=int((db.one("SELECT max(copy_number) n FROM fb_adsets WHERE bundle=?",(bundle,)) or {}).get("n") or 0)
        made=0
        for identity in ids:
            row=db.one("SELECT account,ad_account,campaign_id,copy_source_id FROM fb_adsets WHERE adset_id=?",(identity,))
            if row:
                if (row["account"],row["ad_account"],row["campaign_id"],row["copy_source_id"])!=(scope.alias,scope.cabinet,view.campaign_id,view.adset_id):
                    _fail("Локальная копия принадлежит другому источнику. Автоматический запуск закрыт.")
                continue
            made+=1
            db.exe("""INSERT INTO fb_adsets(adset_id,campaign_id,account,ad_account,name,bundle,is_copy,
                      copy_number,copy_source_id,stage,launch_at,first_seen_at,updated_at)
                      VALUES(?,?,?,?,?,?,1,?,?,?,NULL,?,?)""",
                   (identity,view.campaign_id,scope.alias,scope.cabinet,(view.name or view.adset_id)+" copy",
                    bundle,sequence+made,view.adset_id,rules.COPY_SETUP_FAILED,db.now(),db.now()))
        if only_tests and made:
            db.exe("UPDATE fb_adsets SET test_copies=COALESCE(test_copies,0)+? WHERE adset_id=?",(made,bundle))
    tree=await gateway.live(scope)
    if any(_target(tree,scope,"adsets",i).get("status")!="PAUSED" for i in ids):
        _fail("Копия изменилась после создания. Подготовка остановлена.")
    binding=policy.binding(view.campaign_id)
    if binding and not binding["legacy"]:
        amount=binding["config"]["scaling"]["copy_budget"]
        await budget(scope,key+":budget",view.campaign_id,ids,amount,guard)
        for identity in ids:db.exe("UPDATE fb_adsets SET policy_daily_budget=? WHERE adset_id=?",(amount,identity))
    if reason:=await ap._parent_block_reason(view,await gateway.live(scope)):_fail(reason)
    for desired in ("PAUSED","ACTIVE"):
        tree=await gateway.live(scope)
        to_change=[r["id"] for r in child_rows if r["_source_status"]==desired and
                   _target(tree,scope,"ads",r["id"]).get("status")!=desired]
        if to_change:await status(scope,key+":children:"+desired,view.campaign_id,"ads",to_change,desired,guard,
                                  require_paused_parent=desired=="ACTIVE")
    tree=await gateway.live(scope)
    if (any(_target(tree,scope,"adsets",i).get("status")!="PAUSED" for i in ids) or
            any(_target(tree,scope,"ads",r["id"]).get("status")!=r["_source_status"] for r in child_rows)):
        _fail("Итоговые переключатели копии не подтверждены.")
    with db.transaction():
        guard()
        for i in ids:
            db.exe("UPDATE fb_adsets SET stage=?,launch_at=?,updated_at=? WHERE adset_id=? AND copy_source_id=?",
                   (rules.NEW,launch_at,db.now(),i,view.adset_id))
        record=_record(result["request_id"]);record["setup_finished"]=True;record["setup_finished_at"]=db.now()
        record["ready_policy"]=signature if record.get("creation_policy")==signature else None
        record["ready_budgets"]={i:_target(tree,scope,"adsets",i).get("daily_budget") for i in ids}
        for i,observed_budget in record["ready_budgets"].items():
            db.exe("UPDATE fb_adsets SET policy_daily_budget=? WHERE adset_id=? AND account=? AND ad_account=? AND campaign_id=? AND copy_source_id=?",
                   (observed_budget,i,scope.alias,scope.cabinet,view.campaign_id,view.adset_id))
        _save(record)
    ap.journal("copies",view,executed=f"Булка создала и проверила {len(ids)} копий: {', '.join(ids)}",reason="п. 15")
    return ids,""


def copy_child_proof(scope,campaign,adset_id):
    scope.check()
    for row in db.q("SELECT value FROM settings WHERE substr(key,1,?)=?",(len(_PREFIX),_PREFIX)):
        record=db.jload(row['value'],{}) or {}
        if (record.get('operation')!='console.duplicate' or record.get('phase')!='applied' or not record.get('setup_finished')
                or record.get('scope')!=asdict(scope) or record.get('campaign')!=campaign):continue
        targets=(record.get('payload') or {}).get('targets',[])
        result=record.get('result') or {}
        if len(targets)!=1 or targets[0].get('level')!='adsets' or adset_id not in result.get('ids',[]):continue
        children={r['id']:r['_source_status'] for r in result.get('ads',[]) if r.get('adset_id')==adset_id and r.get('campaign_id')==campaign}
        if children:
            return {'source_adset_id':targets[0]['id'],'campaign_id':campaign,'adset_id':adset_id,'ads':children,
                    'budget':record.get('ready_budgets',{}).get(adset_id),'request_id':record['request_id'],
                    'created_at':record.get('created_at'),'setup_finished_at':record.get('setup_finished_at'),
                    'policy':record.get('ready_policy') if record.get('ready_policy')==record.get('creation_policy') else None}
    return None

"""Automated machine channel for exact cabinet reads and reviewed rule 8/9 pauses."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from . import bridge, config, db, providers, writes


transport: httpx.AsyncBaseTransport | None = None
PREFIX = "/api/pilot-bridge"
UNSUPPORTED = "Это действие автопилота ещё не подключено к подтверждённому маршруту Булки."
STATUS_ACTIONS = {"stop_adset":("adsets","PAUSED"),"start_adset":("adsets","ACTIVE"),"stop_ad":("ads","PAUSED"),
                  "start_ad":("ads","ACTIVE"),"stop_campaign":("campaigns","PAUSED")}
PENDING = "Команда Булки требует сверки квитанции и фактического статуса Meta. Повтор не отправлен."


class Unavailable(bridge.BridgeError):
    pass


class TemporaryUnavailable(Unavailable):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after=retry_after


class Rejected(Unavailable):
    """A matching durable receipt reports a definitive rejection before any acknowledged step."""


def configured() -> bool:
    return bool(getattr(config.settings, "bulka_bridge_url", "") and getattr(config.settings, "bulka_bridge_secret", ""))


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9]{1,30}", value) is not None


@dataclass(frozen=True)
class Scope:
    alias: str
    cabinet: str
    connection: str
    profile_id: str
    bound_at: str
    claim_owner: int

    @classmethod
    def resolve(cls, alias, cabinet):
        if not identifier(alias) or not identifier(cabinet):
            raise Unavailable("Булка: автопилоту нужна полная привязка исходного профиля и одного кабинета.")
        row = db.one("""SELECT b.external_id,b.meta_profile_id,b.bound_at,c.user_id FROM fb_bulka_bindings b
            JOIN fb_cabinets c ON c.account=b.account WHERE b.account=? AND c.ad_account=?""", (alias,cabinet))
        if (not row or not row["external_id"] or not identifier(row["meta_profile_id"]) or not row["bound_at"]
                or not row["user_id"] or providers.bulka_external_id(alias) != row["external_id"]):
            raise Unavailable("Булка: полная привязка профиля или закрепление кабинета не подтверждены.")
        return cls(alias,cabinet,row["external_id"],row["meta_profile_id"],row["bound_at"],row["user_id"])

    def check(self):
        if Scope.resolve(self.alias,self.cabinet) != self:
            raise Unavailable("Привязка Булки или владелец кабинета изменились.")


def _endpoint():
    try:
        base = str(getattr(config.settings,"bulka_bridge_url","") or "").rstrip("/")
        url=urlsplit(base)
        allowed_origin = (urlsplit(config.settings.bulka_base_url or "").hostname or "").lower()
        origin = (url.hostname or "").lower()
        if (url.scheme!="https" or not allowed_origin or origin!=allowed_origin or url.port not in (443,None)
                or url.netloc.lower() not in (allowed_origin,allowed_origin+":443")
                or url.path!=PREFIX or url.query or url.fragment):
            raise ValueError
        secret=getattr(config.settings,"bulka_bridge_secret","")
        if not secret:raise ValueError
        return base,secret
    except (ValueError,TypeError):
        raise Unavailable("Машинный мост Булки не настроен для разрешённого адреса.") from None


async def request(scope, method, path, *, params=None, body=None, guard=None):
    base,secret=_endpoint()
    scope.check()
    try:
        async with httpx.AsyncClient(base_url=base+"/",headers={"X-Internal-Secret":secret},
                                     timeout=httpx.Timeout(50,connect=10), transport=transport,
                                     follow_redirects=False,trust_env=False) as client:
            if guard:guard()
            response=await client.request(method,path,params=params,json=body)
    except httpx.HTTPError:
        raise TemporaryUnavailable("Ответ машинного моста Булки не получен.") from None
    if response.status_code!=200:
        code=""
        try:
            detail=response.json().get("detail")
            candidate=detail.get("code") if isinstance(detail,dict) else None
            if isinstance(candidate,str) and re.fullmatch(r"[a-z0-9_]{1,45}",candidate):code=" ("+candidate+")"
        except (ValueError,AttributeError):pass
        message=f"Машинный мост Булки: HTTP {response.status_code}{code}."
        if response.status_code in {429,500,502,503,504}:
            from .bulka import _retry_after
            raise TemporaryUnavailable(message,_retry_after(response.headers.get("Retry-After")))
        raise Unavailable(message)
    try:
        data=response.json()
    except ValueError:
        raise Unavailable("Машинный мост Булки вернул нечитаемый ответ.") from None
    if not isinstance(data,dict):
        raise Unavailable("Машинный мост Булки вернул неверную форму ответа.")
    scope.check()
    return data


async def require_write_capability(scope):
    state=await request(scope,"GET","state")
    if (state.get("ok") is not True or state.get("native_origin") is not True or
        state.get("legacy_writes_require_review") is not True or state.get("machine_write_capability") is not True
        or state.get("advertising_writes_enabled") is not True or state.get("dry_run") is not False):
        raise Unavailable("Булка: у машинной привязки нет действующего права изменения рекламы.")
    grants=await request(scope,"GET","granted")
    if not all(isinstance(grants.get(k),list) and scope.alias in grants[k] for k in ("base","granted","fence")):
        raise Unavailable("Булка: профиль больше не входит в подтверждённую область записи.")


def _fresh_stamp(value):
    try:
        stamp=datetime.fromisoformat(value.replace("Z","+00:00"))
        age=(datetime.now(timezone.utc)-stamp).total_seconds()
        return -60<=age<=900
    except (AttributeError,TypeError,ValueError):
        return False


def _number(value, *, whole=False):
    if isinstance(value,bool) or not isinstance(value,(int,float,str)):return False
    try:
        num=Decimal(str(value))
        return num.is_finite() and 0<=num<2**53 and (not whole or num==num.to_integral_value())
    except (InvalidOperation,ValueError):
        return False


async def stats(scope, dates, *, first_start=False):
    data=await request(scope,"GET","stats",params={"account":scope.alias,"ad_account":scope.cabinet,"dates":dates,
                      "level":"ad","status":"all","projection":"autopilot"})
    rows,missing=data.get("rows"),data.get("unobserved_adsets")
    if (data.get("source")!="native_exact" or data.get("projection")!="autopilot" or data.get("account")!=scope.alias or data.get("dates")!=dates
            or str(data.get("ad_account") or "").removeprefix("act_")!=scope.cabinet or not _fresh_stamp(data.get("observed_at"))
            or not isinstance(missing,list) or not all(identifier(i) for i in missing) or len(set(missing))!=len(missing)
            or not isinstance(rows,list) or type(data.get("count")) is not int or data["count"]!=len(rows)
            or not isinstance(data.get("currency"),str) or not re.fullmatch("[A-Z]{3}",data["currency"])):
        raise Unavailable("Булка не подтвердила полные расходы выбранного профиля, кабинета и периода.")
    try:ZoneInfo(data.get("timezone"))
    except (TypeError,ValueError,ZoneInfoNotFoundError):raise Unavailable("Часовой пояс статистики Булки не подтверждён.") from None
    seen=set()
    for row in rows:
        if (not isinstance(row,dict) or row.get("account")!=scope.alias or row.get("ad_account_id")!=scope.cabinet
                or row.get("currency")!=data["currency"] or not all(identifier(row.get(k)) for k in ("id","campaign_id","adset_id"))
                or row["id"] in seen or not _number(row.get("spend"))
                or any(not _number(row.get(k),whole=True) for k in ("leads","clicks","impressions"))):
            raise Unavailable("В статистике Булки нет точной строки объявления с расходом и валютой.")
        seen.add(row["id"])
    if first_start:
        absent=data.get("no_observation_adsets",[])
        if (not isinstance(absent,list) or not all(identifier(i) for i in absent) or len(set(absent))!=len(absent)
                or not set(absent)<=set(missing) or any(row["adset_id"] in set(absent) for row in rows)):
            raise Unavailable("Булка не различила пустые наблюдения и неполные показатели адсета.")
        return rows,set(missing),set(absent)
    return rows,set(missing)


async def live(scope):
    data=await request(scope,"GET","live",params={"account":scope.alias,"ad_account":scope.cabinet})
    if (data.get("account")!=scope.alias or data.get("ad_account")!=scope.cabinet
            or not all(isinstance(data.get(k),dict) for k in ("campaigns","adsets","ads"))):
        raise Unavailable("Булка вернула неполную или чужую иерархию кабинета.")
    if not _fresh_stamp(data.get("at")):
        raise Unavailable("Булка не подтвердила время текущих статусов Meta.")
    for level in ("campaigns","adsets","ads"):
        if any(not identifier(identity) or not isinstance(row,dict) or row.get("id")!=identity
               or str(row.get("account_id") or "").removeprefix("act_")!=scope.cabinet
               or not isinstance(row.get("currency"),str) or not re.fullmatch("[A-Z]{3}",row["currency"])
               for identity,row in data[level].items()):
            raise Unavailable("Булка вернула несовпадающий ID в иерархии кабинета.")
    return data


def selection(p,view):
    level,desired=STATUS_ACTIONS[p["action"]]
    if level=="ads":
        ids=str(p.get("ad_id") or "").split(",")
        observed=getattr(view,"ad_ids",[])
        if not ids or len(set(ids))!=len(ids) or set(observed)!=set(ids):
            raise Unavailable("Состав объявлений в управляемом адсете изменился.")
    else:
        ids=[p["adset_id"] if level=="adsets" else p["campaign_id"]]
    current=getattr(view,"bulka_live",{}).get(level,{})
    if any((current.get(identity) or {}).get("status") not in {"PAUSED","ACTIVE"} for identity in ids):
        raise Unavailable("Нет проверенного переключателя для каждой выбранной цели.")
    targets=sorted(identity for identity in ids if current[identity]["status"]!=desired)
    if not targets:
        raise Unavailable("Выбранные объекты уже находятся в запрошенном состоянии.")
    return {"level":level,"desired":desired,"ids":targets}


def matches(receipt,scope,pid,intent,*,plan_id=None):
    level,desired,ids=intent["level"],intent["desired"],intent["ids"]
    target={"account":scope.alias,"targets":[{"id":i,"level":level} for i in ids],"params":{"status":desired}}
    review_id=receipt.get("plan_id")
    summary=receipt.get("summary")
    if not isinstance(summary,dict):return False
    changes=summary.get("changes")
    before="ACTIVE" if desired=="PAUSED" else "PAUSED"
    return (receipt.get("request_id")==request_id(pid) and receipt.get("operation")=="status"
            and receipt.get("connection_id")==scope.connection and receipt.get("review")==target
            and isinstance(review_id,str) and re.fullmatch(r"pbr_[a-f0-9]{64}",review_id) is not None
            and (plan_id is None or review_id==plan_id) and isinstance(changes,list) and len(changes)==len(ids)
            and summary.get("status")==desired and summary.get("destructive") is False and type(summary.get("step_count")) is int and summary["step_count"]==len(ids)
            and all(isinstance(row,dict) and identifier(row.get("id")) and row.get("level")==level and str(row.get("account_id") or "").removeprefix("act_")==scope.cabinet
                    and row.get("currency")=="USD" and row.get("before_status")==before and row.get("after_status")==desired
                    and row.get("delete") is False for row in changes)
            and {row.get("id") for row in changes}==set(ids))


def request_id(pid):
    if not isinstance(pid,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,70}",pid):
        raise Unavailable("Не подтверждён идентификатор решения KT Pilot.")
    return "ktp-and-status-"+pid


async def review(scope,p,intent,guard):
    target={"account":scope.alias,"targets":[{"id":i,"level":intent["level"]} for i in intent["ids"]],"params":{"status":intent["desired"]}}
    result=await request(scope,"POST","v2/review",body={"operation":"status","request_id":request_id(p["id"]),"payload":target},guard=guard)
    if (not matches(result,scope,p["id"],intent) or result.get("status")!="reviewed"
            or result.get("execution_state")!="reviewed" or result.get("unknown_outcome") is not False):
        raise Unavailable("План Булки не соответствует профилю, кабинету и целям решения.")
    return result["plan_id"]


def pending(p):
    data=db.jload(p.get("stats"),{}) or {}
    return data.get("bulka_status") if isinstance(data,dict) else None


def waiting(account,adset,campaign,action):
    return db.one("""SELECT 1 FROM fb_proposals WHERE status='bulka_pending' AND account=? AND
                  (adset_id=? OR (campaign_id=? AND (action='stop_campaign' OR ?='stop_campaign')))""",
                  (account,adset,campaign,action)) is not None


def reserve(scope,p,intent,plan_id):
    from . import bulka_pilot_operations as operations
    guard_fields={"alias":scope.alias,"cabinet":scope.cabinet,"connection":scope.connection,"profile_id":scope.profile_id,
                  "bound_at":scope.bound_at,"owner":scope.claim_owner,"adset":p["adset_id"],"campaign":p["campaign_id"],"plan_id":plan_id,"intent":intent}
    with db.transaction() as con:
        scope.check()
        current=db.one("SELECT * FROM fb_proposals WHERE id=?",(p["id"],))
        protected=[{"id":i} for i in {p["campaign_id"],p["adset_id"],*intent["ids"]}]
        if (not current or current.get("status") not in ("executing","answering") or waiting(scope.alias,p["adset_id"],p["campaign_id"],p["action"])
                or operations.pending_conflict(scope,protected) or pending(current)
                or any(current.get(k)!=p.get(k) for k in ("account","campaign_id","adset_id","action","rule","policy_version_id","policy_revision"))):
            raise Unavailable("Команда уже отправлена или её привязка изменилась.")
        facts=db.jload(current["stats"],{}) or {}
        con.execute("UPDATE fb_proposals SET stats=?,status='bulka_pending' WHERE id=?",
                    (db.jdump({**facts,"bulka_status":guard_fields}),p["id"]))
    return guard_fields


async def reconcile(scope,p,marker):
    if not isinstance(marker,dict) or any(marker.get(k)!=value for k,value in {
        "alias":scope.alias,"cabinet":scope.cabinet,"connection":scope.connection,"bound_at":scope.bound_at,
        "profile_id":scope.profile_id,"owner":scope.claim_owner,"campaign":p["campaign_id"],"adset":p["adset_id"]}.items()):
        return False
    receipt=await request(scope,"GET","v2/requests/"+request_id(p["id"]))
    result=receipt.get("result")
    intent=marker.get("intent") or {}
    if (p.get("action") not in STATUS_ACTIONS or (intent.get("level"),intent.get("desired"))!=STATUS_ACTIONS[p["action"]]
            or not isinstance(intent.get("ids"),list) or not intent["ids"] or not all(identifier(i) for i in intent["ids"])):return False
    permitted={"adsets":{p["adset_id"]},"campaigns":{p["campaign_id"]},"ads":set(str(p.get("ad_id") or "").split(","))}
    if not set(intent["ids"])<=permitted[intent["level"]]:return False
    plan_id=marker.get("plan_id")
    if not plan_id or not matches(receipt,scope,p["id"],intent,plan_id=plan_id):
        return False
    if (receipt.get("status")=="failed" and receipt.get("execution_state")=="failed" and receipt.get("unknown_outcome") is False
            and type(receipt.get("completed_steps")) is int and receipt["completed_steps"]==0
            and receipt.get("error_code") in {"native_rejected","guard_or_context_changed"}):
        raise Rejected("Булка подтвердила отказ: ни один шаг изменения статуса не подтверждён.")
    if (receipt.get("status")=="reviewed" and receipt.get("execution_state")=="reviewed" and receipt.get("unknown_outcome") is False
            and receipt.get("events")==[] and type(receipt.get("expires_at")) in (float,int)
            and receipt["expires_at"]<datetime.now(timezone.utc).timestamp()-60):
        raise Rejected("Срок плана истёк; квитанция Булки не содержит попытки отправки в Meta.")
    if (receipt.get("status")=="reconciled" and receipt.get("execution_state")=="reconciled" and receipt.get("unknown_outcome") is False
            and isinstance(receipt.get("reconciliation"),dict) and receipt["reconciliation"].get("accepted") is False):
        raise Rejected("Владелец Булки сверил историю и подтвердил, что провайдер не принял изменение.")
    owner_confirmed=(receipt.get("status")=="reconciled" and receipt.get("execution_state")=="reconciled" and receipt.get("unknown_outcome") is False
                     and isinstance(receipt.get("reconciliation"),dict) and receipt["reconciliation"].get("accepted") is True)
    if not owner_confirmed and (
            receipt.get("status")!="completed" or receipt.get("execution_state")!="completed" or receipt.get("unknown_outcome") is not False
            or type(receipt.get("completed_steps")) is not int or receipt["completed_steps"]!=len(intent["ids"]) or not isinstance(result,dict) or result.get("status")!="completed"
            or result.get("unknown_outcome") is not False):
        return False
    current=await live(scope)
    for identity in intent["ids"]:
        actual=current[intent["level"]].get(identity) or {}
        if (actual.get("status")!=intent["desired"] or actual.get("currency")!="USD"
                or (intent["level"] in {"ads","adsets"} and actual.get("campaign_id")!=p["campaign_id"])
                or (intent["level"]=="ads" and actual.get("adset_id")!=p["adset_id"])):
            return False
    return True


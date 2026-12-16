"""Telegram Mini App access to Bulka profiles, reports and paused preset launches."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from . import access, bulka, cabinets, db, fbtool, providers, writes
from . import bulka_manual_access as manual
from . import semantics as sem
from .api import Who, who


router = APIRouter(prefix="/api/fb/bulka")
ExternalId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,128}$", strict=True)]
CabinetId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,30}$", strict=True)]
LaunchCabinetId = Annotated[str, StringConstraints(pattern=r"^[0-9]{5,30}$", strict=True)]
RequestId = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{8,100}$", strict=True)]
SetupId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,59}$", strict=True)]
PLAN_TTL = 20 * 60
# A worker may have stopped between the durable send intent and receiving the provider's reply.
REPLY_TIMEOUT = 180
TERMINAL_JOBS = {"completed", "failed", "cancelled", "canceled", "rejected"}


class AccountInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: ExternalId


class CabinetInput(AccountInput):
    ad_account: CabinetId


class LaunchInput(AccountInput):
    setup_id: SetupId | None = None
    request_id: RequestId
    preset_id: ExternalId
    ad_accounts: list[LaunchCabinetId] = Field(min_length=1, max_length=20)
    expected_template_version: int | None = Field(default=None, ge=1, strict=True)
    runtime_overrides: bulka.LaunchRuntime | None = None

    @field_validator("runtime_overrides", mode="before")
    @classmethod
    def safe_runtime(cls, value):
        try:
            return bulka.checked_runtime(value)
        except bulka.BulkaError as error:
            # FastAPI's default validation response includes the rejected input, which can contain URL credentials.
            raise HTTPException(422, str(error)) from None


class ConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: ExternalId


class LaunchSetup(AccountInput):
    id: SetupId
    label: Annotated[str,StringConstraints(min_length=1,max_length=180,strict=True)]
    ad_accounts: list[LaunchCabinetId] = Field(min_length=1,max_length=20)
    preset_id: ExternalId
    version: int = Field(ge=1,strict=True)
    keitaro_campaign_id: int = Field(ge=1,strict=True)
    runtime_overrides: bulka.LaunchRuntime


def _scope(w: Who, *, write=False) -> access.Scope:
    if not providers.bulka_enabled():
        raise HTTPException(404, "Булка не подключена")
    scope = access.scope_for(w.user["tg_id"])
    if not scope.active or (write and not scope.can_write):
        raise HTTPException(403, "Недостаточно прав в KT Pilot")
    if write and not writes.allowed():
        raise HTTPException(409, writes.MESSAGE)
    return scope


@contextmanager
def _read_provider():
    try:
        yield
    except bulka.BulkaError as error:
        code = error.status_code
        # A provider key problem must not sign the buyer out of Telegram.
        status = code if code in {400, 402, 403, 404, 409, 422, 429, 503} else 502
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
        raise HTTPException(status, str(error), headers=headers) from None


def _fields(row: dict, keys: tuple[str, ...]) -> dict:
    return {k: row[k] for k in keys if k in row}


def _draft_profile(profile):
    return (profile.get("status") == "1"
            or bulka.authorization_health(profile.get("authorization_health"))["state"] == "needs_authorization")


def _cabinet_ids(rows: list[dict]) -> dict[str, dict]:
    result = {}
    for row in rows:
        i = str(row.get("account_id") or row.get("id") or "").removeprefix("act_")
        if i.isascii() and i.isdecimal():
            result[i] = row
    return result


def _claims() -> dict[str, dict[str, int]]:
    # One physical Meta cabinet may be visible through several profiles and both providers.
    by_cabinet: dict[str, dict[str, int]] = {}
    for row in db.q("SELECT account,ad_account,user_id FROM fb_cabinets"):
        by_cabinet.setdefault(row["ad_account"], {})[row["account"]] = row["user_id"]
    return by_cabinet


def _checked_cabinets(scope: access.Scope, external: str, canonical: str, ad_accounts: list[str],
                      expected_manual=None) -> None:
    if providers.bulka_account_id(external) != canonical or providers.bulka_external_id(canonical) != external:
        raise HTTPException(409, "Источник профиля изменился. Откройте список аккаунтов заново.")
    ownership = _claims()
    links = manual.aliases(external)
    if expected_manual is not None and manual.snapshot(links, ad_accounts) != expected_manual:
        raise HTTPException(409, "Ручная связь кабинета изменилась. Подготовьте новый план.")
    for i in ad_accounts:
        claimed = ownership.get(i, {})
        if i in links:
            owner = manual.authority(links[i], claimed)
            allowed = owner is not None and (scope.all or owner == scope.user_id)
        else:
            allowed = canonical in claimed and (scope.all or set(claimed.values()) == {scope.user_id})
        if not allowed:
            raise HTTPException(403, "Нет доступа к выбранному рекламному кабинету")


async def _verified_cabinets(external, targets=None, *, profiles=None):
    before = manual.aliases(external)
    selected = set(targets) if targets is not None else set(before)
    relevant = {i: before[i] for i in selected if i in before}
    rows = await bulka.ad_accounts(external)
    if relevant:
        try:
            await manual.verify_live(external, relevant, rows, profiles=profiles)
        except manual.Blocked as error:
            raise HTTPException(409, str(error)) from None
    after = manual.aliases(external)
    compare = selected if targets is not None else set(before) | set(after)
    if manual.snapshot(before, compare) != manual.snapshot(after, compare):
        raise HTTPException(409, "Ручная связь кабинета изменилась. Обновите список.")
    return _cabinet_ids(rows), after


def _manual_send_guard(w, spec):
    if not spec.get("manual_authority") and not spec.get("wizard_authority"):
        return {}
    def check():
        try:
            _checked_cabinets(_scope(w, write=True), spec["account"], spec["local_account"], spec["ad_accounts"],
                              expected_manual=spec.get("manual_authority", {}))
        except HTTPException as error:
            raise bulka.BulkaError("Доступ к ручному запуску в этом кабинете изменился.", status_code=error.status_code) from None
    return {"before_send": check}


@router.get("/accounts")
async def accounts(w: Who = Depends(who)):
    _scope(w)
    with _read_provider():
        rows = await bulka.accounts()
    scope = _scope(w)
    if not scope.can_write and rows:
        groups = await fbtool.ad_group_map() if scope.groups else {}
        if _scope(w) != scope:
            raise HTTPException(403, "Доступ к профилям изменился. Откройте список заново.")
        permitted = []
        for r in rows:
            canonical = providers.bulka_account_id(r["id"])
            if _mine(scope, canonical) or _group_cabinets(scope, canonical, r["id"], groups):
                permitted.append(r)
        rows = permitted
    return {"accounts": [{**_fields(r, ("id", "name", "status")),
                          "authorization_health":bulka.authorization_health(r.get("authorization_health"))} for r in rows]}


@router.get("/ad-accounts")
async def ad_accounts(account: ExternalId, w: Who = Depends(who)):
    scope = _scope(w)
    if not scope.can_write and not _mine(scope, providers.bulka_account_id(account)):
        return {"ad_accounts": [], "can_claim": False}
    with _read_provider():
        remote, links = await _verified_cabinets(account)
    scope = _scope(w)
    canonical = providers.bulka_account_id(account)
    ownership = _claims()
    can_write = scope.can_write and writes.allowed()
    result = []
    for i, data in remote.items():
        claimed = ownership.get(i, {})
        if i in links:
            owner = manual.authority(links[i], claimed)
            if owner is None or not (scope.all or owner == scope.user_id):
                continue
            result.append({"id": i, "name": data.get("name") or i, "currency": data.get("currency"),
                           "mine": owner == scope.user_id, "available": False, "owned": True,
                           "can_launch": can_write, "can_release": False})
            continue
        mine = claimed.get(canonical) == scope.user_id
        foreign = claimed and (not mine or set(claimed.values()) != {scope.user_id})
        if not scope.all and (foreign or not claimed and not scope.can_write):
            continue
        result.append({"id": i, "name": data.get("name") or i, "currency": data.get("currency"),
                       "mine": mine, "available": not claimed, "owned": bool(claimed),
                       "can_launch": can_write and canonical in claimed,
                       "can_release": can_write and canonical in claimed})
    return {"ad_accounts": result, "can_claim": can_write}


@router.post("/cabinets/claim")
async def claim(body: CabinetInput, w: Who = Depends(who)):
    _scope(w, write=True)
    with _read_provider():
        remote = _cabinet_ids(await bulka.ad_accounts(body.account))
    if body.ad_account not in remote:
        raise HTTPException(404, "Кабинет отсутствует в этом профиле Булки")
    with db.transaction():
        scope = _scope(w, write=True)
        canonical = providers.bulka_account_id(body.account)
        if manual.source_manages_claim(body.ad_account):
            raise HTTPException(409, "Закрепление этого кабинета управляется через FB Tool.")
        claims = _claims().get(body.ad_account, {})
        if claims and (canonical not in claims or set(claims.values()) != {scope.user_id}):
            raise HTTPException(409, "Кабинет уже закреплён")
        name = remote[body.ad_account].get("name") or body.ad_account
        account_name = (db.one("SELECT name FROM fb_accounts WHERE id=?", (canonical,)) or {}).get("name")
        cabinets.claim(scope.user_id, canonical, body.ad_account, name, account_name or "")
    return {"account": body.account, "ad_account": body.ad_account, "mine": True}


@router.post("/cabinets/release")
async def release(body: CabinetInput, w: Who = Depends(who)):
    with db.transaction():
        scope = _scope(w, write=True)
        canonical = providers.bulka_account_id(body.account)
        if body.ad_account in manual.aliases(body.account):
            raise HTTPException(409, "Закрепление этого кабинета управляется через FB Tool.")
        try:
            cabinets.release(scope, canonical, body.ad_account)
        except cabinets.CabinetError:
            raise HTTPException(403, "Нет доступа к выбранному рекламному кабинету") from None
    return {"account": body.account, "ad_account": body.ad_account, "mine": False}


def _mine(scope: access.Scope, canonical: str) -> set[str]:
    return {r["ad_account"] for r in db.q("SELECT ad_account FROM fb_cabinets WHERE account=? AND user_id=?",
                                         (canonical, scope.user_id))}


def _group_cabinets(scope: access.Scope, canonical: str, external: str, groups: dict) -> set[str]:
    if not groups:
        return set()
    rows = db.q("""SELECT ad_id,ad_account_id FROM fb_ads WHERE account_id=?
                   UNION SELECT ad_id,cabinet FROM fb_bulka_metrics WHERE profile=?""", (canonical, external))
    return {r["ad_account_id"] for r in rows if r["ad_id"] in groups and scope.allows_group(groups[r["ad_id"]])}


@router.get("/report")
async def report(account: ExternalId, period: Annotated[str, Query(max_length=24)] = "7d",
                 level: Literal["ad", "adset", "campaign", "account", "buyer_tag"] = "campaign",
                 search: Annotated[str, Query(max_length=200)] = "", only_active: bool = False,
                 w: Who = Depends(who)):
    scope = _scope(w)
    canonical = providers.bulka_account_id(account)
    allowed = None if scope.all else _mine(scope, canonical)
    # Viewers may have a tracker group without personally owning a cabinet. The report still checks each ad's group.
    group_cabinets = set()
    if not scope.all and scope.groups:
        group_cabinets = _group_cabinets(scope, canonical, account, await fbtool.ad_group_map())
        allowed |= group_cabinets
    data = await fbtool.report(scope, period, level, search, only_active, 200,
                               account=canonical, ad_accounts=allowed, provider="bulka")
    if _scope(w) != scope or providers.bulka_account_id(account) != canonical or (
            allowed is not None and _mine(scope, canonical) | group_cabinets != allowed):
        raise HTTPException(403, "Доступ к отчёту изменился. Откройте его заново.")
    return _fields(data, ("rows", "count", "total_spend", "currencies", "spend_by_currency", "revenue_currency",
                          "currency_note", "period", "level", "synced_at"))


@router.post("/refresh")
async def refresh(body: AccountInput, w: Who = Depends(who)):
    scope = _scope(w)
    if not scope.can_approve:
        raise HTTPException(403, "Обновить статистику может тимлид или овнер")
    canonical = providers.bulka_account_id(body.account)
    allowed = None if scope.all else _mine(scope, canonical)
    if allowed == set():
        raise HTTPException(403, "Нет закреплённых кабинетов этого профиля")
    last = sem.today()
    try:
        with _read_provider():
            await fbtool.sync_bulka_account(body.account, last - timedelta(days=1), last, allowed_cabinets=allowed)
    except fbtool.FBToolError as error:
        raise HTTPException(502, str(error)) from None
    return {"ok": True, "account": body.account}


@router.get("/presets")
async def presets(w: Who = Depends(who)):
    if not _scope(w).can_write:
        raise HTTPException(403, "Каталог пресетов доступен участникам с правом запуска")
    with _read_provider():
        rows = await bulka.presets()
    if not _scope(w).can_write:
        raise HTTPException(403, "Доступ к пресетам изменился")
    return {"presets": [_fields(r, ("id", "name", "version", "objective", "validation_status")) for r in rows]}


def _saved_setups(user_id):
    stored = db.jload(db.get_setting(f"bulka_launch_setups:{user_id}"), [])
    if not isinstance(stored,list) or len(stored)>50:
        raise HTTPException(409,"Неверная конфигурация сохранённых связок.")
    try:
        setups=[LaunchSetup.model_validate(item) for item in stored]
    except ValidationError:
        raise HTTPException(409,"Параметры сохранённой связки требуют сверки.") from None
    if len({s.id for s in setups})!=len(setups) or any(len(set(s.ad_accounts))!=len(s.ad_accounts) for s in setups):
        raise HTTPException(409,"Повторяется связка или рекламный кабинет.")
    return setups


@router.get("/launch/setups")
async def launch_setups(w: Who = Depends(who)):
    scope=_scope(w)
    if not scope.can_write:return {"setups":[]}
    stored=_saved_setups(scope.user_id)
    permitted=[]
    for setup in stored:
        try:
            _checked_cabinets(scope,setup.account,providers.bulka_account_id(setup.account),setup.ad_accounts)
        except HTTPException as error:
            if error.status_code!=403:raise
            continue
        permitted.append(setup)
    if not permitted:return {"setups":[]}
    with _read_provider():
        profiles,raw_presets=await asyncio.gather(bulka.accounts(),bulka.presets())
        visible={row["id"]: row for row in profiles if _draft_profile(row)}
        valid={(row["id"],row.get("version")) for row in raw_presets if row.get("validation_status")=="valid"}
        by_profile={}
        for setup in permitted:
            if setup.account in visible and (setup.preset_id,setup.version) in valid:
                by_profile.setdefault(setup.account,set()).update(setup.ad_accounts)
        catalog={account:await _verified_cabinets(account,targets) for account,targets in by_profile.items()}
    if _scope(w)!=scope or _saved_setups(scope.user_id)!=stored:
        raise HTTPException(409,"Связки или доступ изменились. Обновите список.")
    result=[]
    from . import bulka_autopilot as gateway
    from .bulka_wizard import cabinet_readiness
    granted = {}
    readiness = {}
    for setup in permitted:
        if setup.account not in catalog or (setup.preset_id,setup.version) not in valid:continue
        cabinets_,links=catalog[setup.account]
        if not set(setup.ad_accounts) <= cabinets_.keys():continue
        _checked_cabinets(scope,setup.account,providers.bulka_account_id(setup.account),setup.ad_accounts,
                          expected_manual=manual.snapshot(links,setup.ad_accounts))
        alias = providers.bulka_account_id(setup.account)
        if not alias.startswith(providers.BULKA_PREFIX):
            if not all((_claims().get(cab) or {}).get(alias) == scope.user_id for cab in setup.ad_accounts):
                continue
            if alias not in granted:
                try:
                    authority = gateway.Scope.resolve(alias, setup.ad_accounts[0])
                    areas = await gateway.request(authority, "GET", "granted")
                    granted[alias] = all(isinstance(areas.get(k), list) and alias in areas[k] for k in ("base","granted","fence"))
                except gateway.Unavailable as error:
                    raise HTTPException(409, str(error)) from None
            if not granted[alias]:
                continue
            profile_health = bulka.authorization_health(visible[setup.account].get("authorization_health"))
            if profile_health["state"] != "needs_authorization":
                if alias not in readiness:
                    claims = _claims()
                    requested = sorted(ad for ad in by_profile[setup.account] & cabinets_.keys()
                                       if claims.get(ad, {}).get(alias) == scope.user_id)
                    try:
                        readiness[alias] = await cabinet_readiness(w, setup.account, requested)
                    except gateway.Unavailable:
                        readiness[alias] = {}
                if not all(readiness[alias].get(ad, {}).get("usable") is True for ad in setup.ad_accounts):
                    continue
        elif not all(cabinets_[ad].get("account_status") == 1 for ad in setup.ad_accounts):
            continue
        _checked_cabinets(_scope(w),setup.account,alias,setup.ad_accounts)
        result.append(setup.model_dump(exclude_none=True))
    return {"setups":result}


def _media_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):return "image/png"
    if data.startswith(b"\xff\xd8\xff"):return "image/jpeg"
    if data[:4]==b"RIFF" and data[8:12]==b"WEBP":return "image/webp"
    if data.startswith((b"GIF87a",b"GIF89a")):return "image/gif"
    if data[4:8]==b"ftyp":return "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):return "video/webm"
    raise HTTPException(422,"Выберите файл PNG, JPEG, WebP, GIF, MP4 или WebM.")


@router.post("/media")
async def upload_media(request: Request, w: Who = Depends(who)):
    from . import bulka_autopilot as gateway
    _scope(w,write=True)
    if request.headers.get("content-type","").split(";",1)[0].strip().lower()!="multipart/form-data":
        raise HTTPException(415,"Нужна загрузка файла с устройства.")
    mib=1024*1024
    async def limited_body():
        total=0
        async for part in request.stream():
            total+=len(part)
            if total>50*mib+128*1024:raise MultiPartException("size limit")
            yield part
    try:
        form=await MultiPartParser(request.headers,limited_body(),max_files=20,max_fields=21,max_part_size=4096).parse()
    except MultiPartException as error:
        raise HTTPException(413 if str(error)=="size limit" else 422,"Проверьте размер и состав загружаемых файлов.") from None
    try:
        account=form.get("account");cabs=form.getlist("ad_accounts");files=form.getlist("files")
        if (set(form.keys())!={"account","ad_accounts","files"} or len(form.getlist("account"))!=1
                or not isinstance(account,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}",account)
                or not 1<=len(cabs)<=20 or any(not isinstance(i,str) or not re.fullmatch(r"[0-9]{5,30}",i) for i in cabs)
                or len(set(cabs))!=len(cabs) or not 1<=len(files)<=20 or any(not isinstance(f,UploadFile) for f in files)):
            raise HTTPException(422,"Выберите профиль, закреплённый кабинет и от 1 до 20 файлов.")
        alias=providers.bulka_account_id(account)
        def permits():
            _checked_cabinets(_scope(w,write=True),account,alias,cabs)
        permits()
        with _read_provider():
            known,_=await _verified_cabinets(account,cabs)
        if not set(cabs)<=known.keys():raise HTTPException(409,"Рекламный кабинет больше недоступен.")
        try:
            scopes=[gateway.Scope.resolve(alias,c) for c in cabs]
            grants=await gateway.request(scopes[0],"GET","granted")
            if any(grants.get(k)!=[alias] for k in ("base","granted","fence")):
                raise HTTPException(409,"Для загрузки нужен машинный доступ именно к выбранному профилю.")
            url,secret=gateway._endpoint()
        except gateway.Unavailable as error:
            raise HTTPException(409,str(error)) from None
        payload=[];total=0
        for f in files:
            name=(f.filename or "").replace("\\","/").rsplit("/",1)[-1]
            if not name or len(name)>200 or any(ord(v)<32 or ord(v)==127 for v in name):
                raise HTTPException(422,"Некорректное имя файла.")
            data=await f.read(25*mib+1);total+=len(data)
            if len(data)>25*mib or total>50*mib:raise HTTPException(413,"Допустимо 25 МБ на файл и 50 МБ на загрузку.")
            payload.append(("files",(name,data,_media_type(data))))
        def verify_scope():
            permits()
            try:
                for sc in scopes:
                    sc.check()
            except gateway.Unavailable as error:
                raise HTTPException(409, str(error)) from None
        verify_scope()
        try:
            async with httpx.AsyncClient(base_url=url+"/",headers={"X-Internal-Secret":secret},
                    transport=gateway.transport,trust_env=False,follow_redirects=False,timeout=60) as client:
                reply=await client.post("media",files=payload)
        except httpx.HTTPError:
            raise HTTPException(502,"Квитанция загрузки не получена. Сверьте медиатеку Булки перед повтором.") from None
        verify_scope()
        if reply.status_code!=200:
            raise HTTPException(reply.status_code if reply.status_code in {403,409,413,422,429} else 502,"Булка не подтвердила загрузку в медиатеку.")
        try:items=reply.json()["files"]
        except (KeyError,ValueError,TypeError):
            raise HTTPException(502,"Булка не вернула список загруженных файлов.") from None
        if not isinstance(items,list) or len(items)!=len(payload):
            raise HTTPException(502,"Проверьте квитанцию загрузки в медиатеке Булки.")
        returned=[]
        for item,(_,file) in zip(items,payload):
            if (not isinstance(item,dict) or not isinstance(item.get("media_id"),str) or not re.fullmatch(r"med_[A-Za-z0-9_-]{1,120}",item['media_id'])
                    or item.get("name")!=file[0] or item.get("size")!=len(file[1])):
                raise HTTPException(502,"Проверьте идентификаторы и размеры новых файлов в медиатеке Булки.")
            returned.append({"name":file[0],"id":item["media_id"]})
        if len({r['id'] for r in returned})!=len(returned):raise HTTPException(502,"Булка повторила ID загруженного файла.")
        return {"files":returned}
    finally:
        await form.close()


def _fingerprint(body: LaunchInput, *, wizard=False) -> str:
    # Existing immutable plans predate optional runtime fields.
    request = body.model_dump(exclude={"request_id", "runtime_overrides"})
    if request.get("setup_id") is None:request.pop("setup_id",None)
    runtime = body.runtime_overrides.model_dump(exclude_none=True) if body.runtime_overrides else {}
    if runtime:
        request["runtime_overrides"] = runtime
    if wizard:
        request["wizard_authority"] = True
    encoded = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _plan(row_id: str) -> dict:
    return db.one("SELECT * FROM bulka_launch_plans WHERE id=?", (row_id,))


def _plan_for_request(user_id: int, request_id: str) -> dict | None:
    return db.one("""SELECT p.* FROM bulka_launch_plans p JOIN bulka_launch_requests r
                     ON r.plan_id=p.id AND r.user_id=p.user_id WHERE r.user_id=? AND r.request_id=?""",
                  (user_id, request_id))


def _own_plan(w: Who, row: dict | None, *, require_cabinets=True) -> dict:
    scope = _scope(w)
    if not row or row["user_id"] != scope.user_id:
        raise HTTPException(404, "План запуска не найден")
    if require_cabinets:
        spec = db.jload(row["spec"], {})
        _checked_cabinets(scope, spec["account"], spec["local_account"], spec["ad_accounts"], spec.get("manual_authority", {}))
    return row


def _wizard_features(runtime):
    return isinstance(runtime,dict) and (runtime.get("start")=="tonight" or runtime.get("adset_daily_budget") is not None)


def _require_wizard_features(runtime,wizard):
    if not wizard and _wizard_features(runtime):
        raise HTTPException(409,"Ночной старт и разовый бюджет подтверждаются через общий мастер Булки.")


def _public_plan(w: Who, row: dict, *, allow_limited=False) -> dict:
    _own_plan(w, row, require_cabinets=False)
    scope = _scope(w)
    spec, receipt = db.jload(row["spec"], {}), db.jload(row["receipt"], {})
    limited = False
    try:
        _checked_cabinets(scope, spec["account"], spec["local_account"], spec["ad_accounts"], spec.get("manual_authority", {}))
    except HTTPException as error:
        if not allow_limited or error.status_code not in (403, 409):
            raise
        # A buyer may learn the outcome of an earlier request after their cabinet was transferred.
        limited = True
    status, detail = row["status"], receipt.get("detail", "")
    if status == "prepared" and row["expires_at"] <= time.time():
        status, detail = "expired", "Срок плана истёк."
    if status in {"preparing", "submitting"} and time.time() - receipt.get("started_at", 0) > REPLY_TIMEOUT:
        status, detail = "unknown", "Булка ещё не подтвердила результат. Проверьте квитанцию."
    result = {"plan_id": row["id"], "request_id": row["request_id"], "status": status, "limited": limited,
              "delivery_status": receipt.get("delivery_status", "PAUSED"), "provider_status": receipt.get("provider_status"),
              "provider_http_status": receipt.get("provider_http_status"), "retry_after": receipt.get("retry_after"),
              "expires_at": row["expires_at"]}
    if limited:
        return {**result, "can_confirm": False, "account": "", "account_name": "", "ad_accounts": [], "ad_account_names": {},
                "preset_id": "", "preset_name": "", "runtime_overrides": {}, "missing_fields": [],
                "job_id": None, "valid": None, "total": None, "detail": "Доступ к кабинету изменился."}
    return {**result, "account": spec["account"], "account_name": spec.get("account_name", ""),
            "ad_accounts": spec["ad_accounts"], "ad_account_names": spec.get("ad_account_names", {}), "preset_id": spec["preset_id"],
            "runtime_overrides": spec.get("runtime_overrides", {}), "missing_fields": receipt.get("missing_fields", []),
            "preset_name": spec["preset_name"], "can_confirm": status == "prepared" and scope.can_write and writes.allowed() and
                (bool(spec.get("wizard_authority")) or not _wizard_features(spec.get("runtime_overrides"))),
            "job_id": row["job_id"], "valid": receipt.get("valid"), "total": receipt.get("total"), "detail": detail,
            "submission_attempted": bool(receipt.get("submission_attempted") or row["job_id"]
                or row["status"] in {"submitting","submitted"} or row["status"] in {"rejected","unknown"} and row["provider_plan_id"]),
            **({"timing": receipt["timing"]} if receipt.get("timing") else {}),
            **({"adset_daily_budget":receipt["adset_daily_budget"]} if receipt.get("adset_daily_budget") else {})}


def _save_error(row_id: str, phase: str, error: bulka.BulkaError) -> dict:
    status = "unknown" if isinstance(error, bulka.BulkaUnknownOutcome) else "rejected"
    with db.transaction():
        row = _plan(row_id)
        if row["status"] == phase:
            receipt = db.jload(row["receipt"], {})
            receipt.update(detail=str(error), provider_http_status=error.status_code, retry_after=error.retry_after,
                           missing_fields=list(error.missing_fields))
            db.exe("UPDATE bulka_launch_plans SET status=?,receipt=? WHERE id=?", (status, db.jdump(receipt), row_id))
            db.audit(row["user_id"], "bulka_launch_" + status, {"id": row_id, "phase": phase})
        return _plan(row_id)


def _expiry(value, local_expiry: float) -> float:
    if not value:
        return local_expiry
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if t.tzinfo:
            return min(t.timestamp(), local_expiry)
    except (ValueError, OverflowError):
        pass
    return local_expiry


@router.post("/launch/plan")
async def prepare(body: LaunchInput, w: Who = Depends(who)):
    if body.request_id.startswith("ktw-"):
        raise HTTPException(422, "Для плана мастера используйте его предпросмотр.")
    return await _prepare(body, w)


async def _current_meta_authorization(account, scoped_health=None):
    with _read_provider():
        profiles = await bulka.accounts()
    status = bulka.latest_authorization_health(scoped_health, *(row.get("authorization_health") for row in profiles
                                                              if row.get("id") == account))
    return status, profiles


async def _check_current_meta_authorization(account, scoped_health=None):
    status, profiles = await _current_meta_authorization(account, scoped_health)
    if status["state"] == "needs_authorization":
        raise HTTPException(409, "Нужен повторный вход в Meta для выбранного аккаунта.")
    return profiles


async def _prepare(body: LaunchInput, w: Who, *, wizard=False, scoped_health=None):
    scope = _scope(w, write=True)
    runtime = body.runtime_overrides.model_dump(exclude_none=True) if body.runtime_overrides else {}
    _require_wizard_features(runtime,wizard)
    if body.setup_id:
        entry=next((v for v in _saved_setups(scope.user_id) if v.id==body.setup_id),None)
        if not entry:raise HTTPException(404,"Связка не найдена в ваших настройках.")
        if (entry.account!=body.account or sorted(entry.ad_accounts)!=sorted(body.ad_accounts)
                or entry.preset_id!=body.preset_id or entry.version!=body.expected_template_version):
            raise HTTPException(409,"Профиль, кабинет или пресет связки изменились. Откройте её заново.")
        if not body.runtime_overrides or not body.runtime_overrides.media_ids:
            raise HTTPException(422,"Для этой связки выберите нейтральное медиа или укажите ID из медиатеки.")
    fingerprint = _fingerprint(body, wizard=wizard)
    def previous():
        saved = _plan_for_request(scope.user_id, body.request_id)
        if saved and saved["request_fingerprint"] != fingerprint:
            raise HTTPException(409, "Параметры запроса изменились. Откройте ранее созданный план.")
        return saved

    saved = previous()
    if saved:
        return _public_plan(w, saved)
    if len(set(body.ad_accounts)) != len(body.ad_accounts):
        raise HTTPException(400, "Кабинет выбран дважды")
    canonical = providers.bulka_account_id(body.account)
    _checked_cabinets(scope, body.account, canonical, body.ad_accounts)
    await _check_current_meta_authorization(body.account, scoped_health)
    with _read_provider():
        (known, links), catalog = await asyncio.gather(_verified_cabinets(body.account, body.ad_accounts), bulka.presets())
    if not set(body.ad_accounts) <= known.keys():
        raise HTTPException(409, "Выбранный кабинет больше недоступен в Булке")
    preset = next((p for p in catalog if p.get("id") == body.preset_id), None)
    if not preset:
        raise HTTPException(404, "Пресет не найден в Булке")
    version = preset.get("version")
    if body.expected_template_version is not None and version != body.expected_template_version:
        raise HTTPException(409, "Пресет изменился. Обновите список пресетов.")
    profile = (db.one("SELECT name FROM fb_accounts WHERE id=? AND name<>''", (canonical,))
               or db.one("SELECT account_name AS name FROM fb_cabinets WHERE account=? AND account_name<>'' LIMIT 1", (canonical,)) or {})
    spec = {"account": body.account, "local_account": canonical, "account_name": profile.get("name") or "",
            "ad_accounts": body.ad_accounts, "ad_account_names": {i: known[i].get("name") or i for i in body.ad_accounts},
            "preset_id": body.preset_id, "preset_name": preset.get("name") or body.preset_id, "version": version}
    if wizard:
        spec["wizard_authority"] = True
    if runtime:
        spec["runtime_overrides"] = runtime
    verified = manual.snapshot(links, body.ad_accounts)
    if verified:
        spec["manual_authority"] = verified
    row_id, now = secrets.token_urlsafe(18), time.time()
    with db.transaction():
        scope = _scope(w, write=True)
        _checked_cabinets(scope, body.account, canonical, body.ad_accounts, expected_manual=verified)
        saved = previous()
        if not saved:
            saved = db.one("""SELECT * FROM bulka_launch_plans WHERE user_id=? AND request_fingerprint=?
                              AND (status IN ('preparing','submitting','unknown') OR
                                   (status='prepared' AND expires_at>?)) ORDER BY created_at DESC LIMIT 1""",
                           (scope.user_id, fingerprint, now))
        if saved:
            db.exe("INSERT OR IGNORE INTO bulka_launch_requests(user_id,request_id,plan_id) VALUES (?,?,?)",
                   (scope.user_id, body.request_id, saved["id"]))
            return _public_plan(w, saved)
        db.exe("""INSERT INTO bulka_launch_plans
                  (id,user_id,request_id,request_fingerprint,spec,status,receipt,created_at,expires_at)
                  VALUES (?,?,?,?,?,'preparing',?,?,?)""",
               (row_id, scope.user_id, body.request_id, fingerprint, db.jdump(spec),
                db.jdump({"started_at": now}), db.now(), now + PLAN_TTL))
        db.exe("INSERT INTO bulka_launch_requests(user_id,request_id,plan_id) VALUES (?,?,?)",
               (scope.user_id, body.request_id, row_id))
    try:
        if runtime.get("pixel_id") and providers.bulka_external_id(canonical)==body.account and not canonical.startswith(providers.BULKA_PREFIX):
            from . import bulka_autopilot as native
            for cabinet in body.ad_accounts:
                try:
                    authority = native.Scope.resolve(canonical, cabinet)
                    reply = await native.request(authority, "POST", "v2/launch-pixels/refresh", body={
                        "account": canonical, "ad_accounts": [cabinet], "pixel_id": runtime["pixel_id"],
                    })
                except native.Unavailable:
                    raise bulka.BulkaError("Булка не смогла подтвердить пиксель выбранного кабинета.",status_code=503) from None
                if not any(item.get("id")==runtime["pixel_id"] for item in reply.get("items",[]) if isinstance(item,dict)):
                    raise bulka.BulkaError("Выбранный пиксель недоступен в этом рекламном кабинете.",status_code=422)
        planned = await bulka.prepare_launch(body.account, body.ad_accounts, body.preset_id,
                                             expected_template_version=version, runtime_overrides=runtime,
                                             **_manual_send_guard(w, spec))
    except bulka.BulkaError as error:
        return _public_plan(w, _save_error(row_id, "preparing", error))
    if (planned.get("would_execute") is not False or planned.get("delivery_status") != "PAUSED"
            or planned.get("valid") is not True or not planned.get("plan_id") or not planned.get("request_hash")):
        error = bulka.BulkaUnknownOutcome("Булка не подтвердила план со статусом PAUSED.")
        return _public_plan(w, _save_error(row_id, "preparing", error))
    receipt = {"provider_status": planned.get("status"), "valid": True, "total": planned.get("total"),
               "delivery_status": "PAUSED"}
    if planned.get("timing"):
        receipt["timing"] = planned["timing"]
    if planned.get("adset_daily_budget"):
        receipt["adset_daily_budget"]=planned["adset_daily_budget"]
    expiry=_expiry(planned.get("expires_at"),now+PLAN_TTL)
    if runtime.get("start")=="tonight":
        midnight=bulka.midnight_start(receipt.get("timing"))
        if not midnight:
            return _public_plan(w,_save_error(row_id,"preparing",bulka.BulkaUnknownOutcome("Булка не подтвердила полночь для выбранного адсета.")))
        expiry=min(expiry,midnight.timestamp())
    try:
        with db.transaction():
            db.exe("""UPDATE bulka_launch_plans SET status='prepared',provider_plan_id=?,provider_hash=?,
                      receipt=?,expires_at=? WHERE id=? AND status='preparing'""",
                   (planned["plan_id"], planned["request_hash"], db.jdump(receipt),
                    expiry, row_id))
            db.audit(scope.user_id, "bulka_launch_planned", {"id": row_id, "account": body.account})
    except sqlite3.IntegrityError:
        error = bulka.BulkaError("Булка уже выдала этот план. Откройте ранее созданную квитанцию.")
        return _public_plan(w, _save_error(row_id, "preparing", error))
    return _public_plan(w, _plan(row_id))


def _record_job(row: dict, job: dict) -> dict:
    with db.transaction():
        current = _plan(row["id"])
        if current["status"] != row["status"] or current["receipt"] != row["receipt"]:
            return current
        receipt = db.jload(current["receipt"], {})
        job_id = job.get("job_id")
        if (not job_id or job.get("type") != "launch" or job.get("plan_id") not in (None, "", row["provider_plan_id"])
                or row["job_id"] and job_id != row["job_id"] or job.get("delivery_status") != "PAUSED"):
            status = "unknown"
            receipt["detail"] = "Данные квитанции Булки не совпали с сохранённым планом."
            job_id = row["job_id"]
        else:
            status = "unknown" if job.get("unknown_outcome") else "submitted"
            receipt.update(provider_status=job.get("status"), delivery_status=job["delivery_status"],
                           detail="Булка проверяет результат операции." if status == "unknown" else "")
            if status == "submitted" and job.get("status") == "completed" and job.get("success") is True:
                created = job.get("created_objects")
                if isinstance(created, list) and all(
                    isinstance(item, dict) and isinstance(item.get("id"), str) and re.fullmatch(r"[0-9]{5,30}", item["id"])
                    and (item.get("level") == "creative" or item.get("level") in {"campaign","adset","ad"} and item.get("status") == "PAUSED")
                    for item in created
                ):
                    receipt["created_objects"] = [{"id": i["id"], "level": i["level"], "status": "PAUSED"}
                                                  for i in created if i["level"] != "creative"]
        db.exe("UPDATE bulka_launch_plans SET status=?,job_id=?,receipt=? WHERE id=?",
               (status, job_id, db.jdump(receipt), row["id"]))
        if row["status"] != status:
            db.audit(row["user_id"], "bulka_launch_" + status, {"id": row["id"], "job_id": job_id})
        return _plan(row["id"])


@router.post("/launch/confirm")
async def confirm(body: ConfirmInput, w: Who = Depends(who)):
    return await _confirm(body, w)


async def _confirm(body: ConfirmInput, w: Who, *, wizard=False, scoped_health=None, execution_guard=None, before_submit=None):
    row = _own_plan(w, _plan(body.plan_id))
    spec = db.jload(row["spec"], {})
    if bool(spec.get("wizard_authority")) != wizard:
        raise HTTPException(409, "Подтвердите план через тот же мастер, где был подготовлен предпросмотр.")
    _require_wizard_features(spec.get("runtime_overrides"),wizard)
    if execution_guard is not None:
        execution_guard()
    if row["status"] != "prepared" or row["expires_at"] <= time.time():
        return _public_plan(w, row)
    scope = _scope(w, write=True)
    profiles = await _check_current_meta_authorization(spec["account"], scoped_health)
    with _read_provider():
        known, _ = await _verified_cabinets(spec["account"], spec["ad_accounts"], profiles=profiles)
    if not set(spec["ad_accounts"]) <= known.keys():
        raise HTTPException(409, "Выбранный кабинет больше недоступен в Булке")
    if before_submit is not None:
        await before_submit()
    with db.transaction():
        scope = _scope(w, write=True)
        row = _own_plan(w, _plan(body.plan_id))
        current_spec=db.jload(row["spec"],{})
        if bool(current_spec.get("wizard_authority")) != wizard:
            raise HTTPException(409, "Права подтверждения плана изменились.")
        _require_wizard_features(current_spec.get("runtime_overrides"),wizard)
        if row["status"] != "prepared" or row["expires_at"] <= time.time():
            return _public_plan(w, row)
        if execution_guard is not None:
            execution_guard()
        receipt = db.jload(row["receipt"], {})
        receipt["started_at"] = time.time()
        receipt["submission_attempted"] = True
        # Persist intent before the only outgoing submission. A retry reads the same receipt.
        db.exe("UPDATE bulka_launch_plans SET status='submitting',receipt=? WHERE id=?",
               (db.jdump(receipt), row["id"]))
        row = _plan(row["id"])
        db.audit(scope.user_id, "bulka_launch_confirmed", {"id": row["id"]})
    try:
        guards = _manual_send_guard(w, spec)
        if execution_guard is not None:
            original = guards.get("before_send")
            def guard():
                if original:
                    original()
                execution_guard()
            guards = {"before_send": guard}
        job = await bulka.submit_launch(row["provider_plan_id"], row["provider_hash"], **guards)
    except bulka.BulkaError as error:
        return _public_plan(w, _save_error(row["id"], "submitting", error))
    return _public_plan(w, _record_job(row, job))


async def _recover(w: Who, row: dict | None):
    row = _own_plan(w, row, require_cabinets=False)
    receipt = db.jload(row["receipt"], {})
    needs_objects = (db.jload(row["spec"], {}).get("wizard_authority") and receipt.get("provider_status") == "completed"
                     and not receipt.get("created_objects"))
    if (row["status"] in {"submitting", "unknown", "submitted"} and row["provider_plan_id"]
            and (needs_objects or not (row["status"] == "submitted" and receipt.get("provider_status") in TERMINAL_JOBS))):
        try:
            job = await bulka.get_launch(plan_id=row["provider_plan_id"], job_id=row["job_id"])
        except bulka.BulkaError as error:
            result = _public_plan(w, _plan(row["id"]), allow_limited=True)
            result["refresh_error"] = "Не удалось сверить квитанцию Булки." if result["limited"] else str(error)
            result["retry_after"] = error.retry_after
            return result
        if job:
            row = _record_job(row, job)
        else:
            row = _plan(row["id"])
    return _public_plan(w, row, allow_limited=True)


@router.get("/launch/by-request/{request_id}")
async def receipt_for_request(request_id: RequestId, w: Who = Depends(who)):
    return await _recover(w, _plan_for_request(w.user["tg_id"], request_id))


@router.get("/launch/{plan_id}")
async def receipt(plan_id: ExternalId, w: Who = Depends(who)):
    return await _recover(w, _plan(plan_id))


from .bulka_wizard import router as wizard_router

router.include_router(wizard_router)

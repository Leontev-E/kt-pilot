"""Use the KT launch matrix with versioned Bulka plans and owner-scoped receipts."""
from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException

from . import bulka, bulka_api as native, bulka_autopilot as gateway
from . import autopilot, bulka_pilot_operations as operations, bulka_delivery as delivery, db, launch_api as shared, launcher, providers, rule_presets, writes
from .api import Who, who


router = APIRouter(prefix="/wizard")
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{8,100}")
PROFILE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
MEDIA_ID = re.compile(r"med_[A-Za-z0-9_-]{1,120}")
PREFIX = "bulka_wizard_plan:"
MIDNIGHT_UNAVAILABLE = "Булка не подтвердила начало адсета в 00:00 МСК для этой связки и кабинета."
READINESS_BATCH_SIZE = 20


def _owner(w, external, ads, *, write=False):
    scope = native._scope(w, write=write)
    if not isinstance(external, str) or not PROFILE_ID.fullmatch(external):
        raise HTTPException(422, "Проверьте выбранный профиль.")
    alias = providers.bulka_account_id(external)
    native._checked_cabinets(scope, external, alias, ads)
    if not alias.isascii() or not alias.isdigit():
        raise HTTPException(409, "Для этого профиля ещё не настроена привязка мастера к Булке.")
    return alias


def _id_rows(items):
    if not isinstance(items, list):
        raise HTTPException(502, "Булка не вернула список объектов кабинета.")
    result = []
    for row in items:
        if not isinstance(row, dict) or not re.fullmatch(r"[0-9]{5,30}", str(row.get("id") or "")):
            raise HTTPException(502, "Булка не подтвердила ID объекта в выбранном кабинете.")
        result.append({"id": str(row["id"]), "name": str(row.get("name") or row["id"])})
    return result


async def _catalog(w):
    native._scope(w)
    with native._read_provider():
        rows = await bulka.presets()
    native._scope(w)
    return [row for row in rows if row.get("validation_status") == "valid" and type(row.get("version")) is int]


def _limit_row(cabinet):
    amount = shared._positive_budget(cabinet.get("daily_spend_limit"))
    return {"name": cabinet.get("name"), "currency": cabinet.get("currency"), "dsl_status": "known" if amount is not None else "unknown",
            "daily_spend_limit": format(amount, "f") if amount is not None else None}


async def cabinet_readiness(w, external, ads):
    alias = _owner(w, external, ads)
    scopes = [gateway.Scope.resolve(alias, ad) for ad in dict.fromkeys(ads)]
    invalid_message = "Булка не подтвердила состояние кабинетов в Meta."
    states = {}
    for offset in range(0, len(scopes), READINESS_BATCH_SIZE):
        batch = scopes[offset:offset + READINESS_BATCH_SIZE]
        requested = [scope.cabinet for scope in batch]
        for scope in batch:
            scope.check()
        payload = await gateway.request(batch[0], "GET", "ad-accounts",
                                        params={"account": alias, "ad_account": requested})
        rows = payload.get("ad_accounts") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise gateway.Unavailable(invalid_message)
        batch_states = {}
        for row in rows:
            if not isinstance(row, dict):
                raise gateway.Unavailable(invalid_message)
            identity, status, usable = row.get("id"), row.get("status"), row.get("usable")
            if (not gateway.identifier(identity) or identity not in requested or identity in batch_states
                    or not isinstance(status, str) or not re.fullmatch(r"[0-9]{1,3}", status)
                    or type(usable) is not bool or usable != (status == "1")):
                raise gateway.Unavailable(invalid_message)
            batch_states[identity] = {"status": status, "usable": usable}
        if batch_states.keys() != set(requested):
            raise gateway.Unavailable(invalid_message)
        states.update(batch_states)
    for scope in scopes:
        scope.check()
    _owner(w, external, ads)
    return states


class Provider:
    def __init__(self, w, external, ads, body=None):
        self.w, self.external, self.ads = w, external, ads
        self.alias = _owner(w, external, ads)
        self.body = body or {}
        self.fetched = {}
        self.budget_override = None
        self.limit_cache = {}

    async def options(self, preset, *, cached_only=False):
        if not native._scope(self.w).can_write:
            raise HTTPException(403, "Для параметров запуска нужен доступ к кабинету.")
        if not isinstance(preset, str) or not PROFILE_ID.fullmatch(preset):
            raise HTTPException(422, "Выберите пресет Булки.")
        key=(preset,cached_only)
        if key in self.fetched:
            return self.fetched[key]
        metadata, by_ad, pixels = None, {}, {}
        health = await native._current_meta_authorization(self.external)
        midnight, manual_budget = True, True
        account_currencies, offsets = set(), set()
        for ad in self.ads:
            _owner(self.w, self.external, self.ads)
            try:
                scope = gateway.Scope.resolve(self.alias, ad)
                result = await gateway.request(scope, "GET", "v2/launch-options", params={
                    "account": self.alias, "ad_account": ad, "preset": preset})
            except gateway.TemporaryUnavailable as error:
                headers={"Retry-After":str(error.retry_after)} if error.retry_after is not None else None
                raise HTTPException(503,"Не удалось получить страницы и пиксели Булки.",headers=headers) from None
            except gateway.Unavailable:
                raise HTTPException(409, "Не удалось получить страницы и пиксели Булки.") from None
            if (result.get("account") != self.alias or result.get("ad_account") != ad or result.get("preset_id") != preset
                    or type(result.get("version")) is not int or result["version"] < 1):
                raise HTTPException(409, "Булка не подтвердила версию пресета и выбранный кабинет.")
            fixed = {field: result.get(field) for field in ("version", "budget_type", "budget_object", "budget_from", "budget_to", "currency")}
            if metadata is not None and metadata != fixed:
                raise HTTPException(409, "Параметры пресета изменились во время проверки.")
            metadata = fixed
            health = bulka.latest_authorization_health(health, result.get("authorization_health"))
            unit=result.get("account_currency")
            unit=unit if isinstance(unit,str) and re.fullmatch("[A-Z]{3}",unit) else None
            offset=result.get("budget_minor_offset")
            offset=offset if type(offset) is int and offset in (1,100) else None
            account_currencies.add(unit)
            offsets.add(offset)
            midnight = midnight and result.get("supports_midnight_start") is True
            manual_budget = (manual_budget and result.get("supports_adset_daily_budget") is True
                             and fixed["budget_type"]=="daily" and fixed["budget_object"]=="adset"
                             and unit is not None and unit==fixed["currency"] and offset is not None)
            by_ad[ad], pixels[ad] = _id_rows(result.get("pages")), _id_rows(result.get("pixels"))
        for ad in self.ads:
            if not pixels[ad] and not cached_only and health["state"] != "needs_authorization":
                _owner(self.w, self.external, self.ads)
                try:
                    scope=gateway.Scope.resolve(self.alias,ad)
                    catalog = await gateway.request(scope, "POST", "v2/launch-pixels/refresh",
                                                    body={"account": self.alias, "ad_accounts": [ad]})
                except gateway.Unavailable:
                    raise HTTPException(409, "Не удалось получить страницы и пиксели Булки.") from None
                if (catalog.get("connection_id") != self.external or catalog.get("account_ids") != ["act_"+ad]
                        or catalog.get("fresh") is not True):
                    raise HTTPException(409, "Булка не подтвердила список пикселей выбранного кабинета.")
                pixels[ad] = _id_rows(catalog.get("items"))
        _owner(self.w, self.external, self.ads)
        pages = shared._page_choices({"by_ad_account": by_ad}, self.ads)
        common_pixels = shared._page_choices({"by_ad_account": pixels}, self.ads)["pages"]
        self.fetched[key] = {**pages, **metadata, "pixels": common_pixels, "pixels_by_ad_account": pixels,
                                "authorization_health": health,
                                "supports_midnight_start": midnight, "supports_adset_daily_budget": manual_budget and len(offsets)==1,
                                "account_currency": next(iter(account_currencies)) if len(account_currencies)==1 else None,
                                "budget_minor_offset": next(iter(offsets)) if len(offsets)==1 else None}
        if metadata["currency"] == "USD" and account_currencies == {"USD"}:
            self.fetched[key].update(campaign_budget_default={"currency":"USD", "from":"10.00", "to":"15.00"},
                                     supports_campaign_daily_budget=manual_budget and offsets == {100})
        return self.fetched[key]

    async def require_ready_cabinets(self):
        try:
            states = await cabinet_readiness(self.w, self.external, self.ads)
        except gateway.TemporaryUnavailable as error:
            headers = {"Retry-After": str(error.retry_after)} if error.retry_after is not None else None
            raise HTTPException(503, "Булка не смогла проверить состояние выбранных кабинетов в Meta.", headers=headers) from None
        except gateway.Unavailable:
            raise HTTPException(409, "Булка не подтвердила состояние выбранных кабинетов в Meta.") from None
        if not all(states.get(ad, {}).get("usable") is True for ad in self.ads):
            raise HTTPException(409, "Выбранный рекламный кабинет больше не активен или недоступен в Булке.")

    async def preset(self, preset_id):
        preset = next((p for p in await _catalog(self.w) if p["id"] == preset_id), None)
        if not preset:
            raise HTTPException(409, "Пресет Булки недоступен. Обновите список.")
        with native._read_provider():
            cabinets, _ = await native._verified_cabinets(self.external, self.ads)
        if not set(self.ads) <= cabinets.keys():
            raise HTTPException(409, "Выбранный рекламный кабинет больше недоступен в Булке.")
        await self.require_ready_cabinets()
        self.limit_cache = {ad:_limit_row(cabinets[ad]) for ad in self.ads}
        options = await self.options(preset_id)
        if (options.get("authorization_health") or {}).get("state")=="needs_authorization":
            raise HTTPException(409, "Нужен повторный вход в Meta для выбранного аккаунта.")
        if not isinstance(options.get("currency"), str) or not re.fullmatch(r"[A-Z]{3}", options["currency"]):
            raise HTTPException(409, "Булка не подтвердила валюту бюджета пресета.")
        version = self.body.get("expected_template_version")
        if preset["version"] != options["version"] or (version is not None and (type(version) is not int or version != options["version"])):
            raise HTTPException(409, "Версия пресета изменилась. Откройте свежий предпросмотр.")
        if self.body.get("start")=="tonight" and not options["supports_midnight_start"]:
            raise HTTPException(409, MIDNIGHT_UNAVAILABLE)
        low = shared._positive_budget(options.get("budget_from"))
        high = low if options.get("budget_to") is None else shared._positive_budget(options["budget_to"])
        paid_usd = self.body.get("delivery_intent") == delivery.INTENT and options["currency"] == "USD"
        if paid_usd and (self.body.get("budget") is not None or self.body.get("budget_currency") is not None):
            raise HTTPException(422, "Для запуска в USD указывайте общий дневной бюджет кампании.")
        if self.body.get("campaign_daily_budget") is not None and not paid_usd:
            raise HTTPException(422, "Общий бюджет кампании от $10 до $15 доступен для запуска в USD.")
        if not paid_usd and "budget_currency" in self.body:
            if not options["supports_adset_daily_budget"] or type(version) is not int:
                raise HTTPException(409, "Булка не подтвердила разовую сумму для выбранной версии дневного бюджета адсета.")
            currency=self.body["budget_currency"]
            if currency!=options["currency"] or any(cabinets[ad].get("currency")!=currency for ad in self.ads):
                raise HTTPException(409, "Валюта разового бюджета не совпадает с валютой кабинета и пресета.")
            try:
                budget=bulka.checked_runtime({"adset_daily_budget":{"amount":self.body.get("budget"),"currency":currency}}).adset_daily_budget
            except bulka.BulkaError as error:
                raise HTTPException(422,str(error)) from None
            minor=Decimal(budget.amount)*options["budget_minor_offset"]
            if minor!=minor.to_integral_value():
                raise HTTPException(422,"Укажите сумму в минимальных единицах валюты кабинета.")
            self.budget_override=budget.model_dump()
        elif self.body.get("budget") is not None:
            if low is None or high != low or low != Decimal(str(self.body["budget"])):
                raise HTTPException(409, "Бюджет задаёт версия пресета Булки. Выберите пресет с нужной суммой или оставьте поле пустым.")
            if options.get("currency") != "USD":
                raise HTTPException(409, "Бюджет этого пресета задан в другой валюте. Оставьте сумму из пресета.")
        pixel = str(self.body.get("pixel") or "")
        if pixel and pixel not in {p["id"] for p in options["pixels"]}:
            raise HTTPException(409, "Пиксель недоступен во всех выбранных кабинетах.")
        return {**preset, **{k: options[k] for k in ("budget_from", "budget_type", "budget_object", "currency")},
                "budget_to": str(high) if high is not None else None}

    async def default_preset(self, prepared):
        _, _, default = await _preset_choices(self.w, int(prepared["campaign"]["id"]))
        if not default:
            raise HTTPException(409, "Выберите пресет Булки в параметрах запуска.")
        return await self.preset(default["id"])

    async def campaign_budgets(self, preset, adsets, count, *, reviewed=None):
        if self.body.get("delivery_intent") != delivery.INTENT or preset["currency"] != "USD":
            return None
        options = await self.options(preset["id"])
        if (options["account_currency"] != "USD" or options["budget_type"] != "daily"
                or any(row.get("currency") != "USD" for row in self.limit_cache.values())):
            raise HTTPException(409, "Для этого запуска нужен подтверждённый дневной бюджет в USD.")
        manual = self.body.get("campaign_daily_budget")
        if options["budget_object"] == "campaign":
            fixed = shared._daily_campaign_budget(preset, None, adsets)
            if fixed is None or not 10 <= fixed <= 15 or fixed * 100 != (fixed * 100).to_integral_value():
                raise HTTPException(409, "Выберите пресет с фиксированным дневным бюджетом кампании от $10 до $15.")
            if manual is not None and shared._usd_campaign_cents(manual, 1) != fixed * 100:
                raise HTTPException(409, "Этот пресет задаёт дневной бюджет кампании. Выберите пресет с нужной суммой.")
            return [{"daily_budget_per_campaign":format(fixed, ".2f"), "estimated_daily_budget":float(fixed)} for _ in range(count)]
        if options.get("supports_campaign_daily_budget") is not True:
            raise HTTPException(409, "Булка не поддерживает дневной бюджет кампании для выбранного пресета и кабинетов.")
        requested = shared._usd_campaign_cents(manual, adsets) if manual is not None else None
        if reviewed is not None:
            totals = [shared._usd_campaign_cents(pair.get("daily_budget_per_campaign"), adsets) for pair in reviewed]
            if requested is not None and any(total != requested for total in totals):
                raise HTTPException(409, "Бюджет пары отличается от согласованной суммы кампании.")
        elif requested is not None:
            totals = [requested] * count
        else:
            low, high = (1000 + adsets - 1) // adsets, 1500 // adsets
            totals = [(low + secrets.randbelow(high - low + 1)) * adsets for _ in range(count)]
        allocations = []
        for cents in totals:
            total = Decimal(cents) / 100
            per_adset = format(Decimal(cents // adsets) / 100, ".2f")
            allocations.append({"daily_budget_per_campaign":format(total, ".2f"), "estimated_daily_budget":float(total),
                                "daily_budget_per_adset":per_adset, "adset_daily_budget":{"amount":per_adset, "currency":"USD"}})
        return allocations

    async def budget_rows(self):
        rows = []
        for ad in self.ads:
            _owner(self.w, self.external, [ad])
            try:
                scope = gateway.Scope.resolve(self.alias, ad)
                tree = await gateway.live(scope)
            except gateway.Unavailable:
                return None
            children = {}
            for entry in tree["adsets"].values():
                children.setdefault(entry.get("campaign_id"), []).append(entry)
            for cid, campaign in tree["campaigns"].items():
                for aset in children.get(cid) or [{}]:
                    row = {"account": self.alias, "ad_account_id": ad, "currency": campaign.get("currency"),
                           "campaign_id": cid, "adset_id": aset.get("id")}
                    for prefix, obj in (("campaign", campaign), ("adset", aset)):
                        row.update({prefix + "_" + field: obj.get(field) for field in ("status","daily_budget","lifetime_budget")})
                        row[prefix+"_effective_status"] = obj.get("shown")
                    rows.append(row)
        return rows


async def _preset_choices(w, campaign_id):
    rows = await _catalog(w)
    saved = [s for s in native._saved_setups(w.user["tg_id"]) if s.keitaro_campaign_id == campaign_id]
    allowed = []
    for entry in saved:
        try:
            _owner(w, entry.account, entry.ad_accounts)
        except HTTPException as error:
            if error.status_code != 403:
                raise
        else:
            allowed.append((entry.preset_id, entry.version))
    matched = [row for row in rows if (row["id"], row["version"]) in allowed]
    return rows, matched, matched[0] if len(matched) == 1 else None


@router.get("/state")
async def state(w: Who = Depends(who)):
    scope = native._scope(w)
    writable = scope.can_write and writes.allowed()
    reason = ""
    if writable:
        rows = db.q("SELECT c.account,c.ad_account FROM fb_cabinets c JOIN fb_bulka_bindings b ON b.account=c.account "
                    "WHERE c.user_id=? ORDER BY c.account,c.ad_account", (scope.user_id,))
        writable = False
        reason = "За вами не закреплён кабинет Булки."
        seen = set()
        for row in rows:
            if row["account"] in seen:
                continue
            seen.add(row["account"])
            try:
                await gateway.require_write_capability(gateway.Scope.resolve(row["account"], row["ad_account"]))
            except gateway.Unavailable as error:
                reason = str(error)
            else:
                writable, reason = True, ""
                break
    return {"ok": True, "can_launch": writable, "is_owner": scope.all, "reason": reason, "one_confirm_version": 1,
            "start_modes": ["now"], "start_unavailable": {"tonight": "Выберите кабинет и связку для проверки старта в 00:00 МСК."},
            "dry_run": False, "write_enabled": writes.allowed(), "provider": "bulka"}


@router.get("/cabinets")
async def my_cabinets(w: Who = Depends(who)):
    scope = native._scope(w)
    owned = db.q("SELECT * FROM fb_cabinets WHERE user_id=? ORDER BY account,ad_account", (scope.user_id,))
    if not owned:
        return {"mine": []}
    with native._read_provider():
        names = {p["id"]: p.get("name") for p in await bulka.accounts() if native._draft_profile(p)}
    rows = []
    for alias in dict.fromkeys(r["account"] for r in owned):
        external = providers.bulka_external_id(alias)
        if external not in names:
            continue
        actual = {r["id"]: r for r in (await native.ad_accounts(external, w))["ad_accounts"] if r["mine"]}
        for row in owned:
            if row["account"] == alias and row["ad_account"] in actual:
                info = actual[row["ad_account"]]
                rows.append({"account": external, "ad_account": row["ad_account"], "name": info["name"],
                             "account_name": names[external] or row.get("account_name") or alias, "currency": info["currency"]})
    return {"mine": rows}


@router.get("/ad-accounts")
async def ad_accounts(account: str, w: Who = Depends(who)):
    values = (await native.ad_accounts(account, w))["ad_accounts"]
    with native._read_provider():
        known, _ = await native._verified_cabinets(account)
    selected = [v["id"] for v in values if v["mine"] and v["can_launch"] and v["id"] in known]
    states = {}
    if selected:
        try:
            states = await cabinet_readiness(w, account, selected)
        except gateway.Unavailable:
            pass
    rows = []
    for v in values:
        remote = known.get(v["id"], {})
        state = states.get(v["id"])
        if not v["mine"]:
            reason = "not_claimed"
        elif not v["can_launch"]:
            reason = "no_write_access"
        elif not state:
            reason = "native_unavailable"
        else:
            reason = "ready" if state["usable"] else "native_inactive"
        rows.append({**v, "usable": reason == "ready", "status": state["status"] if state else "",
                     "readiness_reason": reason, "daily_limit": shared._daily_limit(_limit_row(remote), time.time(), False)})
    return {"ad_accounts": rows}


@router.get("/campaign/{campaign_id}")
async def campaign(campaign_id: int, buyer: str = "", fresh: bool = False, w: Who = Depends(who)):
    native._scope(w)
    current = await shared._campaign_access(w, campaign_id)
    data = await launcher.prepare(campaign_id, buyer, "")
    await shared._campaign_access(w, campaign_id)
    catalog, matched, default = await _preset_choices(w, campaign_id)
    rule_presets.record_context(current)
    selected = rule_presets.select_default(w.user["tg_id"], campaign_id, {"geos": (data.get("geo") or {}).get("codes") or []})
    return {**data, "preset": default, "preset_why": "Сохранённая связка" if default else "",
            "preset_options": matched + [p for p in catalog if p not in matched], "preset_ids": [p["id"] for p in catalog],
            "preset_error": "", "rule_default": selected}


@router.get("/pages")
async def pages(account: str, ad_accounts: str, preset: str, cached_only: bool=False, w: Who = Depends(who)):
    provider = Provider(w, account, shared._selected_ad_accounts(ad_accounts))
    return await provider.options(preset,cached_only=cached_only)


@router.get("/launch-rule-options")
async def launch_rule_options(campaign_id: int, account: str, ad_accounts: str, w: Who = Depends(who)):
    alias = _owner(w, account, shared._selected_ad_accounts(ad_accounts))
    return await shared.launch_rule_options(campaign_id, alias, ad_accounts, w)


@router.get("/daily-limits")
async def daily_limits(account: str | None = None, w: Who = Depends(who)):
    rows = (await my_cabinets(w))["mine"]
    items = []
    for profile in dict.fromkeys(r["account"] for r in rows if not account or account == r["account"]):
        grants = {r["ad_account"] for r in rows if r["account"] == profile}
        with native._read_provider():
            catalog, _ = await native._verified_cabinets(profile, grants)
        for ad in sorted(grants & catalog.keys()):
            _owner(w, profile, [ad])
            items.append({"account": profile, "ad_account_id": ad, "name": catalog[ad].get("name") or ad,
                          **shared._daily_limit(_limit_row(catalog[ad]), time.time(), False)})
    return {"ok": True, "items": items, "profiles": [], "auto_from_fbtool": False, "can_configure": False}


@router.post("/daily-limits/refresh")
async def refresh_limits(body: dict, w: Who = Depends(who)):
    return await daily_limits(body.get("account"), w)


def _plan_key(user_id, request_id):
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        raise HTTPException(422, "Для запуска нужен идентификатор запроса мастера.")
    return hashlib.sha256(f"bulka-wizard:{user_id}:{request_id}".encode()).hexdigest()[:32]


def _load(w, plan_id):
    if not isinstance(plan_id, str) or not re.fullmatch(r"[a-f0-9]{32}", plan_id):
        raise HTTPException(404, "План запуска не найден.")
    record = db.jload(db.get_setting(PREFIX + plan_id), None)
    if not record or record["user_id"] != native._scope(w).user_id:
        raise HTTPException(404, "План запуска не найден.")
    _owner(w, record["account"], record["ad_accounts"])
    return record


def _child_request(record, slot):
    return "ktw-" + record["id"] + "-" + str(slot)


def _creative_inputs(body, alias):
    ads = body.get("ad_accounts")
    if not isinstance(ads, list) or not 1 <= len(ads) <= 20 or any(not isinstance(ad, str) or not re.fullmatch(r"[0-9]{5,30}", ad) for ad in ads):
        raise HTTPException(422, "Выберите до двадцати кабинетов Булки.")
    if len(set(ads)) != len(ads):
        raise HTTPException(422, "В выборе повторяется кабинет.")
    result = shared._launch_inputs({**body, "account": alias})
    for creative in result[-1]:
        if not MEDIA_ID.fullmatch(creative["id"]) or creative["path"] not in (creative["id"], "pilot-media:" + creative["id"]):
            raise HTTPException(422, "Выберите файл из медиатеки Булки.")
    return result


def _check_setup(w, body):
    if "setup_id" not in body or body["setup_id"] is None:
        return
    entry = next((s for s in native._saved_setups(w.user["tg_id"]) if s.id == body["setup_id"]), None)
    if entry is None:
        raise HTTPException(404, "Сохранённая связка недоступна.")
    if (entry.account != body.get("account") or sorted(entry.ad_accounts) != sorted(body.get("ad_accounts") or [])
            or entry.keitaro_campaign_id != body.get("campaign_id") or entry.preset_id != body.get("preset")
            or entry.version != body.get("expected_template_version")):
        raise HTTPException(409, "Изменился профиль, кабинет, кампания или версия сохранённой связки.")


def _runtime(plan, pair, body):
    spec = plan["per_ad"][pair["ad_account_id"]]["spec"]
    values = {"destination_url": pair["link"], "url_tags": pair["url_params"], "media_ids": [pair["creative_id"]],
              "page_id": spec["page_id"], "pixel_id": body.get("pixel"), "adset_count": plan["adsets"],
              "text": spec["body"], "headline": spec["title"], "description": spec["description"],
              "cta": spec["call_to_action"], "start": spec["start"], "timezone": "Europe/Moscow",
              "campaign_count": 1, "copies": 1, "ads_per_adset": 1}
    budget = pair.get("adset_daily_budget") or plan.get("adset_daily_budget")
    if budget:
        values["adset_daily_budget"] = budget
    return bulka.checked_runtime(values).model_dump(exclude_none=True)


def _midnight_deadline(plan, receipts):
    if plan.get("spec",{}).get("start")!="tonight" or len(receipts)!=len(plan["pairs"]):
        return None
    instants={bulka.midnight_start(row.get("timing")) for row in receipts}
    if len(instants)!=1 or None in instants:
        return None
    return instants.pop().timestamp()


def _with_progress(record, receipts, *, worker_pending=False):
    jobs = []
    for pair, row in zip(record["preview"]["pairs"], receipts):
        state = row.get("status", "preparing")
        upstream = row.get("provider_status")
        if state == "submitted":
            stage = {"completed": "done", "cancelled": "cancelled", "canceled": "cancelled", "rejected": "failed", "failed": "failed"}.get(upstream, "running")
        else:
            stage = {"rejected": "failed", "expired": "expired", "unknown": "requires_verification", "submitting": "requires_verification"}.get(state, state)
        if stage == "done":
            if str(pair["slot_index"]) in record.get("attached", {}):
                stage = "attached"
            else:
                stage = "submitted" if worker_pending else "requires_verification"
        elif worker_pending:
            stage = {"prepared": "queued", "preparing": "creating", "running": "creating",
                     "requires_verification": "submitted" if row.get("submission_attempted") else "creating"}.get(stage, stage)
        jobs.append({"n": pair["slot_index"], "ad_account": pair["ad_account_id"], "creative_name": pair["creative_filename"],
                     "status": stage, "stage_status": stage, "job_id": row.get("job_id"), "provider_status": upstream,
                     "detail": row.get("detail", ""), "delivery_status": "ACTIVE" if record.get("activated_at") else "PAUSED"})
    total = len(jobs)
    states = [j["status"] for j in jobs]
    remaining = sum(row.get("status") == "prepared" for row in receipts)
    expires_at = min([record["preview"]["expires_at"]] + [r["expires_at"] for r in receipts if r.get("expires_at")])
    midnight=_midnight_deadline(record["preview"],receipts)
    if midnight is not None:
        expires_at=min(expires_at,midnight)
    can_resume = bool(record.get("confirmed") and remaining and expires_at > time.time()
                      and (record["preview"].get("spec",{}).get("start")!="tonight" or midnight is not None)
                      and all(s in {"prepared", "attached", "running"} for s in states))
    if all(s == "attached" for s in states):
        state = "done"
    elif any(s == "requires_verification" for s in states):
        state = "requires_verification"
    elif any(s in {"failed","expired","cancelled"} for s in states):
        state = "partial" if any(s in {"attached","running"} for s in states) else "failed"
    elif record.get("confirmed") or "running" in states:
        state = "running"
    elif all(s == "prepared" for s in states):
        state = "prepared"
    else:
        state = "preparing"
    unsent=(record.get("confirmed") is False and not record.get("attached") and bool(receipts) and len(receipts)==len(record["preview"]["pairs"])
            and all(row.get("status") in {"preparing","prepared","expired","rejected"} and row.get("limited") is False
                    and row.get("submission_attempted") is False and "job_id" in row and row["job_id"] is None
                    and row.get("plan_id") and row.get("request_id")==_child_request(record,pair["slot_index"])
                    for pair,row in zip(record["preview"]["pairs"],receipts)))
    if unsent and (expires_at<=time.time() or delivery.obsolete_budget(record)) and state in {"prepared","preparing"}:
        state="expired"
    can_discard=bool(unsent and state in {"failed","expired"})
    counts = {"queued": states.count("queued"), "running": states.count("running"), "attached": states.count("attached"), "done": states.count("attached"),
              "failed": states.count("failed"), "requires_verification": states.count("requires_verification")}
    if worker_pending:
        counts.update({stage: states.count(stage) for stage in ("submitted", "creating")})
        counts["running"] += counts["submitted"] + counts["creating"]
    batch = {"id": record["id"], "plan_id": record["id"], "status": state, "total": total,
             "campaign_name": record["preview"]["campaign"]["name"], "stage_counts": counts, "done": counts["done"],
             "jobs": jobs, "created_at": record["created_at"], "delivery_status": "ACTIVE" if record.get("activated_at") else "PAUSED"}
    return {"plan_id": record["id"], "request_id": record["request_id"], "provider": "bulka", "status": state,
            "batch": batch, "chunks": [batch], "chunk_count": 1, "total_campaigns": total, "stage_counts": counts,
            "expires_at": expires_at, "can_resume": can_resume, "remaining_pairs": remaining,
            "confirmed":record.get("confirmed") is True,"can_discard_preview":can_discard,
            "requires_verification": counts["requires_verification"],
            "delivery_status": "ACTIVE" if record.get("activated_at") else "PAUSED",
            "activation_status": "active" if record.get("activated_at") else "separate_confirmation",
            "can_activate": bool(record.get("confirmed") and state == "done" and not record.get("activated_at")),
            "activation_confirmed_at": record.get("activated_at"),
            **({"timing":[r["timing"] for r in receipts]} if midnight is not None else {})}


async def _receipts(w, record, *, local_only=False):
    receipts = []
    for pair in record["preview"]["pairs"]:
        rid = _child_request(record, pair["slot_index"])
        saved = native._plan_for_request(record["user_id"], rid)
        if not saved:
            receipts.append({})
        elif local_only:
            receipts.append(native._public_plan(w, saved, allow_limited=True))
        else:
            receipts.append(await native._recover(w, saved))
    return receipts


def _recorded_creation(record, pair, alias):
    slot = pair["slot_index"]
    row = native._plan_for_request(record["user_id"], _child_request(record, slot))
    if not row:
        raise gateway.Unavailable("В Булке отсутствует квитанция создания.")
    spec, receipt = db.jload(row["spec"], {}), db.jload(row["receipt"], {})
    ad = pair["ad_account_id"]
    if (row["status"] != "submitted" or receipt.get("provider_status") != "completed" or not row["job_id"]
            or not spec.get("wizard_authority") or spec.get("local_account") != alias or spec.get("account") != record["account"]
            or spec.get("ad_accounts") != [ad] or receipt.get("delivery_status") != "PAUSED"):
        raise gateway.Unavailable("Булка ещё не подтвердила создание объектов выбранного кабинета.")
    objects = receipt.get("created_objects") or []
    if not isinstance(objects, list) or any(
        not isinstance(item, dict) or not re.fullmatch(r"[0-9]{5,30}", str(item.get("id") or ""))
        or item.get("status") != "PAUSED" or item.get("level") not in {"campaign","adset","ad"}
        for item in objects
    ):
        raise gateway.Unavailable("Сохранённая квитанция создания неполная.")
    levels = {"campaigns": "campaign", "adsets": "adset", "ads": "ad"}
    ids = {level: sorted(i["id"] for i in objects if i.get("level") == singular) for level, singular in levels.items()}
    if (len(ids["campaigns"]) != 1 or len(ids["adsets"]) != record["preview"]["adsets"] or len(ids["ads"]) != len(ids["adsets"])
            or len(set(i for group in ids.values() for i in group)) != sum(map(len, ids.values()))):
        raise gateway.Unavailable("Состав созданных объектов ещё не подтверждён полностью.")
    return ids


async def _created(w, record, pair, *, activating=False, tree=None):
    ad = pair["ad_account_id"]
    alias = _owner(w, record["account"], [ad])
    ids = _recorded_creation(record, pair, alias)
    scope = gateway.Scope.resolve(alias, ad)
    tree = tree if tree is not None else await gateway.live(scope)
    if tree.get("account") != scope.alias or tree.get("ad_account") != scope.cabinet:
        raise gateway.Unavailable("Иерархия относится к другому кабинету.")
    campaign = ids["campaigns"][0]
    allowed = {"PAUSED", "ACTIVE"} if activating else {"PAUSED"}
    for level, items in ids.items():
        for identity in items:
            item = tree[level].get(identity) or {}
            if (item.get("account_id") != ad or item.get("status") not in allowed
                    or level != "campaigns" and item.get("campaign_id") != campaign):
                raise gateway.Unavailable("Состояние созданного объекта или его родитель изменились.")
    for level in ("adsets", "ads"):
        actual = {v["id"] for v in tree[level].values() if v.get("campaign_id") == campaign and v.get("status") not in {"DELETED","ARCHIVED"}}
        if actual != set(ids[level]):
            raise gateway.Unavailable("Состав кампании изменился после подтверждения плана.")
    if {tree["ads"][i].get("adset_id") for i in ids["ads"]} != set(ids["adsets"]):
        raise gateway.Unavailable("Объявления по квитанции относятся к другим адсетам.")
    return scope, ids, tree


async def _attach(w, record, receipts):
    for pair, row in zip(record["preview"]["pairs"], receipts):
        slot = str(pair["slot_index"])
        if slot in record.get("attached", {}) or row.get("status") != "submitted" or row.get("provider_status") != "completed":
            continue
        try:
            await shared._campaign_access(w, int(record["preview"]["campaign"]["id"]))
            scope, ids, tree = await _created(w, record, pair)
            campaign = ids["campaigns"][0]
            ad = pair["ad_account_id"]
            with db.transaction():
                _owner(w, record["account"], [ad], write=True)
                saved = _load(w, record["id"])
                if slot in saved.get("attached", {}):
                    record = saved
                    continue
                if db.one("SELECT 1 FROM fb_campaigns WHERE campaign_id=?", (campaign,)):
                    raise gateway.Unavailable("Кампания уже привязана к другой записи КТ Pilot.")
                preview = saved["preview"]
                assigned = preview["per_ad"][ad].get("rule_policy")
                if preview.get("rule_version_id") is not None and not assigned:
                    raise gateway.Unavailable("В сохранённом плане нет подтверждённой версии правил для этого кабинета.")
                enabled = "rule_version_id" not in preview or preview.get("rule_version_id") is not None
                autopilot.manage(campaign, scope.alias, ad, tree["campaigns"][campaign].get("name") or pair["creative_filename"],
                                 int(preview["campaign"]["id"]), saved["user_id"], managed=enabled)
                if assigned:
                    rule_presets.attach_launch_policy(saved["user_id"], campaign, assigned)
                saved.setdefault("attached", {})[slot] = ids
                db.set_setting(PREFIX + saved["id"], db.jdump(saved))
                record = saved
        except (gateway.Unavailable, rule_presets.PolicyError, HTTPException) as error:
            row["detail"] = str(getattr(error, "detail", error))
    return record


async def _progress(w, record, *, attach=True):
    paid = delivery.requested(record)
    entry = delivery._entry(record["id"]) if paid else None
    worker_pending = bool(entry and entry["finished_at"] is None and entry["next_at"] is not None)
    # The worker owns provider polling while it has a scheduled or in-flight reconciliation.
    rows = await _receipts(w, record, local_only=worker_pending)
    if attach and record.get("confirmed") and not paid:
        record = await _attach(w, record, rows)
    result = _with_progress(record, rows, worker_pending=worker_pending)
    allowed = native._scope(w).can_write and writes.allowed()
    result["can_activate"] = result["can_activate"] and allowed
    result["can_resume"] = result["can_resume"] and allowed
    if result["can_resume"] and "snapshot" in record:
        result["resume_snapshot"] = record["snapshot"]
    if result["status"] == "prepared":
        result["preview"] = _preview(record, rows)
    result = delivery.progress(record, result, entry, worker_pending=worker_pending)
    if not allowed and "can_review_remaining_activation" in result:
        result["can_review_remaining_activation"] = False
    if paid and entry and record.get("confirmed"):
        _paid_creation_progress(w, record, rows, result)
    return result


def _paid_creation_progress(w, record, receipts, result):
    """Report creation receipts separately from current delivery and Pilot attachment."""
    alias = _owner(w, record["account"], record["ad_accounts"])
    candidates, seen, overlaps = [], set(), set()
    not_submitted = 0
    batch = result["batch"]
    for pair, row, job in zip(record["preview"]["pairs"], receipts, batch["jobs"]):
        if row.get("limited") is not False or row.get("request_id") != _child_request(record, pair["slot_index"]):
            continue
        if row.get("status") == "submitted" and row.get("provider_status") == "completed":
            try:
                ids = _recorded_creation(record, pair, alias)
            except gateway.Unavailable:
                continue
            family = {identity for group in ids.values() for identity in group}
            overlaps.update(seen.intersection(family))
            seen.update(family)
            candidates.append((job, ids["campaigns"][0], family))
        elif (row.get("status") in {"prepared","expired","rejected"} and row.get("submission_attempted") is False
              and "job_id" in row and row["job_id"] is None):
            job["creation_status"] = "not_submitted"
            not_submitted += 1
    created = 0
    for job, campaign_id, family in candidates:
        if family.isdisjoint(overlaps):
            job.update(creation_status="created", created_campaign_id=campaign_id)
            created += 1
    counts = {"created_campaigns":created,"not_submitted_campaigns":not_submitted}
    result.update(counts)
    batch.update(counts, confirmed=True)


def _preview(record, receipts):
    progress = _with_progress(record, receipts)
    if progress["status"] != "prepared":
        first = next((r.get("detail") for r in receipts if r.get("detail")), "")
        raise HTTPException(409, first or "Булка ещё не подтвердила все пары плана. Откройте квитанцию.")
    if record["preview"].get("spec",{}).get("start")=="tonight" and (_midnight_deadline(record["preview"],receipts) or 0)<=time.time():
        raise HTTPException(409,"Подтверждённое время старта адсетов расходится или уже прошло. Подготовьте новый план.")
    for pair, row in zip(record["preview"]["pairs"], receipts):
        budget = pair.get("adset_daily_budget") or record["preview"].get("adset_daily_budget")
        if budget and row.get("adset_daily_budget") != {**budget, "ad_account":"act_" + pair["ad_account_id"], "template_version":record["version"]}:
            raise HTTPException(409, "Булка не подтвердила исходную сумму и валюту каждой пары.")
    result = {**record["preview"], "expires_at": progress["expires_at"], "provider": "bulka", "provider_status": "prepared", "delivery_status": "PAUSED",
            "timing": [r["timing"] for r in receipts if r.get("timing")],
            "activation_status": "separate_confirmation", "request_id": record["request_id"]}
    if delivery.requested(record):
        result.update(launch_review=delivery.bind_review(record, receipts, progress["expires_at"]), activation_status="awaiting_consent")
    return result


@router.post("/launch")
async def launch(body: dict, w: Who = Depends(who)):
    consent = body.get("launch_consent")
    if "delivery_intent" in body and body["delivery_intent"] != delivery.INTENT:
        raise HTTPException(422, "Неизвестный режим запуска.")
    if "launch_consent" in body and (body.get("preview") is not False or body.get("delivery_intent") != delivery.INTENT):
        raise HTTPException(422, "Согласие на показы принимается только при подтверждении нового плана.")
    body = {k:v for k,v in body.items() if k != "launch_consent"}
    external, ads = body.get("account"), body.get("ad_accounts")
    if not isinstance(ads, list) or not all(isinstance(s, str) and s.isdigit() for s in ads):
        raise HTTPException(422, "Выберите рекламные кабинеты Булки.")
    alias = _owner(w, external, ads, write=True)
    _, ads, campaign_id, creatives = _creative_inputs(body, alias)
    _check_setup(w, body)
    request_id = body.get("request_id")
    key = _plan_key(w.user["tg_id"], request_id)
    fingerprint = shared._request_hash(body)
    existing = db.get_setting(PREFIX + key)
    if existing:
        record = _load(w, key)
        if record["fingerprint"] != fingerprint:
            raise HTTPException(409, "Параметры запроса изменились. Подготовьте новый план.")
    elif body.get("preview") is not True:
        raise HTTPException(409, "Сначала проверьте план запуска.")

    if body.get("preview") is True:
        health = None
        if not existing:
            data = Provider(w, external, ads, body)
            plan = await shared.build_plan(w, alias, ads, campaign_id, body, creatives, provider=data)
            plan["account"], plan["plan_id"] = external, key
            options = await data.options(plan["preset"])
            version, health = options["version"], options["authorization_health"]
            if body.get("delivery_intent") == delivery.INTENT:
                plan["delivery_budget"] = {k: options.get(k) for k in ("budget_type","budget_object","currency","account_currency")}
            if data.budget_override:
                plan["adset_daily_budget"]=data.budget_override
            pixel = str(body.get("pixel") or "")
            for pair in plan["pairs"]:
                pair.update(pixel=pixel, pixel_pending=False)
            for ad, details in plan["per_ad"].items():
                details.update(pixel=pixel, pixel_pending=False)
                details["spec"].update(account=external, pixel=pixel, ad_status="PAUSED")
            plan["pixels"] = dict.fromkeys(ads, pixel)
            plan["spec"].update(account=external, pixel=pixel, ad_status="PAUSED")
            with db.transaction():
                _owner(w, external, ads, write=True)
                if not db.get_setting(PREFIX + key):
                    record = {"id": key, "user_id": w.user["tg_id"], "request_id": request_id, "fingerprint": fingerprint,
                              "account": external, "ad_accounts": ads, "created_at": db.now(), "preview": plan,
                              "version": version, "confirmed": False,
                              "snapshot": {k:v for k,v in body.items() if k not in ("preview","request_id","plan_id")}}
                    db.set_setting(PREFIX + key, db.jdump(record))
            record = _load(w, key)
            if record["fingerprint"] != fingerprint:
                raise HTTPException(409, "Этот запрос уже связан с другим планом.")
        if record["confirmed"]:
            raise HTTPException(409, "План уже подтверждён. Откройте квитанцию.")
        if delivery.obsolete_budget(record):
            raise HTTPException(409, delivery.OBSOLETE_BUDGET)
        plan = record["preview"]
        async def prepare(spec):
            _owner(w, external, ads, write=True)
            return await native._prepare(spec, w, wizard=True, scoped_health=health)

        rows = []
        pairs = plan["pairs"]
        for index in range(0, len(pairs), 2):
            specs = []
            for pair in pairs[index:index + 2]:
                _owner(w, external, ads, write=True)
                with native._read_provider():
                    runtime = _runtime(plan, pair, body)
                specs.append(native.LaunchInput(
                    account=external, ad_accounts=[pair["ad_account_id"]], preset_id=plan["preset"],
                    expected_template_version=record["version"], request_id=_child_request(record, pair["slot_index"]),
                    runtime_overrides=runtime,
                ))
            if health is None and any(not native._plan_for_request(w.user["tg_id"], spec.request_id) for spec in specs):
                provider = Provider(w, external, ads)
                await provider.require_ready_cabinets()
                options = await provider.options(plan["preset"], cached_only=True)
                health = options["authorization_health"]
            # Identical requests share a provider plan. Let its first preparation finish before reusing it.
            fingerprints = {native._fingerprint(spec, wizard=True) for spec in specs}
            if len(fingerprints) == 1:
                for spec in specs:
                    rows.append(await prepare(spec))
                continue
            results = await asyncio.gather(*(prepare(spec) for spec in specs), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
                rows.append(result)
        return _preview(record, rows)

    if body.get("preview") is not False or body.get("plan_id") != key:
        raise HTTPException(409, "Подтвердите ранее проверенный план.")
    if delivery.requested(record):
        return await delivery.approve(w, record, consent)
    plan = record["preview"]
    receipts = await _receipts(w, record)
    if all(r.get("status") != "prepared" for r in receipts) and record["confirmed"]:
        record = await _attach(w, record, receipts)
        progress = _with_progress(record, receipts)
        return {"plan": plan, "batch": progress["batch"], "progress": progress}
    deadline=_with_progress(record,receipts)["expires_at"]
    if deadline <= time.time() or (plan.get("spec",{}).get("start")=="tonight" and not _midnight_deadline(plan,receipts)):
        raise HTTPException(409, "Срок плана истёк. Подготовьте новый предпросмотр.")
    if not record["confirmed"]:
        _preview(record, receipts)
    provider = Provider(w, external, ads, body)
    for i, (row, pair) in enumerate(zip(receipts, plan["pairs"])):
        if row.get("status") == "submitted" and row.get("provider_status") not in {"failed","cancelled","canceled","rejected"}:
            continue
        if row.get("status") != "prepared":
            break
        if deadline<=time.time():
            raise HTTPException(409,"Срок плана истёк. Проверьте уже отправленные пары.")
        current = await shared._campaign_access(w, campaign_id)
        if launcher.campaign_link(current) != plan["link"]:
            raise HTTPException(409, "Ссылка Keitaro изменилась. Проверьте план заново.")
        fresh = await provider.preset(plan["preset"])
        if fresh["version"] != record["version"]:
            raise HTTPException(409, "Пресет изменился после предпросмотра.")
        selected = plan.get("rule_version_id")
        if selected is not None:
            try:
                rule_presets.validate_launch(w.user["tg_id"], selected, current, alias, pair["ad_account_id"])
            except rule_presets.PolicyError as error:
                raise HTTPException(error.status, str(error)) from None
        try:
            await gateway.require_write_capability(gateway.Scope.resolve(alias, pair["ad_account_id"]))
        except gateway.Unavailable as error:
            raise HTTPException(409, str(error)) from None
        _owner(w, external, ads, write=True)
        with db.transaction():
            saved = _load(w, key)
            if deadline<=time.time():
                raise HTTPException(409,"Срок плана истёк. Проверьте уже отправленные пары.")
            if not saved["confirmed"]:
                saved["confirmed"] = True
                db.set_setting(PREFIX + key, db.jdump(saved))
                db.audit(saved["user_id"], "bulka_wizard_confirmed", {"plan_id": key})
            record = saved
        health = (await provider.options(plan["preset"]))["authorization_health"]
        receipts[i] = await native._confirm(native.ConfirmInput(plan_id=row["plan_id"]), w, wizard=True, scoped_health=health)
        if receipts[i].get("status") != "submitted":
            break
    record = await _attach(w, record, receipts)
    progress = _with_progress(record, receipts)
    return {"plan": plan, "batch": progress["batch"], "progress": progress}


@router.get("/launch-plan/{plan_id}")
@router.get("/batch/{plan_id}")
async def status(plan_id: str, w: Who = Depends(who)):
    record = _load(w, plan_id)
    return await _progress(w, record)


@router.post("/launch-plan/{plan_id}/activate")
async def activate(plan_id: str, body: dict, w: Who = Depends(who)):
    if body != {"confirm": True} or type(body.get("confirm")) is not bool:
        raise HTTPException(422, "Подтвердите включение новых объектов этого плана.")
    record = _load(w, plan_id)
    if delivery.requested(record):
        raise HTTPException(409, "Этот план использует подтверждение запуска рекламы из предпросмотра.")
    _owner(w, record["account"], record["ad_accounts"], write=True)
    view = await _progress(w, record)
    record = _load(w, plan_id)
    if record.get("activated_at"):
        return view
    if not view["can_activate"]:
        raise HTTPException(409, "Сначала дождитесь сверки всех созданных объектов.")
    await shared._campaign_access(w, int(record["preview"]["campaign"]["id"]))
    pairs = record["preview"]["pairs"]
    try:
        for pair in pairs:
            scope, ids, _ = await _created(w, record, pair, activating=bool(record.get("activation_requested")))
            if ids != record["attached"].get(str(pair["slot_index"])):
                raise gateway.Unavailable("Набор созданных объектов изменился.")
            await gateway.require_write_capability(scope)
        with db.transaction():
            saved = _load(w, plan_id)
            saved.setdefault("activation_requested", db.now())
            db.set_setting(PREFIX + plan_id, db.jdump(saved))
        for pair in pairs:
            def guard():
                _owner(w, record["account"], [pair["ad_account_id"]], write=True)
            scope, ids, tree = await _created(w, record, pair, activating=True)
            campaign = ids["campaigns"][0]
            for level in ("ads", "adsets", "campaigns"):
                key = f"wizard-activate:{plan_id}:{pair['slot_index']}:{level}"
                async def recheck_family():
                    _, current, _ = await _created(w, record, pair, activating=True)
                    if current != ids:
                        raise gateway.Unavailable("Изменился состав объектов перед включением.")
                await operations.perform(scope, key, campaign, "status", level, ids[level], {"status": "ACTIVE"}, guard,
                                         before_execute=recheck_family)
            _, _, tree = await _created(w, record, pair, activating=True)
            if any(tree[level][i]["status"] != "ACTIVE" for level, group in ids.items() for i in group):
                raise gateway.Unavailable("Булка ещё не подтвердила включение всех выбранных объектов.")
        with db.transaction():
            saved = _load(w, plan_id)
            saved["activated_at"] = db.now()
            db.set_setting(PREFIX + plan_id, db.jdump(saved))
            db.audit(saved["user_id"], "bulka_wizard_activated", {"plan_id": plan_id})
    except gateway.Unavailable as error:
        raise HTTPException(409, str(error)) from None
    return await _progress(w, saved)


@router.post("/launch-plan/{plan_id}/activation-review")
async def review_remaining_activation(plan_id: str, w: Who = Depends(who)):
    record = _load(w, plan_id)
    try:
        return await delivery.review_remaining_activation(w, record)
    except gateway.Unavailable as error:
        raise HTTPException(409, str(error)) from None


@router.post("/launch-plan/{plan_id}/activate-remaining")
async def activate_remaining(plan_id: str, body: dict, w: Who = Depends(who)):
    record = _load(w, plan_id)
    try:
        return await delivery.approve_remaining_activation(w, record, body)
    except gateway.Unavailable as error:
        raise HTTPException(409, str(error)) from None


@router.get("/launch-by-request/{request_id}")
async def recover(request_id: str, w: Who = Depends(who)):
    return await status(_plan_key(w.user["tg_id"], request_id), w)


@router.get("/batches")
async def batches(limit: int = 5, w: Who = Depends(who)):
    scope = native._scope(w)
    rows = db.q("SELECT value FROM settings WHERE key GLOB ? AND json_extract(value,'$.user_id')=? "
                "AND json_extract(value,'$.confirmed')=1 ORDER BY json_extract(value,'$.created_at') DESC LIMIT ?",
                (PREFIX + "*", scope.user_id, min(30, max(1, limit))))
    items = []
    for row in rows:
        record = db.jload(row['value'], {})
        try:
            _owner(w, record["account"], record["ad_accounts"])
        except HTTPException as error:
            if error.status_code != 403:
                raise
            continue
        result = await _progress(w, record, attach=False)
        items.append(result["batch"])
    return {"batches": items}


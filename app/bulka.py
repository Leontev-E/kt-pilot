"""Server-side client for Bulka's public API."""
from __future__ import annotations

import asyncio
import ipaddress
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Annotated, Any, Callable, Literal, TypedDict
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from . import config, writes


def api_base() -> str:
    url = (config.settings.bulka_base_url or "").strip().rstrip("/")
    return f"{url}/" if url else ""
transport: httpx.AsyncBaseTransport | None = None
_slots = asyncio.Semaphore(2)  # Bulka permits two simultaneous requests per user.
Row = dict[str, Any]
RUNTIME_LABELS = {"destination_url": "ссылка перехода", "url_tags": "метки ссылки", "page_id": "ID страницы", "media_ids": "ID файлов медиатеки",
                  "adset_count": "число адсетов в кампании", "pixel_id": "ID пикселя", "application_id": "ID приложения", "object_store_url": "ссылка на приложение",
                  "text": "текст", "headline": "заголовок", "description": "описание", "cta": "кнопка", "start": "старт", "timezone": "часовой пояс",
                  "campaign_count": "число кампаний", "ads_per_adset": "объявлений в адсете", "copies": "копии",
                  "adset_daily_budget": "разовый дневной бюджет адсета"}


RuntimeMetaId = Annotated[str, StringConstraints(pattern=r"^[0-9]{5,30}$", strict=True)]
RuntimeMediaId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$", strict=True)]
RuntimeUrl = Annotated[str, StringConstraints(min_length=1, max_length=4000, strict=True)]


class AdsetDailyBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    amount: Annotated[str, StringConstraints(pattern=r"^[0-9]{1,9}(?:\.[0-9]{1,6})?$",strict=True)]
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$",strict=True)]

    @field_validator("amount")
    @classmethod
    def positive_amount(cls, value):
        if not 0 < Decimal(value) <= Decimal("100000000"):
            raise ValueError("Invalid daily budget")
        return value


class LaunchRuntime(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    adset_count: int | None = Field(default=None, ge=1, le=20, strict=True)
    destination_url: RuntimeUrl | None = None
    url_tags: Annotated[str, StringConstraints(min_length=1,max_length=4000,strict=True)] | None = None
    page_id: RuntimeMetaId | None = None
    media_ids: list[RuntimeMediaId] | None = Field(default=None, min_length=1, max_length=50)
    pixel_id: RuntimeMetaId | None = None
    application_id: RuntimeMetaId | None = None
    object_store_url: RuntimeUrl | None = None
    text: Annotated[str, StringConstraints(max_length=10000, strict=True)] | None = None
    headline: Annotated[str, StringConstraints(max_length=1000, strict=True)] | None = None
    description: Annotated[str, StringConstraints(max_length=4000, strict=True)] | None = None
    cta: Annotated[str, StringConstraints(pattern=r"^[A-Z_]{2,64}$", strict=True)] | None = None
    start: Literal["now", "tonight"] | None = None
    timezone: Literal["Europe/Moscow"] | None = None
    adset_daily_budget: AdsetDailyBudget | None = None
    campaign_count: Literal[1] | None = None
    ads_per_adset: Literal[1] | None = None
    copies: Literal[1] | None = None

    @field_validator("destination_url", "object_store_url")
    @classmethod
    def public_https(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "#" in value or "\\" in value or any(ord(char) <= 32 or ord(char) == 127 for char in value):
            raise ValueError("invalid HTTPS link")
        try:
            url = urlsplit(value)
            host = (url.hostname or "").rstrip(".").lower()
            if (url.scheme != "https" or not host or url.username is not None or url.password is not None
                    or url.port not in (443, None)):
                raise ValueError("invalid HTTPS authority")
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                domain = host.encode("idna").decode("ascii")
                labels = domain.split(".")
                if (len(domain) > 253 or len(labels) < 2 or labels[-1] in {"localhost", "internal", "local"}
                        or re.fullmatch(r"[0-9]+|0x[0-9a-f]+", labels[-1])
                        or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
                    raise ValueError("invalid public hostname") from None
            else:
                if not address.is_global or address.is_multicast:
                    raise ValueError("invalid public address")
        except (UnicodeError, ValueError):
            raise ValueError("invalid public HTTPS link") from None
        return value

    @field_validator("media_ids")
    @classmethod
    def distinct_media(cls, value: list[str] | None) -> list[str] | None:
        if value and len(value) != len(set(value)):
            raise ValueError("duplicate media")
        return value

    @field_validator("url_tags")
    @classmethod
    def safe_tags(cls, value):
        if value is not None and (value.startswith("?") or any(ord(char)<32 or ord(char)==127 for char in value)):
            raise ValueError("invalid URL tags")
        return value


class Profile(TypedDict):
    id: str
    name: str
    full_name: str
    account_id: str
    group_id: str | None
    group_name: str
    status: str
    authorization_health: Row


class Cabinet(TypedDict):
    id: str
    account_id: str
    name: str
    currency: str | None
    timezone_name: str | None
    account_status: int | None
    status: str | None
    pixel_id: str | None
    daily_spend_limit: str | None


class Preset(TypedDict):
    id: str
    name: str
    version: int
    group_id: str | None
    group_name: str | None
    objective: str | None
    validation_status: str | None


class BulkaError(Exception):
    def __init__(self, message: str, *, status_code: int | None = None, requests_left: int | None = None,
                 retry_after: int | None = None, missing_fields=()):
        super().__init__(message)
        self.status_code = status_code
        self.requests_left = requests_left
        self.retry_after = retry_after
        self.missing_fields = tuple(key for key in RUNTIME_LABELS if key in missing_fields)


class BulkaUnknownOutcome(BulkaError):
    """The request may have been committed; use a receipt before any new submission."""
    def __init__(self, message, *, job_id=None, **context):
        super().__init__(message, **context)
        self.job_id = job_id if isinstance(job_id, str) and re.fullmatch(r"job_[A-Za-z0-9_-]{1,120}", job_id) else None


def checked_runtime(value: object) -> LaunchRuntime:
    if isinstance(value, LaunchRuntime):
        value = value.model_dump(exclude_none=True)
    if value is None:
        value = {}
    if not isinstance(value, dict) or value.keys() - RUNTIME_LABELS.keys():
        raise BulkaError("Переданы неподдерживаемые параметры запуска.", status_code=422)
    fields = {k: v for k, v in value.items() if v is not None and (v != "" or k == "adset_count") and not (k == "media_ids" and v == [])}
    try:
        return LaunchRuntime.model_validate(fields)
    except ValidationError as error:
        field = error.errors(include_input=False, include_context=False)[0]["loc"][0]
        if field in {"destination_url", "object_store_url"}:
            message = "Укажите публичную HTTPS-ссылку без логина, пароля и фрагмента."
        elif field == "adset_count":
            message = "Число адсетов в кампании должно быть целым от 1 до 20."
        elif field == "media_ids":
            message = "Укажите от одного до 50 разных ID файлов из медиатеки Булки."
        elif field == "adset_daily_budget":
            message = "Укажите положительный разовый бюджет адсета десятичной строкой и валюту кабинета."
        elif field == "url_tags":
            message = "Укажите до 4000 символов URL-меток без начального ? и управляющих символов."
        else:
            message = "ID страницы, пикселя или приложения должен содержать от 5 до 30 цифр."
        raise BulkaError(message, status_code=422) from None


def _missing_runtime(payload: object) -> tuple[str, ...]:
    issues = payload.get("field_errors") if isinstance(payload, dict) else None
    if not isinstance(issues, list):
        return ()
    allowed = {"runtime." + key: key for key in RUNTIME_LABELS}
    required = {allowed[item["field"]] for item in issues if isinstance(item, dict) and item.get("code") == "required"
                and isinstance(item.get("field"), str) and item["field"] in allowed}
    return tuple(key for key in RUNTIME_LABELS if key in required)


def enabled() -> bool:
    return bool(config.settings.bulka_api_key and api_base())


def _bad_reply(written: bool = False) -> BulkaError:
    if written:
        return BulkaUnknownOutcome("Булка не подтвердила результат записи. Сверьте квитанцию перед повтором.")
    return BulkaError("Булка вернула неполный или неожиданный ответ.")


def _text(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _bad_reply()
    return value


def _id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BulkaError("Нужен непустой идентификатор Булки.")
    return value.strip()


def _meta_id(value: object, *, cabinet: bool = False) -> str:
    value = value.removeprefix("act_") if cabinet and isinstance(value, str) else value
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,30}", value):
        raise BulkaError("Проверьте числовой идентификатор объекта Meta.")
    return value


def _left(payload: Row) -> int | None:
    value = payload.get("requestsLeft")
    return value if type(value) is int and value >= 0 else None


def _retry_after(header: str | None) -> int | None:
    if not header:
        return None
    if header.isascii() and header.isdecimal() and len(header) <= 10:
        return int(header)
    try:
        instant = parsedate_to_datetime(header)
        return max(0, ceil((instant - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


async def _request(endpoint: str, *, params: Row | None = None, body: Row | None = None,
                   before_send: Callable[[], None] | None = None) -> Row:
    if not enabled():
        raise BulkaError("Булка не подключена в настройках команды.")
    written = body is not None
    headers = {"X-API-Key": config.settings.bulka_api_key, "User-Agent": "kt-pilot/1.0"}
    async with _slots, httpx.AsyncClient(transport=transport, headers=headers, trust_env=False,
                                          follow_redirects=False, timeout=httpx.Timeout(120, connect=8)) as client:
        if written and not writes.allowed():
            raise BulkaError(writes.MESSAGE)
        if before_send is not None:
            before_send()
        try:
            response = await client.request("POST" if written else "GET", api_base() + endpoint, params=params, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise BulkaError("Не удалось подключиться к Булке.") from None
        except httpx.HTTPError:
            if written:
                raise _bad_reply(written=True) from None
            raise BulkaError("Не удалось получить ответ Булки.") from None

    try:
        payload = response.json()
    except (ValueError, UnicodeError):
        payload = None
    status = response.status_code
    if not 200 <= status < 300:
        quota = _left(payload) if isinstance(payload, dict) else None
        retry = _retry_after(response.headers.get("Retry-After"))
        explicit_unknown = isinstance(payload, dict) and payload.get("unknown_outcome") is True
        if (endpoint == "set-status" and status == 502 and isinstance(payload, dict)
                and payload.get("type") == "actions" and payload.get("status") == "failed"
                and payload.get("success") is False and payload.get("unknown_outcome") is False
                and payload.get("results") == [] and payload.get("readback_status") == "unconfirmed" and "readback" not in payload
                and isinstance(payload.get("job_id"), str) and re.fullmatch(r"job_[A-Za-z0-9_-]{1,120}", payload["job_id"])):
            raise BulkaError(f"Булка отклонила изменение статуса. Задание {payload['job_id']}.",
                             status_code=status, requests_left=quota)
        if written and (explicit_unknown or status >= 500 or status == 408 or 300 <= status < 400):
            raise BulkaUnknownOutcome(f"Булка ответила HTTP {status}. Результат записи требует сверки.",
                                      status_code=status, requests_left=quota, retry_after=retry,
                                      job_id=payload.get("job_id") if isinstance(payload, dict) else None)
        reason = {400: "Проверьте параметры запроса", 401: "Проверьте ключ API команды",
                  402: "Проверьте доступ команды к тарифу", 403: "Недостаточно прав на эту операцию",
                  404: "Ресурс не найден или недоступен", 409: "Состояние изменилось, сверьте план и квитанцию",
                  422: "Булка отклонила параметры", 429: "Достигнут лимит запросов Булки"}.get(status)
        message = f"Булка ответила HTTP {status}." + (f" {reason}." if reason else "")
        if retry is not None:
            message += f" Повтор доступен через {retry} с."
        missing = _missing_runtime(payload) if endpoint == "launch" and body and "preset_id" in body and status == 422 else ()
        raise BulkaError(message, status_code=status, requests_left=quota, retry_after=retry, missing_fields=missing)
    if not isinstance(payload, dict):
        raise _bad_reply(written)
    if endpoint == "set-status" and written:
        # A plain acknowledgement and a scoped readback carry different evidence.
        return payload
    # A queued or failed job has success=false and its own receipt. Keep it for reconciliation.
    if payload.get("success") is False and not (payload.get("job_id") and payload.get("status")):
        if written and payload.get("unknown_outcome") is True:
            raise _bad_reply(written=True)
        if endpoint == "launch" and payload.get("valid") is False:
            missing = _missing_runtime(payload)
            message = ("Для запуска нужны " + ", ".join(RUNTIME_LABELS[k] for k in missing) + "." if missing
                       else "Булка отклонила план. Проверьте конфигурацию пресета и выбранные кабинеты.")
            raise BulkaError(message, status_code=422, requests_left=_left(payload), missing_fields=missing)
        raise BulkaError("Булка отклонила запрос.", status_code=502, requests_left=_left(payload))
    return payload


def _rows(payload: Row, field: str) -> list[Row]:
    rows = payload.get(field)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise _bad_reply()
    return rows


def _pick(row: Row, fields: tuple[str, ...]) -> Row:
    picked = {key: row[key] for key in fields if key in row}
    if any(isinstance(value, (dict, list)) for value in picked.values()):
        raise _bad_reply()
    return picked


def authorization_health(value) -> Row:
    unknown = {"state": "unknown", "checked_at": None}
    if not isinstance(value, dict) or value.get("state") not in ("unknown", "verified", "needs_authorization"):
        return unknown
    stamp = value.get("checked_at")
    if stamp is not None:
        if not isinstance(stamp, str):
            return unknown
        instant = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)(?:Z|\+0000|\+00:00)", stamp)
        if not instant:
            return unknown
        try:
            datetime.fromisoformat(instant[1])
        except ValueError:
            return unknown
    return {"state": value["state"], "checked_at": stamp}


def latest_authorization_health(*observations) -> Row:
    def order(row):
        stamp = row["checked_at"]
        moment = datetime.fromisoformat(re.sub(r"(?:Z|\+0000|\+00:00)$", "", stamp)) if stamp else datetime.min
        # A rejection wins a tie. Only a later successful check clears it.
        return row["state"] != "unknown", moment, row["state"] == "needs_authorization"

    return max((authorization_health(value) for value in observations),
               key=order, default=authorization_health(None))


async def accounts() -> list[Profile]:
    payload = await _request("get-accounts")
    profiles = []
    for key, row in payload.items():
        if key in ("success", "requestsLeft"):
            continue
        if not key.isascii() or not key.isdecimal() or not isinstance(row, dict):
            raise _bad_reply()
        profiles.append(Profile(id=_id(row.get("id")), name=_text(row.get("name")) or "",
                                full_name=_text(row.get("full_name")) or "", account_id=_text(row.get("account_id")) or "",
                                group_id=_text(row.get("group_id")), group_name=_text(row.get("group_name")) or "",
                                status=_id(row.get("status")),authorization_health=authorization_health(row.get("authorization_health"))))
    if not profiles and _left(payload) is None:
        raise _bad_reply()
    return profiles


async def ad_accounts(account: str) -> list[Cabinet]:
    payload = await _request("get-adaccounts", params={"account": _id(account)})
    cabinets = []
    for row in _rows(payload, "data"):
        cabinet_id = _meta_id(row.get("account_id"))
        if _meta_id(row.get("id"), cabinet=True) != cabinet_id:
            raise _bad_reply()
        status = row.get("account_status")
        if status is not None and type(status) is not int:
            raise _bad_reply()
        dsl = row.get("adtrust_dsl")
        daily = str(dsl) if type(dsl) in (str,int,float) and re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,8})?", str(dsl)) else None
        cabinets.append(Cabinet(id=row["id"], account_id=cabinet_id, name=_text(row.get("name")) or "",
                                currency=_text(row.get("currency")), timezone_name=_text(row.get("timezone_name")),
                                account_status=status, status=_text(row.get("status")), pixel_id=_text(row.get("pixel_id")), daily_spend_limit=daily))
    return cabinets


async def presets() -> list[Preset]:
    payload = await _request("get-presets")
    available = []
    for row in _rows(payload, "items"):
        version = row.get("version")
        if type(version) is not int or version < 1:
            raise _bad_reply()
        available.append(Preset(id=_id(row.get("id")), name=_text(row.get("name")) or "", version=version,
                                group_id=_text(row.get("group_id")), group_name=_text(row.get("group_name")),
                                objective=_text(row.get("objective")), validation_status=_text(row.get("validation_status"))))
    return available


def _day(value: date | str) -> str:
    raw = value.isoformat() if isinstance(value, date) else value
    try:
        if date.fromisoformat(raw).isoformat() == raw:
            return raw
    except (TypeError, ValueError):
        pass
    raise BulkaError("Укажите дату в формате ГГГГ-ММ-ДД.")


def _metric(value: object, *, whole: bool = False) -> bool:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return False
    return amount.is_finite() and 0 <= amount < 2**53 and (not whole or amount == amount.to_integral_value())


def _insights(ad: Row, first: str, last: str) -> list[Row]:
    source = ad.get("insights")
    if not isinstance(source, dict):
        raise _bad_reply()
    daily = []
    seen = set()
    for row in _rows(source, "data"):
        day = _day(row.get("date_start"))
        if day in seen or day != row.get("date_stop") or not first <= day <= last:
            raise _bad_reply()
        seen.add(day)
        if not all(_metric(row.get(key), whole=key != "spend") for key in ("spend", "clicks", "impressions")):
            raise _bad_reply()
        values = _pick(row, ("date_start", "date_stop", "spend", "clicks", "impressions"))
        actions = []
        for action in _rows(row, "actions"):
            if not isinstance(action.get("action_type"), str) or not _metric(action.get("value")):
                raise _bad_reply()
            actions.append(_pick(action, ("action_type", "value")))
        values["actions"] = actions
        daily.append(values)
    return daily


async def statistics(account: str, first: date | str, last: date | str) -> Row:
    first, last = _day(first), _day(last)
    if first > last:
        raise BulkaError("Начало периода позже его окончания.")
    if (date.fromisoformat(last) - date.fromisoformat(first)).days >= 31:
        raise BulkaError("Булка выдаёт дневную статистику за период до 31 дня.")
    payload = await _request("get-statistics", params={"account": _id(account), "dates": f"{first} - {last}",
                                                       "mode": "ads", "status": "all", "byDay": "1"})
    cabinets, seen_ads, seen_cabinets = [], set(), set()
    for row in _rows(payload, "data"):
        cabinet_id = _meta_id(row.get("account_id"))
        currency = row.get("currency")
        if (_meta_id(row.get("id"), cabinet=True) != cabinet_id or cabinet_id in seen_cabinets
                or not isinstance(currency, str) or len(currency) != 3 or not currency.isascii() or not currency.isalpha()
                or not isinstance(row.get("ads"), dict)):
            raise _bad_reply()
        seen_cabinets.add(cabinet_id)
        cabinet = _pick(row, ("id", "account_id", "currency", "name", "timezone_name"))
        ads = []
        for raw in _rows(row["ads"], "data"):
            ad_id = _meta_id(raw.get("id"))
            if ad_id in seen_ads:
                raise _bad_reply()
            seen_ads.add(ad_id)
            ad = _pick(raw, ("id", "name", "status", "effective_status"))
            for parent in ("campaign", "adset"):
                if parent in raw:
                    if not isinstance(raw[parent], dict):
                        raise _bad_reply()
                    ad[parent] = _pick(raw[parent], ("id", "name", "status", "effective_status"))
            ad["insights"] = {"data": _insights(raw, first, last)}
            ads.append(ad)
        cabinet["ads"] = {"data": ads}
        cabinets.append(cabinet)
    return {"data": cabinets, "requestsLeft": _left(payload)}


async def set_status(account: str, object_id: str, action: Literal["start", "stop"], *,
                     level: str | None = None, ad_account: str | None = None) -> Row:
    if action not in ("start", "stop"):
        raise BulkaError("Выберите запуск или остановку рекламного объекта.")
    data = await _request("set-status", body={"account": _id(account), "id": _meta_id(object_id),
                                             "action": action, "confirm": 1})
    if data.get("success") is True and data.keys() == {"success", "requestsLeft"} and _left(data) is not None:
        return {"success": True, "outcome": "accepted", "requestsLeft": _left(data)}
    if (data.get("success") is False and data.keys() <= {"success", "requestsLeft", "message"}
            and ("requestsLeft" not in data or _left(data) is not None)
            and ("message" not in data or isinstance(data["message"], str))):
        raise BulkaError("Булка отклонила команду изменения статуса.", status_code=502, requests_left=_left(data))
    receipt = data.get("readback")
    desired = "ACTIVE" if action == "start" else "PAUSED"
    expected_level = {"ad": "ads", "adset": "adsets", "campaign": "campaigns"}.get(level)
    if (data.get("success") is not True or data.get("unknown_outcome") is not False
            or data.get("readback_status") != "verified" or not isinstance(receipt, dict)
            or not isinstance(data.get("job_id"), str) or not re.fullmatch(r"job_[A-Za-z0-9_-]{1,120}", data["job_id"])
            or receipt.get("id") != str(object_id) or receipt.get("connection_id") != str(account)
            or receipt.get("level") not in ("ads", "adsets", "campaigns")
            or (level is not None and receipt.get("level") != expected_level)
            or not re.fullmatch(r"act_[0-9]{1,30}", str(receipt.get("account_id") or ""))
            or (ad_account is not None and receipt.get("account_id") != "act_" + str(ad_account).removeprefix("act_"))
            or receipt.get("status") != desired):
        raise BulkaUnknownOutcome("Булка не подтвердила состояние выбранного объекта. Требуется сверка.",
                                  job_id=data.get("job_id"))
    effective = receipt.get("effective_status")
    known = ("ACTIVE", "PAUSED", "ARCHIVED", "DELETED", "ADSET_PAUSED", "CAMPAIGN_PAUSED", "DISAPPROVED", "WITH_ISSUES",
             "PENDING_REVIEW", "PREAPPROVED", "PENDING_BILLING_INFO", "IN_PROCESS", "PENDING_PROCESSING")
    return {"success": True, "job_id": data["job_id"], "configured_status": desired,
            "effective_status": effective if effective in known else None, "requestsLeft": _left(data)}


def midnight_start(timing):
    if (not isinstance(timing,dict) or timing.get("start")!="tonight" or timing.get("timezone")!="Europe/Moscow"
            or timing.get("creation")!="immediate_paused" or "dispatch_at" not in timing or timing["dispatch_at"] is not None
            or not isinstance(timing.get("start_time"),str)):
        return None
    match=re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)(?:Z|\+0000|\+00:00)",timing["start_time"])
    if not match:
        return None
    try:
        instant=datetime.fromisoformat(match[1]+"+00:00")
    except ValueError:
        return None
    if instant.utcoffset()!=timedelta(0):
        return None
    local=instant.astimezone(ZoneInfo("Europe/Moscow"))
    return instant if not (local.hour or local.minute or local.second or local.microsecond) else None


async def prepare_launch(account: str, ad_accounts: list[str], preset_id: str, *,
                         expected_template_version: int | None = None, runtime_overrides: LaunchRuntime | Row | None = None,
                         before_send: Callable[[], None] | None = None) -> Row:
    if not isinstance(ad_accounts, list) or not 1 <= len(ad_accounts) <= 20:
        raise BulkaError("Выберите от одного до двадцати кабинетов для запуска.")
    targets = ["act_" + _meta_id(cabinet, cabinet=True) for cabinet in ad_accounts]
    if any(len(cabinet.removeprefix("act_")) < 5 for cabinet in targets):
        raise BulkaError("Проверьте номера кабинетов для запуска.")
    if len(set(targets)) != len(targets):
        raise BulkaError("Один кабинет указан несколько раз.")
    runtime = checked_runtime(runtime_overrides).model_dump(exclude_none=True)
    if runtime.get("adset_daily_budget") and (len(targets)!=1 or type(expected_template_version) is not int or expected_template_version<1):
        raise BulkaError("Для разового бюджета нужны один кабинет и точная версия пресета.",status_code=422)
    if runtime.get("start")=="tonight" and runtime.get("timezone")!="Europe/Moscow":
        raise BulkaError("Для старта в 00:00 укажите московский часовой пояс.",status_code=422)
    body = {"preset_id": _id(preset_id), "confirm": 1, "runtime_overrides": {
        "connection_id": _id(account), "account_ids": targets, "status": "PAUSED", **runtime}}
    if expected_template_version is not None:
        if type(expected_template_version) is not int or expected_template_version < 1:
            raise BulkaError("Проверьте версию пресета.")
        body["expected_template_version"] = expected_template_version
    data = await _request("launch", body=body, before_send=before_send)
    if (data.get("success") is not True or data.get("status") != "planned" or data.get("valid") is not True
            or data.get("would_execute") is not False or data.get("delivery_status") != "PAUSED"
            or not isinstance(data.get("plan_id"), str) or not data["plan_id"].strip()
            or not isinstance(data.get("request_hash"), str) or not re.fullmatch(r"[a-f0-9]{64}", data["request_hash"])
            or type(data.get("total")) is not int or data["total"] < 1):
        raise _bad_reply(written=True)
    plan = _pick(data, ("success", "status", "plan_id", "request_hash", "valid", "would_execute", "delivery_status", "total", "expires_at"))
    if runtime.get("start")=="tonight":
        instant=midnight_start(data.get("timing"))
        today=datetime.now(ZoneInfo("Europe/Moscow")).date()
        if not instant or instant.astimezone(ZoneInfo("Europe/Moscow")).date()!=today+timedelta(days=1):
            raise BulkaUnknownOutcome("Булка не подтвердила ближайшую полночь для адсета и немедленное создание на паузе.")
    if runtime.get("adset_daily_budget"):
        expected={**runtime["adset_daily_budget"],"ad_account":targets[0],"template_version":expected_template_version}
        actual=data.get("adset_daily_budget")
        if not isinstance(actual,dict) or type(actual.get("template_version")) is not int or any(actual.get(k)!=v for k,v in expected.items()):
            raise BulkaUnknownOutcome("Булка не подтвердила разовую сумму, валюту, кабинет и версию пресета.")
        plan["adset_daily_budget"]=expected
    if "timing" in data:
        timing = data["timing"]
        if not isinstance(timing, dict):
            raise _bad_reply(written=True)
        if runtime.get("start") and (timing.get("start") != runtime["start"]
                                     or timing.get("timezone") != runtime.get("timezone")):
            raise BulkaUnknownOutcome("Булка вернула другое время старта в квитанции плана.")
        if runtime.get("start")=="now" and (timing.get("creation") not in (None,"immediate_paused") or timing.get("dispatch_at") is not None):
            raise BulkaUnknownOutcome("Булка не подтвердила немедленное создание объектов на паузе.")
        plan["timing"] = _pick(timing, ("start", "timezone", "start_time", "creation", "dispatch_at"))
    plan["requestsLeft"] = _left(data)
    return plan


def _receipt(data: Row, *, job_id: str | None = None, plan_id: str | None = None, written: bool = False) -> Row:
    if (not isinstance(data.get("job_id"), str) or not data["job_id"].strip()
            or (job_id and data["job_id"] != job_id) or (plan_id and data.get("plan_id") != plan_id)
            or not isinstance(data.get("status"), str) or not data["status"].strip()
            or type(data.get("success")) is not bool):
        raise _bad_reply(written)
    try:
        result = _pick(data, ("success", "status", "type", "plan_id", "job_id", "delivery_status", "unknown_outcome",
                              "progress", "total", "readback_status"))
        if result.get("unknown_outcome") is True and result["success"]:
            raise _bad_reply()
        if data.get("type") == "launch":
            if data.get("delivery_status") != "PAUSED" or type(data.get("unknown_outcome")) is not bool:
                raise _bad_reply()
            result["created_objects"] = [_pick(item, ("id", "level", "status")) for item in _rows(data, "created_objects")]
        result["results"] = [_pick(item, ("object_id", "action", "created_object_id", "copy_index", "budget", "budget_field", "readback_status",
                                          "status", "level")) for item in _rows(data, "results")]
    except BulkaError:
        raise _bad_reply(written) from None
    result["requestsLeft"] = _left(data)
    return result


async def submit_launch(plan_id: str, expected_request_hash: str, *, before_send: Callable[[], None] | None = None) -> Row:
    plan_id = _id(plan_id)
    if not isinstance(expected_request_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_request_hash):
        raise BulkaError("Для подтверждения нужен хеш подготовленного плана Булки.")
    data = await _request("launch", body={"plan_id": plan_id, "expected_request_hash": expected_request_hash, "confirm": 1},
                          before_send=before_send)
    if data.get("type") != "launch":
        raise _bad_reply(written=True)
    return _receipt(data, plan_id=plan_id, written=True)


async def get_launch(*, job_id: str | None = None, plan_id: str | None = None) -> Row | None:
    if not job_id and not plan_id:
        raise BulkaError("Укажите задание или план Булки.")
    if plan_id is not None:
        plan_id = _id(plan_id)
    if job_id is None:
        plan = await _request("get-launches", params={"plan_id": plan_id})
        if (plan.get("plan_id") != plan_id or plan.get("delivery_status") != "PAUSED" or "job_id" not in plan
                or not isinstance(plan.get("request_hash"), str) or not re.fullmatch(r"[a-f0-9]{64}", plan["request_hash"])):
            raise _bad_reply()
        if plan["job_id"] is None and plan.get("job") is None:
            return None
        job_id = _id(plan["job_id"])
        nested = plan.get("job")
        if not isinstance(nested, dict) or nested.get("job_id") != job_id or nested.get("plan_id") != plan_id:
            raise _bad_reply()
        if "unknown_outcome" in nested:
            result = _receipt(nested, job_id=job_id, plan_id=plan_id)
            result["requestsLeft"] = _left(plan)
            return result
        # Cabinet-scoped plan receipts omit the outcome; get the authoritative job from the same API.
    job_id = _id(job_id)
    data = await _request("get-launches", params={"job_id": job_id})
    return _receipt(data, job_id=job_id, plan_id=plan_id)


def _action_receipt(data: Row, object_id: str, action: str) -> Row:
    result = _receipt(data, written=True)
    rows = result["results"]
    if (result.get("type", "actions") != "actions"
            or any(row.get("object_id") != object_id or row.get("action") != action for row in rows)
            or (result["success"] and (not rows or any(row.get("readback_status") != "verified" for row in rows)))):
        raise _bad_reply(written=True)
    return result


async def set_budget(account: str, object_id: str, budget: str | float | int | Decimal, *,
                     level: Literal["campaign", "adset"], ad_account: str | None = None,
                     expected_budget_field: Literal["daily_budget", "lifetime_budget"] | None = None) -> Row:
    amount = str(budget)
    if not re.fullmatch(r"[0-9]{1,15}(?:\.[0-9]{1,6})?", amount) or Decimal(amount) <= 0:
        raise BulkaError("Укажите положительный бюджет в валюте кабинета.")
    if level not in ("campaign", "adset") or expected_budget_field not in (None, "daily_budget", "lifetime_budget"):
        raise BulkaError("Проверьте уровень объекта и тип бюджета.")
    object_id = _meta_id(object_id)
    body = {"account": _id(account), "id": object_id, "level": level, "budget": amount, "confirm": 1}
    if ad_account is not None:
        body["ad_account"] = "act_" + _meta_id(ad_account, cabinet=True)
    if expected_budget_field is not None:
        body["expected_budget_field"] = expected_budget_field
    receipt = _action_receipt(await _request("set-budget", body=body), object_id, "budget")
    if receipt["success"]:
        if len(receipt["results"]) != 1:
            raise _bad_reply(written=True)
        row = receipt["results"][0]
        if ((expected_budget_field and row.get("budget_field") != expected_budget_field)
                or ("budget" in row and (not _metric(row["budget"]) or Decimal(str(row["budget"])) != Decimal(amount)))):
            raise _bad_reply(written=True)
    return receipt


async def duplicate(account: str, object_id: str, *, level: Literal["campaign", "adset", "ad"], copies: int = 1,
                    ad_account: str | None = None, name: str | None = None, target_campaign_id: str | None = None,
                    target_adset_id: str | None = None) -> Row:
    if level not in ("campaign", "adset", "ad") or type(copies) is not int or not 1 <= copies <= 20:
        raise BulkaError("Проверьте уровень объекта и количество копий от 1 до 20.")
    if (target_campaign_id is not None and level != "adset") or (target_adset_id is not None and level != "ad"):
        raise BulkaError("Для адсета укажите целевую кампанию, для объявления укажите целевой адсет.")
    object_id = _meta_id(object_id)
    body = {"account": _id(account), "id": object_id, "level": level, "copies": copies, "confirm": 1}
    if ad_account is not None:
        body["ad_account"] = "act_" + _meta_id(ad_account, cabinet=True)
    if name is not None:
        body["name"] = _id(name)
    if target_campaign_id is not None:
        body["target_campaign_id"] = _meta_id(target_campaign_id)
    if target_adset_id is not None:
        body["target_adset_id"] = _meta_id(target_adset_id)
    receipt = _action_receipt(await _request("duplicate", body=body), object_id, "duplicate")
    if receipt["success"]:
        created = [row.get("created_object_id") for row in receipt["results"]]
        if (len(created) != copies or len(set(created)) != copies
                or not all(isinstance(item, str) and re.fullmatch(r"[0-9]{1,30}", item) for item in created)):
            raise _bad_reply(written=True)
    return receipt

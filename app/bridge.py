"""KT Pilot's side of the FBTool bridge - the browser on the server that does what FBTool's API cannot.

The bridge holds the FBTool session and performs the launch, the copies, the budgets and the status changes. It
is reachable only over the Docker network, behind a shared secret, and it refuses to write anything while its own
`DRY_RUN` is on. Everything here is a thin call: the decisions live in `launcher.py` and in the rules.
"""
from __future__ import annotations

import asyncio
from decimal import Decimal

import httpx

from . import config, providers, writes

transport: httpx.AsyncBaseTransport | None = None     # tests inject a MockTransport
_client: httpx.AsyncClient | None = None


class BridgeError(Exception):
    pass


class NeedSession(BridgeError):
    """The FBTool session expired: a person has to sign in again (there is a captcha)."""


class UncertainLaunch(BridgeError):
    """The bridge cannot attest whether the remote write took effect."""


class WriteBlocked(BridgeError):
    """The local write switch blocked the request before it was sent."""


LAUNCH_REQUEST_SECONDS = 600
PIXEL_REQUEST_SECONDS = 120
UPLOAD_INFO_REQUEST_SECONDS = 45
DAILY_LIMIT_REQUEST_SECONDS = 30


def enabled() -> bool:
    return bool(config.settings.bridge_url and config.settings.bridge_secret)


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=config.settings.bridge_url.rstrip("/") + "/",
            timeout=httpx.Timeout(900.0, connect=5.0), transport=transport,
            # under uvicorn's 5 s keep-alive, so an idle connection is dropped here before the bridge closes it
            limits=httpx.Limits(keepalive_expiry=2.0),
            headers={"X-Internal-Secret": config.settings.bridge_secret, "User-Agent": "kt-pilot/1.0"})
    return _client


async def reset_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


DROPPED = (httpx.ReadError, httpx.RemoteProtocolError, httpx.ConnectError)


async def call(method: str, path: str, *, json=None, files=None, params=None):
    profile = (params or {}).get("account") or (json or {}).get("account")
    if profile and providers.bulka_external_id(str(profile)):
        raise BridgeError("Для этого профиля выбран сервис Булка. Откройте его в Булке")
    if not enabled():
        raise BridgeError("FBTool-мост не подключён")
    # Grant updates narrow access and media uploads store files; neither changes ads.
    if method.upper() not in ("GET", "HEAD", "OPTIONS") and path.strip("/").split("/", 1)[0] not in ("granted", "media"):
        try:
            writes.require_enabled()
        except writes.WriteDisabled as e:
            raise WriteBlocked(str(e)) from None
    launch_write = method == "POST" and path in ("/launch", "/pixel")
    deadline = None
    if launch_write:
        deadline = LAUNCH_REQUEST_SECONDS if path == "/launch" else PIXEL_REQUEST_SECONDS
    elif method == "GET" and path.startswith("/upload/"):
        deadline = UPLOAD_INFO_REQUEST_SECONDS
    transport_error = UncertainLaunch if launch_write else BridgeError
    try:
        async with asyncio.timeout(deadline):
            for attempt in (1, 2):
                try:
                    r = await client().request(method, path.lstrip("/"), json=json, files=files, params=params)
                    break
                except DROPPED:
                    # A dropped keep-alive is safe to retry on a read, never on a write.
                    if method != "GET" or attempt == 2:
                        raise
    except (TimeoutError, httpx.TimeoutException):
        raise transport_error("Истекло время ожидания ответа FBTool") from None
    except httpx.HTTPError as e:
        raise transport_error(f"FBTool-мост недоступен: {type(e).__name__}") from None
    if r.status_code == 409:
        raise NeedSession(_detail(r) or "Сессия FBTool истекла")
    if not r.is_success:
        detail = _detail(r)
        # The bridge uses 400 for both wizard validation and lost post-submit evidence.
        refused = r.status_code in (401, 403, 404, 405, 422) or detail.startswith("FBTool не принял залив:")
        error = UncertainLaunch if launch_write and not refused else BridgeError
        raise error(detail or f"FBTool-мост ответил {r.status_code}")
    try:
        data = r.json() if r.content else None
    except ValueError:
        error = UncertainLaunch if launch_write else BridgeError
        raise error("FBTool вернул некорректный ответ") from None
    if launch_write and not isinstance(data, dict):
        raise UncertainLaunch("FBTool не подтвердил результат операции")
    return data


def _detail(r: httpx.Response) -> str:
    try:
        data = r.json()
        return str(data.get("detail") or "")[:300] if isinstance(data, dict) else ""
    except ValueError:
        return r.text[:300]


# ---------------------------------------------------------------- reading

async def state() -> dict:
    return await call("GET", "/state")


async def accounts(everything: bool = False) -> list[dict]:
    """FBTool accounts writes may reach; with `everything`, all of the session's, each marked `allowed`."""
    rows = (await call("GET", "/accounts", params={"all": "true"} if everything else None)).get("accounts", [])
    return providers.fbtool_accounts(rows)


async def set_granted(accounts: list[str], caller: str = "") -> dict:
    """The accounts opened to writes on top of the bridge's ALLOWED_ACCOUNTS (cabinets someone took)."""
    return await call("POST", "/granted", json={"accounts": sorted({str(a) for a in accounts}), "caller": caller})


async def ad_accounts(account: str) -> list[dict]:
    return (await call("GET", "/ad-accounts", params={"account": account})).get("ad_accounts", [])


async def get_ad_account_limits(account: str, refresh: bool = False) -> dict:
    def failure(message: str, status_code: int | None = None, *, need_session: bool = False) -> dict:
        return {"account": account, "synced_at": None, "stale": True, "items": [],
                "error": message, "status_code": status_code, "need_session": need_session}

    if not enabled():
        return failure("FBTool-мост не подключён")
    try:
        # Do not retry: the bridge may already have refreshed this profile before the connection dropped.
        async with asyncio.timeout(DAILY_LIMIT_REQUEST_SECONDS):
            response = await client().get("ad-accounts/limits", params={"account": account, "refresh": refresh})
    except (TimeoutError, httpx.TimeoutException):
        return failure("FBTool не ответил вовремя")
    except httpx.HTTPError:
        return failure("FBTool-мост недоступен")
    status = response.status_code
    if status == 409:
        return failure("Обновите авторизацию в FBTool", status, need_session=True)
    if not response.is_success:
        return failure(f"FBTool-мост не обновил лимиты: HTTP {status}", status)
    try:
        data = response.json(parse_float=Decimal)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return failure("FBTool вернул некорректные данные о лимитах", status)
    return data


async def pages(account: str, preset: str, ad_accounts: list[str]) -> dict:
    """Existing fan pages offered by the wizard, scoped to the selected cabinets."""
    return await call("GET", "/pages", params={"account": account, "preset": preset,
                                                "ad_accounts": ",".join(ad_accounts)})


async def stats(account: str, dates: str = "", ad_account: str = "all", level: str = "ad", *, strict: bool = False) -> dict:
    params = {"account": account, "dates": dates, "ad_account": ad_account, "level": level}
    if strict:
        params["strict"] = "true"
    return await call("GET", "/stats", params=params)


async def ad_info(account: str, ad_id: str) -> dict:
    """Canonical creative fields, including URL tags absent from FBTool's statistics cache."""
    return await call("GET", f"/ad-info/{ad_id}", params={"account": account})


async def live(account: str, ad_account: str) -> dict:
    """Statuses as Facebook has them right now - the statistics are a cache that lags by tens of minutes."""
    return await call("GET", "/live", params={"account": account, "ad_account": ad_account})


async def upload_info(upload_id: str) -> dict:
    return await call("GET", f"/upload/{upload_id}")


async def journal(limit: int = 50, op: str = "") -> list[dict]:
    return (await call("GET", "/journal", params={"limit": limit, "op": op})).get("actions", [])


async def presets(*, fresh: bool = False) -> list[dict]:
    kwargs = {'params': {'fresh': 'true'}} if fresh else {}
    return (await call("GET", "/presets", **kwargs)).get("presets", [])


# ---------------------------------------------------------------- writing

async def ensure_pixel(account: str, ad_account: str, caller: str = "") -> dict:
    return await call("POST", "/pixel", json={"account": account, "ad_account": ad_account, "caller": caller})


async def ensure_preset(spec: dict) -> dict:
    return await call("POST", "/presets", json=spec)


async def add_media(files: list[tuple[str, bytes, str]]) -> list[dict]:
    """Creatives are stored on the bridge first and named by path when launching."""
    payload = [("files", (name, data, content_type)) for name, data, content_type in files]
    return (await call("POST", "/media", files=payload)).get("files", [])


async def launch(spec: dict) -> dict:
    result = await call("POST", "/launch", json=spec)
    if result.get("dry_run") is not True and not str(result.get("upload_id") or "").isdigit():
        raise UncertainLaunch("FBTool не вернул номер залива")
    return result


async def set_status(account: str, ids: list[str], action: str, caller: str = "") -> dict:
    return await call("POST", "/status", json={"account": account, "ids": ids, "action": action, "caller": caller})


async def copy_adset(account: str, adset_id: str, count: int = 1, caller: str = "") -> dict:
    return await call("POST", "/copy", json={"account": account, "adset_id": adset_id, "count": count,
                                             "caller": caller})


async def set_budget(account: str, ad_account: str, ids: list[str], action: str, param: float,
                     caller: str = "") -> dict:
    return await call("POST", "/budget", json={"account": account, "ad_account": ad_account, "ids": ids,
                                               "action": action, "param": param, "caller": caller})


async def delete_objects(account: str, ids: list[str], caller: str = "") -> dict:
    return await call("POST", "/delete", json={"account": account, "ids": ids, "caller": caller})


async def edit_ad(account: str, ids: list[str], url_tags: str = "", url: str = "", name: str = "",
                  caller: str = "") -> dict:
    return await call("POST", "/edit-ad", json={"account": account, "ids": ids, "url_tags": url_tags,
                                                "url": url, "name": name, "caller": caller})

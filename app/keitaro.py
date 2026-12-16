"""Keitaro Admin API client with short-lived caching. Writes go only through actions.py."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlsplit

import httpx

from . import config, writes
from . import semantics as sem


class KeitaroError(Exception):
    pass


_client: httpx.AsyncClient | None = None
_cache: dict[str, tuple[float, object]] = {}
_locks: dict[str, asyncio.Lock] = {}
transport: httpx.AsyncBaseTransport | None = None   # tests inject a MockTransport


def enabled() -> bool:
    url = (config.settings.keitaro_url or "").strip()
    return url.startswith(("http://", "https://")) and bool((config.settings.keitaro_key or "").strip())


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        s = config.settings
        base = (s.keitaro_url or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise KeitaroError("Трекер не настроен (задайте KEITARO_URL)")
        _client = httpx.AsyncClient(
            base_url=f"{base}/admin_api/v1", timeout=httpx.Timeout(60.0, connect=10.0),
            verify=s.keitaro_verify_tls, transport=transport,
            headers={"Api-Key": s.keitaro_key, "Content-Type": "application/json", "User-Agent": "kt-pilot/1.0"})
    return _client


async def reset_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None
    _cache.clear()
    _locks.clear()


close = reset_client


async def call(method: str, path: str, body=None, *, retries: int = 2):
    method = method.upper()
    readonly = method in ("GET", "HEAD", "OPTIONS") or (
        method == "POST" and urlsplit(path).path.rstrip("/") in
        ("/report/build", "/conversions/log", "/clicks/log"))
    last = None
    for attempt in range(retries + 1):
        # Recheck on every attempt: an owner can disable writes during a retry delay.
        if not readonly:
            try:
                writes.require_enabled()
            except writes.WriteDisabled as e:
                raise KeitaroError(str(e)) from None
        try:
            r = await client().request(method, path, json=body)
        except httpx.HTTPError as e:
            last = KeitaroError(f"Keitaro недоступен: {type(e).__name__}")
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code >= 500 and attempt < retries:
            last = KeitaroError(f"Keitaro ответил {r.status_code}")
            await asyncio.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code >= 400:
            raise KeitaroError(f"Keitaro {r.status_code}: {r.text[:300]}")
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text
    raise last or KeitaroError("Keitaro недоступен")


async def cached(key: str, ttl: float, fn):
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        val = await fn()
        _cache[key] = (time.monotonic() + ttl, val)
        return val


def invalidate(prefix: str = "") -> None:
    for k in list(_cache):
        if k.startswith(prefix):
            _cache.pop(k, None)


# ---------------------------------------------------------------- reads

async def campaigns() -> list[dict]:
    return await cached("campaigns", 300, lambda: call("GET", "/campaigns"))


async def campaign_groups() -> list[dict]:
    return await cached("groups:campaigns", 300, lambda: call("GET", "/groups?type=campaigns"))


async def offers() -> list[dict]:
    return await cached("offers", 300, lambda: call("GET", "/offers"))


async def networks() -> list[dict]:
    return await cached("networks", 3600, lambda: call("GET", "/affiliate_networks"))


async def streams(campaign_id: int, fresh: bool = False) -> list[dict]:
    key = f"streams:{int(campaign_id)}"
    if fresh:
        invalidate(key)
    return await cached(key, 30, lambda: call("GET", f"/campaigns/{int(campaign_id)}/streams"))


async def stream(stream_id: int) -> dict:
    return await call("GET", f"/streams/{int(stream_id)}")


async def campaign(campaign_id: int) -> dict:
    return await call("GET", f"/campaigns/{int(campaign_id)}")


def observed_number(value, *, whole=False):
    if isinstance(value,bool) or not isinstance(value,(int,float,str)):
        raise KeitaroError("Keitaro не передал фактическое числовое значение.")
    try:
        num=Decimal(str(value))
        if not num.is_finite() or not 0<=num<=2**53-1 or (whole and num!=num.to_integral_value()):
            raise InvalidOperation
        return int(num) if whole else float(num)
    except (InvalidOperation,ValueError,OverflowError):
        raise KeitaroError("Keitaro вернул недопустимое числовое значение.") from None


def complete_rows(result,limit):
    if not isinstance(result,dict) or not isinstance(result.get("rows"),list) or "total" not in result:
        raise KeitaroError("Keitaro не подтвердил строки и полный размер отчёта.")
    rows=result["rows"]
    if observed_number(result["total"],whole=True)!=len(rows) or len(rows)>=limit or not all(isinstance(row,dict) for row in rows):
        raise KeitaroError("Отчёт Keitaro неполон; рекламное решение отложено.")
    return rows


async def report(dimensions: list[str], date_from, date_to, filters: list[dict] | None = None,
                 measures: list[str] | None = None, sort: list[dict] | None = None,
                 limit: int = 1000, ttl: float = 120, offset: int = 0, *, strict=False) -> dict:
    body = {
        "range": {"from": str(date_from), "to": str(date_to), "timezone": config.settings.tz},
        "dimensions": dimensions, "measures": measures or sem.RAW_MEASURES,
        "filters": filters or [], "sort": sort or [{"name": "clicks", "order": "DESC"}],
        "limit": limit, "offset": offset, "summary": True,
    }
    key = "report:" + hashlib.sha1(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    res = await cached(key, ttl, lambda: call("POST", "/report/build", body))
    if strict:
        if offset:
            raise KeitaroError("Для автоматического решения нужны все строки с начала периода.")
        complete_rows(res,limit)
        return res
    return res if isinstance(res, dict) else {"rows": [], "total": 0}


async def report_all(dimensions: list[str], date_from, date_to, filters: list[dict] | None = None,
                     *, page_size: int = 2000) -> dict:
    """Fetch complete grouped data before calculating derived totals or rankings.

    Sort by the full dimension tuple so ties in clicks cannot move between pages.
    Fail explicitly if a tracker ignores pagination rather than publish partial totals.
    """
    rows, seen = [], set()
    sort = [{"name": name, "order": "ASC"} for name in dimensions] or None
    while True:
        page = await report(dimensions, date_from, date_to, filters, sort=sort,
                            limit=page_size, offset=len(rows))
        batch = page.get("rows") or []
        try:
            expected = int(page["total"])
        except (KeyError, TypeError, ValueError):
            expected = None
        if not batch:
            if expected is not None and len(rows) < expected:
                raise KeitaroError("Трекер вернул неполный отчёт. Попробуйте ещё раз")
            break
        for row in batch:
            key = json.dumps([row.get(d) for d in dimensions], ensure_ascii=False, sort_keys=True)
            if key in seen:
                raise KeitaroError("Строки страниц отчёта пересеклись. Попробуйте ещё раз")
            seen.add(key)
            rows.append(row)
        if expected is not None and len(rows) >= expected:
            break
        if len(batch) < page_size and expected is None:
            break
    return {"rows": rows, "total": len(rows)}


async def offer(offer_id: int) -> dict:
    return await call("GET", f"/offers/{int(offer_id)}")


async def offer_files(offer_id: int) -> list[dict]:
    """Flat list of a local offer's files: [{path, size, ext}]."""
    out: list[dict] = []

    def walk(nodes):
        for n in nodes or []:
            if n.get("type") == "folder":
                walk(n.get("children"))
            else:
                out.append({"path": n.get("path"), "size": int(n.get("size") or 0), "ext": (n.get("ext") or "").lower()})
    walk(await call("GET", f"/offers/{int(offer_id)}/get_structure"))
    return out


async def offer_file(offer_id: int, path: str) -> str:
    res = await call("GET", f"/offers/{int(offer_id)}/get_file?path={quote(path)}")
    return res.get("data", "") if isinstance(res, dict) else str(res or "")


async def conversions_log(date_from, date_to, filters=None, columns=None, limit: int = 200) -> list[dict]:
    body = {"range": {"from": str(date_from), "to": str(date_to), "timezone": config.settings.tz},
            "limit": limit, "filters": filters or [],
            "columns": columns or ["postback_datetime", "click_datetime", "status", "original_status", "campaign",
                                   "offer", "revenue", "sub_id_3", "sub_id_6", "country"],
            "sort": [{"name": "postback_datetime", "order": "DESC"}]}
    res = await call("POST", "/conversions/log", body)
    return (res or {}).get("rows", []) if isinstance(res, dict) else []


# ---------------------------------------------------------------- writes (called only from actions.py)

async def put_stream(stream_id: int, payload: dict) -> dict:
    res = await call("PUT", f"/streams/{int(stream_id)}", payload, retries=0)
    invalidate("streams:")
    return res


async def set_stream_state(stream_id: int, enabled: bool) -> dict:
    res = await call("POST", f"/streams/{int(stream_id)}/{'enable' if enabled else 'disable'}", retries=0)
    invalidate("streams:")
    return res


async def set_campaign_state(campaign_id: int, enabled: bool) -> dict:
    res = await call("POST", f"/campaigns/{int(campaign_id)}/{'enable' if enabled else 'disable'}", retries=0)
    invalidate("campaigns")
    invalidate("streams:")
    return res


async def clone_offer(offer_id: int) -> dict:
    """Full copy of an offer with its files (new folder, name «… Copy #N»). The original is not touched."""
    res = await call("POST", f"/offers/{int(offer_id)}/clone", retries=0)
    invalidate("offers")
    return res[0] if isinstance(res, list) else res


async def update_offer_file(offer_id: int, path: str, data: str) -> dict:
    return await call("PUT", f"/offers/{int(offer_id)}/update_file", {"path": path, "data": data}, retries=0)


async def update_offer(offer_id: int, payload: dict) -> dict:
    res = await call("PUT", f"/offers/{int(offer_id)}", payload, retries=0)
    invalidate("offers")
    return res


async def archive_offer(offer_id: int) -> dict:
    res = await call("DELETE", f"/offers/{int(offer_id)}/archive", retries=0)
    invalidate("offers")
    return res


# ---------------------------------------------------------------- lookups

async def group_names() -> dict[int, str]:
    return {int(g["id"]): g["name"] for g in (await campaign_groups() or [])}


async def offer_map() -> dict[int, dict]:
    nets = {int(n["id"]): n["name"] for n in (await networks() or [])}
    out = {}
    for o in await offers() or []:
        o = dict(o)
        o["network_name"] = nets.get(int(o.get("affiliate_network_id") or 0), o.get("affiliate_network") or "")
        out[int(o["id"])] = o
    return out


async def campaign_map() -> dict[int, dict]:
    return {int(c["id"]): c for c in await campaigns() or []}

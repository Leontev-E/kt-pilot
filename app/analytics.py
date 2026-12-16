"""Deterministic analytics over Keitaro reports: derived metrics, significance, offers, periods, problems."""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

from . import db, keitaro
from . import semantics as sem
from .access import Scope

OPS = {
    "=": "EQUALS", "eq": "EQUALS", "!=": "NOT_EQUAL", "ne": "NOT_EQUAL", "in": "IN_LIST", "not_in": "NOT_IN_LIST",
    "contains": "CONTAINS", "not_contains": "NOT_CONTAIN", ">": "GREATER_THAN", "<": "LESS_THAN",
    ">=": "EQUALS_OR_GREATER_THAN", "<=": "EQUALS_OR_LESS_THAN", "starts": "BEGINS_WITH", "ends": "ENDS_WITH",
    "is_set": "IS_SET", "not_set": "IS_NOT_SET", "regexp": "MATCH_REGEXP",
}


def min_clicks() -> int:
    try:
        return int(float(db.get_setting("min_clicks") or 300))
    except ValueError:
        return 300


# ---------------------------------------------------------------- metrics

def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def derive(row: dict) -> dict:
    r = dict(row)
    clicks = _f(r.get("clicks"))
    conv = _f(r.get("conversions"))
    sales = _f(r.get("sales"))
    rej = _f(r.get("rejected"))
    rev = _f(r.get("sale_revenue"))
    hold = _f(r.get("lead_revenue"))
    cost = _f(r.get("cost"))
    decided = sales + rej
    appr_dec = (sales / decided) if decided else None
    r["cr"] = round(conv / clicks * 100, 2) if clicks else None
    r["approve"] = round(sales / conv * 100, 2) if conv else None
    r["approve_decided"] = round(appr_dec * 100, 2) if appr_dec is not None else None
    r["epc"] = round(rev / clicks, 4) if clicks else None
    r["profit"] = round(rev - cost, 2)
    r["roi"] = round((rev - cost) / cost * 100, 1) if cost > 0.009 else None
    r["cpa"] = round(cost / conv, 2) if conv and cost else None
    r["cps"] = round(cost / sales, 2) if sales and cost else None
    r["bot_share"] = round(_f(r.get("bots")) / clicks * 100, 1) if clicks else None
    r["forecast"] = round(rev + hold * (appr_dec if appr_dec is not None else 0), 2)
    return r


def wilson(x: float, n: float, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson interval for a proportion, in percent."""
    if n <= 0:
        return (0.0, 0.0)
    p = x / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (round(max(0.0, centre - half) * 100, 2), round(min(1.0, centre + half) * 100, 2))


def two_prop_p(x1: float, n1: float, x2: float, n2: float) -> float:
    """Two-sided p-value of a two-proportion z-test."""
    if n1 <= 0 or n2 <= 0:
        return 1.0
    p = (x1 + x2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2)) if 0 < p < 1 else 0
    if se == 0:
        return 1.0
    z = abs(x1 / n1 - x2 / n2) / se
    return math.erfc(z / math.sqrt(2))


# ---------------------------------------------------------------- filters

async def build_filters(scope: Scope, filters: list[dict] | None) -> tuple[list[dict], list[str]]:
    """Model/UI filters -> Keitaro filters. Names are resolved to IDs. Returns (filters, notes)."""
    out = list(scope.report_filters())
    notes: list[str] = []
    for f in filters or []:
        field = str(f.get("field") or f.get("name") or "").strip()
        op = OPS.get(str(f.get("op") or f.get("operator") or "=").lower(), str(f.get("op") or "EQUALS").upper())
        val = f.get("value", f.get("expression"))
        if field in ("campaign_name", "campaign"):
            ids = await _ids_by_name(await keitaro.campaigns(), val)
            if not ids:
                notes.append(f"кампания «{val}» не найдена")
                ids = [-1]
            out.append({"name": "campaign_id", "operator": "IN_LIST", "expression": ids})
            continue
        if field in ("offer_name", "offer"):
            ids = await _ids_by_name(await keitaro.offers(), val)
            if not ids:
                notes.append(f"оффер «{val}» не найден")
                ids = [-1]
            out.append({"name": "offer_id", "operator": "IN_LIST", "expression": ids})
            continue
        if field in ("buyer", "buyer_name"):
            groups = await keitaro.campaign_groups() or []
            vals = val if isinstance(val, list) else [val]
            ids = []
            for v in vals:
                if str(v).lstrip("-").isdigit():
                    ids.append(int(v))
                else:
                    ids += [int(g["id"]) for g in groups if str(v).lower() in g["name"].lower()]
            out.append({"name": "campaign_group_id", "operator": "IN_LIST", "expression": ids or [-1]})
            continue
        if field in sem.DIMENSIONS:
            field = sem.DIMENSIONS[field][2]
        if field == "country_code" and isinstance(val, str) and len(val) > 2:
            field = "country"
        if op in ("IN_LIST", "NOT_IN_LIST") and not isinstance(val, list):
            val = [v.strip() for v in str(val).split(",") if v.strip()]
        if op in ("IS_SET", "IS_NOT_SET"):
            out.append({"name": field, "operator": op})
        else:
            out.append({"name": field, "operator": op, "expression": val})
    return out, notes


async def _ids_by_name(items: list[dict], val) -> list[int]:
    vals = val if isinstance(val, list) else [val]
    ids: list[int] = []
    for v in vals:
        s = str(v).strip()
        if s.lstrip("-").isdigit():
            ids.append(int(s))
            continue
        s_low = s.lower()
        exact = [int(i["id"]) for i in items or [] if str(i.get("name", "")).lower() == s_low]
        ids += exact or [int(i["id"]) for i in items or [] if s_low in str(i.get("name", "")).lower()]
    return sorted(set(ids))


# ---------------------------------------------------------------- generic report

async def run_report(scope: Scope, dims: list[str], period, filters: list[dict] | None = None,
                     sort_by: str = "clicks", sort_dir: str = "desc", limit: int = 30,
                     min_clicks_: int = 0) -> dict:
    f, to, _ = sem.period_range(period)
    kdims = []
    keys = []
    for d in dims or []:
        d = str(d).strip()
        if d in sem.DIMENSIONS:
            keys.append(d)
            kdims.append(sem.DIMENSIONS[d][0])
        elif d in sem.KEITARO_TO_KEY:
            keys.append(sem.KEITARO_TO_KEY[d])
            kdims.append(d)
    kfilters, notes = await build_filters(scope, filters)
    raw = await keitaro.report_all(kdims, f, to, kfilters)
    rows = [derive(r) for r in raw.get("rows", [])]
    total_row = derive(_sum_rows(raw.get("rows", [])))
    if min_clicks_:
        hidden = [r for r in rows if _f(r.get("clicks")) < min_clicks_]
        rows = [r for r in rows if _f(r.get("clicks")) >= min_clicks_]
        if hidden:
            notes.append(f"скрыто строк с кликами меньше {min_clicks_}: {len(hidden)}")
    reverse = str(sort_dir).lower() != "asc"
    if sort_by == "_dim" and kdims:
        rows.sort(key=lambda r: _dim_sort_key(r.get(kdims[0])), reverse=reverse)
    else:
        sort_key = sort_by if sort_by in sem.METRICS else "clicks"
        rows.sort(key=lambda r: (r.get(sort_key) is None, _f(r.get(sort_key)) * (-1 if reverse else 1)))
    truncated = len(rows) > limit
    rows = rows[: max(1, min(int(limit or 30), 200))]
    out_rows = []
    mc = min_clicks()
    for r in rows:
        dvals = {}
        for k, kd in zip(keys, kdims):
            dvals[k] = r.get(kd)
            dvals[k + "_label"] = sem.human_value(k, r.get(kd))
        out_rows.append({**dvals, **{m: r.get(m) for m in sem.METRICS}, "few_data": _f(r.get("clicks")) < mc})
    if "placement" in keys:
        notes.append("расход по плейсментам распределён пропорционально кликам: в трекер расход приходит на "
                     "объявление или кампанию, а не на плейсмент")
    user_filters = [x for x in kfilters if x not in scope.report_filters()]
    if not rows and user_filters:
        notes.append(await _empty_hint(scope, user_filters, f, to))
    out = {
        "period": {"from": str(f), "to": str(to), "label": sem.range_label(f, to)},
        "dims": keys, "rows": out_rows, "total": {m: total_row.get(m) for m in sem.METRICS},
        "row_count": len(raw.get("rows", [])), "truncated": truncated, "notes": notes,
        "filters": filters or [],
    }
    warn = volume_warnings(out_rows, keys[0] + "_label" if keys else None, mc)
    if warn:
        out["comparison_warnings"] = warn
    return out


def volume_warnings(rows: list[dict], label_key: str | None, mc: int) -> list[str]:
    """Segments whose CR must not be compared with the big ones: too few clicks, or several times less volume.
    A small segment can catch a lucky conversion window while a big one converted over the whole period
    (a buyer's correction, 24.09: 134 clicks at CR 3,7% were ranked above 695 clicks at CR 2,2%)."""
    live = [r for r in rows if _f(r.get("clicks")) > 0 and r.get("cr") is not None]
    if len(live) < 2 or not label_key:
        return []
    big = max(live, key=lambda r: _f(r.get("clicks")))
    nb = int(_f(big.get("clicks")))
    out = []
    for r in sorted(live, key=lambda r: -_f(r.get("cr")))[:6]:
        n = int(_f(r.get("clicks")))
        if r is big or (n >= mc and n * 2 >= nb):
            continue
        why = f"меньше {mc} кликов" if n < mc else f"объём в {nb / max(n, 1):.1f} раза меньше"
        out.append(f"«{r.get(label_key)}»: CR {r.get('cr')}% на {n} кликах против {nb} у «{big.get(label_key)}» ({why}): "
                   "CR, ROI и профит несопоставимы, выводов и действий по этой строке не делай")
    return out


async def _empty_hint(scope: Scope, filters: list[dict], f, to) -> str:
    """No rows with filters: show real values of the filtered fields so the caller can retry correctly."""
    parts = []
    for flt in filters[:3]:
        name = flt["name"]
        if name in ("campaign_id", "offer_id", "campaign_group_id", "stream_id"):
            continue
        try:
            rows = (await keitaro.report([name], f, to, scope.report_filters(), measures=["clicks"],
                                         limit=50)).get("rows", [])
        except keitaro.KeitaroError:
            continue
        top = sorted(rows, key=lambda r: -_f(r.get("clicks")))[:10]
        vals = ", ".join(f"«{r.get(name)}» ({int(_f(r.get('clicks')))} кл.)" for r in top)
        parts.append(f"поле {name}: {vals or 'нет значений'}")
    base = "Строк нет: фильтр ничего не нашёл (сравнение с учётом регистра)."
    return base + (" Реальные значения за период: " + "; ".join(parts) + "." if parts else "")


def _dim_sort_key(v):
    s = "" if v is None else str(v)
    return (0, float(s)) if s.lstrip("-").replace(".", "", 1).isdigit() else (1, s)


def _sum_rows(rows: list[dict]) -> dict:
    s: dict[str, float] = {}
    for r in rows:
        for m in sem.RAW_MEASURES:
            s[m] = s.get(m, 0.0) + _f(r.get(m))
    return s


async def totals(scope: Scope, f: date, to: date, filters: list[dict] | None = None) -> dict:
    kf, _ = await build_filters(scope, filters)
    raw = await keitaro.report([], f, to, kf, limit=1)
    rows = raw.get("rows", [])
    return derive(rows[0] if rows else {})


# ---------------------------------------------------------------- offers inside streams

async def compare_offers(scope: Scope, campaign_id: int, period="7d", stream_id: int | None = None) -> dict:
    cmap = await keitaro.campaign_map()
    camp = cmap.get(int(campaign_id))
    if not camp:
        return {"error": f"Кампания #{campaign_id} не найдена"}
    if not scope.allows_group(camp.get("group_id")):
        return {"error": "Эта кампания не в вашей зоне доступа"}
    f, to, _ = sem.period_range(period)
    streams = await keitaro.streams(int(campaign_id), fresh=True)
    omap = await keitaro.offer_map()
    raw = await keitaro.report(["stream_id", "offer_id"], f, to,
                               [{"name": "campaign_id", "operator": "EQUALS", "expression": int(campaign_id)}], limit=500)
    stats = {(int(r.get("stream_id") or 0), int(r.get("offer_id") or 0)): derive(r) for r in raw.get("rows", [])}
    mc = min_clicks()
    out_streams = []
    for s in streams or []:
        if stream_id and int(s["id"]) != int(stream_id):
            continue
        if not s.get("offers"):
            continue
        offers = []
        for o in s["offers"]:
            oid = int(o["offer_id"])
            st = stats.get((int(s["id"]), oid), derive({}))
            info = omap.get(oid, {})
            clicks, conv, sales, rej = (_f(st.get(k)) for k in ("clicks", "conversions", "sales", "rejected"))
            offers.append({
                "offer_id": oid, "name": info.get("name", f"#{oid}"), "network": info.get("network_name", ""),
                "payout": info.get("payout_value"), "share": int(o.get("share") or 0), "state": o.get("state"),
                "clicks": int(clicks), "conversions": int(conv), "sales": int(sales), "rejected": int(rej),
                "cr": st.get("cr"), "cr_ci": wilson(conv, clicks) if clicks else None,
                "approve_decided": st.get("approve_decided"),
                "approve_ci": wilson(sales, sales + rej) if (sales + rej) else None,
                "epc": st.get("epc"), "sale_revenue": st.get("sale_revenue"), "lead_revenue": st.get("lead_revenue"),
                "forecast": st.get("forecast"), "cost": st.get("cost"), "roi": st.get("roi"),
                "enough_data": clicks >= mc and conv >= 10,
            })
        _verdicts(offers)
        out_streams.append({"stream_id": int(s["id"]), "name": s.get("name"), "type": s.get("type"),
                            "state": s.get("state"), "offers": offers})
    return {"campaign": {"id": int(campaign_id), "name": camp.get("name"), "group_id": camp.get("group_id"),
                         "state": camp.get("state")},
            "period": {"from": str(f), "to": str(to), "label": sem.range_label(f, to)},
            "min_clicks": mc, "streams": out_streams}


def _verdicts(offers: list[dict]) -> None:
    mc = min_clicks()
    for o in offers:
        o["enough_data"] = o["clicks"] >= mc and o["conversions"] >= 10
        o["few_data"] = not o["enough_data"]
    ok = [o for o in offers if o["enough_data"]]
    # Compare only the cohort within a factor of two of the largest eligible segment.
    # This keeps a tiny lucky segment from becoming the benchmark for the whole stream.
    largest = max((o["clicks"] for o in ok), default=0)
    cohort = [o for o in ok if o["clicks"] * 2 >= largest]
    comparable = cohort if len(cohort) >= 2 else []
    best_cr = max(comparable, key=lambda o: (o["cr"] or 0), default=None)
    best_epc = max(comparable, key=lambda o: (o["epc"] or 0), default=None)
    for o in offers:
        o["comparable"] = any(o is candidate for candidate in comparable)
        v = []
        if o["clicks"] == 0:
            v.append("нет трафика за период")
        elif not o["enough_data"]:
            v.append("мало данных")
        elif not o["comparable"]:
            v.append("нет сегментов сопоставимого объёма: наблюдаем")
        else:
            if best_cr is o:
                v.append("лучший CR")
            elif best_cr and two_prop_p(o["conversions"], o["clicks"], best_cr["conversions"], best_cr["clicks"]) < 0.05:
                v.append("CR достоверно ниже лучшего")
            elif best_cr:
                v.append("CR не отличается достоверно от лучшего")
            if best_epc is o and (o["epc"] or 0) > 0:
                v.append("лучший EPC")
            if o["conversions"] == 0:
                v.append("ноль лидов")
        o["verdict"] = v


# ---------------------------------------------------------------- periods

async def compare_periods(scope: Scope, period_a, period_b=None, filters=None, dim: str | None = None) -> dict:
    fa, ta, _ = sem.period_range(period_a)
    if period_b:
        fb, tb, _ = sem.period_range(period_b)
    else:
        fb, tb = sem.previous_range(fa, ta)
    a = await totals(scope, fa, ta, filters)
    b = await totals(scope, fb, tb, filters)
    res = {"current": {"from": str(fa), "to": str(ta), **_pick(a)},
           "previous": {"from": str(fb), "to": str(tb), **_pick(b)},
           "delta_pct": {m: _pct(a.get(m), b.get(m)) for m in ("clicks", "conversions", "sales", "sale_revenue",
                                                                  "cost", "profit", "cr", "approve", "epc")},
           "decomposition": decompose(b, a)}
    if (sem.today() - ta).days < 3:
        res["caution"] = "в текущем периоде есть последние 3 дня: часть лидов ещё не обработана, апрув будет расти"
    if dim and dim in sem.DIMENSIONS:
        kd = sem.DIMENSIONS[dim][0]
        kf, _ = await build_filters(scope, filters)
        ra = {r.get(kd): derive(r) for r in (await keitaro.report([kd], fa, ta, kf, limit=500)).get("rows", [])}
        rb = {r.get(kd): derive(r) for r in (await keitaro.report([kd], fb, tb, kf, limit=500)).get("rows", [])}
        movers = []
        for k in set(ra) | set(rb):
            x, y = ra.get(k, derive({})), rb.get(k, derive({}))
            movers.append({"value": sem.human_value(dim, k), "raw": k,
                           "profit_now": x["profit"], "profit_before": y["profit"],
                           "profit_delta": round(x["profit"] - y["profit"], 2),
                           "conversions_now": int(_f(x.get("conversions"))),
                           "conversions_before": int(_f(y.get("conversions"))),
                           "clicks_now": int(_f(x.get("clicks"))), "clicks_before": int(_f(y.get("clicks"))),
                           "few_data": min(_f(x.get("clicks")), _f(y.get("clicks"))) < min_clicks()})
        movers.sort(key=lambda m: m["profit_delta"])
        res["movers_down"] = movers[:5]
        res["movers_up"] = list(reversed(movers[-5:]))
    return res


def _pick(r: dict) -> dict:
    return {m: r.get(m) for m in ("clicks", "campaign_unique_clicks", "conversions", "leads", "sales", "rejected", "sale_revenue",
                                  "lead_revenue", "cost", "profit", "roi", "cr", "approve", "approve_decided",
                                  "epc", "forecast", "bot_share")}


def _pct(a, b):
    a, b = _f(a), _f(b)
    if b == 0:
        return None
    return round((a - b) / abs(b) * 100, 1)


def decompose(before: dict, after: dict) -> dict:
    """Sequential decomposition of the revenue change: traffic, CR, approve, payout per sale."""
    c1, c2 = _f(before.get("clicks")), _f(after.get("clicks"))
    l1, l2 = _f(before.get("conversions")), _f(after.get("conversions"))
    s1, s2 = _f(before.get("sales")), _f(after.get("sales"))
    r1, r2 = _f(before.get("sale_revenue")), _f(after.get("sale_revenue"))
    cr1, cr2 = (l1 / c1 if c1 else 0), (l2 / c2 if c2 else 0)
    a1, a2 = (s1 / l1 if l1 else 0), (s2 / l2 if l2 else 0)
    p1, p2 = (r1 / s1 if s1 else 0), (r2 / s2 if s2 else 0)
    traffic = (c2 - c1) * cr1 * a1 * p1
    cr = c2 * (cr2 - cr1) * a1 * p1
    approve = c2 * cr2 * (a2 - a1) * p1
    payout = c2 * cr2 * a2 * (p2 - p1)
    return {"revenue_before": round(r1, 2), "revenue_after": round(r2, 2), "revenue_delta": round(r2 - r1, 2),
            "effect_traffic": round(traffic, 2), "effect_cr": round(cr, 2), "effect_approve": round(approve, 2),
            "effect_payout": round(payout, 2), "cost_delta": round(_f(after.get("cost")) - _f(before.get("cost")), 2)}


# ---------------------------------------------------------------- bundles

async def bundles(scope: Scope, period="7d", filters=None, limit: int = 60) -> dict:
    f, to, _ = sem.period_range(period)
    pf, pt = sem.previous_range(f, to)
    kf, _ = await build_filters(scope, filters)
    dims = ["campaign_id", "campaign", "campaign_group", "offer_id", "offer", "country"]
    cur = (await keitaro.report(dims, f, to, kf, limit=1000)).get("rows", [])
    prev = {(r.get("campaign_id"), r.get("offer_id"), r.get("country")): derive(r)
            for r in (await keitaro.report(dims, pf, pt, kf, limit=1000)).get("rows", [])}
    mc = min_clicks()
    out = []
    for r in cur:
        d = derive(r)
        p = prev.get((r.get("campaign_id"), r.get("offer_id"), r.get("country")), derive({}))
        d["status"], d["status_label"] = _bundle_status(d, p, mc)
        d["prev"] = {m: p.get(m) for m in ("clicks", "conversions", "cr", "epc", "profit", "roi")}
        d["buyer"] = r.get("campaign_group") or "Без группы"
        out.append(d)
    out.sort(key=lambda d: -_f(d.get("clicks")))
    return {"period": {"from": str(f), "to": str(to), "label": sem.range_label(f, to)},
            "rows": out[:limit], "count": len(out)}


def _bundle_status(cur: dict, prev: dict, mc: int) -> tuple[str, str]:
    clicks, conv = _f(cur.get("clicks")), _f(cur.get("conversions"))
    if clicks < mc / 3:
        return "low", "мало данных"
    if clicks >= mc and conv == 0:
        return "dead", "не конвертит"
    pc, pconv = _f(prev.get("clicks")), _f(prev.get("conversions"))
    if pc >= mc / 3:
        p = two_prop_p(conv, clicks, pconv, pc)
        if p < 0.05 and conv / clicks > pconv / pc:
            return "up", "растёт"
        if p < 0.05 and conv / clicks < pconv / pc:
            return "down", "падает"
    roi = cur.get("roi")
    if roi is not None and roi >= 30 and conv >= 10:
        return "scale", "можно масштабировать"
    if roi is not None and roi < -30 and _f(cur.get("cost")) > 20:
        return "loss", "в минусе"
    return "ok", "стабильно"


# ---------------------------------------------------------------- summary

async def summary(scope: Scope, period="yesterday") -> dict:
    f, to, label = sem.period_range(period)
    pf, pt = sem.previous_range(f, to)
    cur = await totals(scope, f, to)
    prev = await totals(scope, pf, pt)
    kf, _ = await build_filters(scope, [])
    # series: by hour for a single day, else by day
    if f == to:
        series_raw = (await keitaro.report(["hour"], f, to, kf, sort=[{"name": "hour", "order": "ASC"}],
                                           limit=48)).get("rows", [])
        series = [{"x": str(r.get("hour")), **_pick(derive(r))} for r in series_raw]
    else:
        series_raw = (await keitaro.report(["day"], f, to, kf, sort=[{"name": "day", "order": "ASC"}],
                                           limit=400)).get("rows", [])
        series = [{"x": str(r.get("day")), **_pick(derive(r))} for r in series_raw]
    by_buyer = []
    if scope.all or len(scope.groups) > 1:
        for r in (await keitaro.report(["campaign_group_id", "campaign_group"], f, to, kf, limit=50)).get("rows", []):
            d = derive(r)
            from .access import group_label, owner_groups
            gid = r.get("campaign_group_id")
            by_buyer.append({"group_id": gid,
                             "buyer": group_label(gid, r.get("campaign_group") or "Без группы"),
                             "owner_group": _int(gid) in owner_groups(), **_pick(d)})
        by_buyer.sort(key=lambda x: -_f(x.get("clicks")))
    return {"period": {"from": str(f), "to": str(to), "label": sem.range_label(f, to), "preset": label},
            "previous": {"from": str(pf), "to": str(pt)},
            "current": _pick(cur), "before": _pick(prev),
            "delta_pct": {m: _pct(cur.get(m), prev.get(m)) for m in ("clicks", "conversions", "sales", "sale_revenue",
                                                                      "cost", "profit", "epc", "forecast")},
            "delta_pp": {m: (round(_f(cur.get(m)) - _f(prev.get(m)), 2)
                             if cur.get(m) is not None and prev.get(m) is not None else None)
                         for m in ("cr", "approve", "approve_decided", "roi")},
            "series": series, "by_buyer": by_buyer}


# ---------------------------------------------------------------- problems (alerts + tool)

async def find_problems(scope: Scope, hours: int = 24) -> list[dict]:
    """Detectors shared by the alert loop and the AI tool."""
    t = sem.today()
    f = t - timedelta(days=1) if hours > 12 else t
    kf, _ = await build_filters(scope, [])
    cmap = await keitaro.campaign_map()
    omap = await keitaro.offer_map()
    problems: list[dict] = []
    mc = min_clicks()

    # A. offers with traffic and zero leads while siblings convert (per stream)
    rows = (await keitaro.report(["campaign_id", "stream_id", "offer_id"], f, t, kf, limit=2000)).get("rows", [])
    by_stream: dict[tuple, list[dict]] = {}
    for r in rows:
        if not r.get("offer_id"):
            continue
        by_stream.setdefault((r.get("campaign_id"), r.get("stream_id")), []).append(derive(r))
    for (cid, sid), offers in by_stream.items():
        if len(offers) < 2:
            continue
        for o in offers:
            sib = [x for x in offers if x is not o]
            sc, sl = sum(_f(x["clicks"]) for x in sib), sum(_f(x["conversions"]) for x in sib)
            if sc <= 0 or sl < 3:
                continue
            sib_cr = sl / sc
            need = max(mc, 3 / sib_cr if sib_cr > 0 else mc)
            if _f(o["clicks"]) >= need and _f(o["conversions"]) == 0:
                cname = cmap.get(int(cid or 0), {}).get("name", f"#{cid}")
                oname = omap.get(int(o["offer_id"]), {}).get("name", f"#{o['offer_id']}")
                problems.append({
                    "key": f"dead_offer:{sid}:{o['offer_id']}:{t}", "kind": "dead_offer", "severity": "bad",
                    "title": f"{oname}: 0 лидов", "campaign_id": int(cid or 0), "stream_id": int(sid or 0),
                    "offer_id": int(o["offer_id"]),
                    "text": f"{cname}: {sem.fmt_int(o['clicks'])} кликов без лидов с {f:%d.%m}, соседние офферы потока: "
                            f"CR {sem.fmt_pct(sib_cr * 100)}.",
                    "suggestion": {"type": "disable_offer", "stream_id": int(sid or 0), "offer_id": int(o["offer_id"])},
                })

    # B. conversions stopped: clicks in the last 3 hours but no conversions, while history predicts some
    now_h = datetime.now(sem.tz()).hour
    if now_h >= 3:
        recent = (await keitaro.report(["campaign_id", "hour"], t, t, kf, limit=2000)).get("rows", [])
        week = {r.get("campaign_id"): derive(r) for r in
                (await keitaro.report(["campaign_id"], t - timedelta(days=7), t - timedelta(days=1), kf,
                                      limit=500)).get("rows", [])}
        agg: dict = {}
        for r in recent:
            try:
                h = int(r.get("hour"))
            except (TypeError, ValueError):
                continue
            if now_h - 3 <= h < now_h:
                a = agg.setdefault(r.get("campaign_id"), {"clicks": 0.0, "conversions": 0.0})
                a["clicks"] += _f(r.get("clicks"))
                a["conversions"] += _f(r.get("conversions"))
        for cid, a in agg.items():
            base = week.get(cid)
            if not base or not base.get("cr"):
                continue
            expected = a["clicks"] * base["cr"] / 100
            if a["conversions"] == 0 and expected >= 5:
                cname = cmap.get(int(cid or 0), {}).get("name", f"#{cid}")
                problems.append({
                    "key": f"conv_stop:{cid}:{t}:{now_h // 3}", "kind": "conversions_stopped", "severity": "bad",
                    "title": f"{cname}: лиды остановились", "campaign_id": int(cid or 0),
                    "text": f"За 3 часа {sem.fmt_int(a['clicks'])} кликов и 0 лидов, по неделе ожидалось около "
                            f"{round(expected)}. Проверьте постбек и оффер у партнёрки.",
                })

    # C. CR drop per campaign (last day vs previous 7 days), D. bots
    cur = {r.get("campaign_id"): derive(r) for r in
           (await keitaro.report(["campaign_id"], f, t, kf, limit=500)).get("rows", [])}
    base = {r.get("campaign_id"): derive(r) for r in
            (await keitaro.report(["campaign_id"], f - timedelta(days=7), f - timedelta(days=1), kf,
                                  limit=500)).get("rows", [])}
    for cid, c in cur.items():
        cname = cmap.get(int(cid or 0), {}).get("name", f"#{cid}")
        b = base.get(cid)
        if b and _f(c["clicks"]) >= 1000 and _f(b["clicks"]) >= 1000 and b.get("cr") and c.get("cr") is not None:
            drop = (b["cr"] - c["cr"]) / b["cr"]
            p = two_prop_p(_f(c["conversions"]), _f(c["clicks"]), _f(b["conversions"]), _f(b["clicks"]))
            if drop >= 0.35 and p < 0.01:
                problems.append({
                    "key": f"cr_drop:{cid}:{t}", "kind": "cr_drop", "severity": "warn", "campaign_id": int(cid or 0),
                    "title": f"{cname}: CR упал", "text": f"CR {sem.fmt_pct(b['cr'])} → {sem.fmt_pct(c['cr'])} "
                                                           f"({sem.fmt_int(c['clicks'])} кликов с {f:%d.%m}).",
                })
        if _f(c["clicks"]) >= 300 and (c.get("bot_share") or 0) >= 25:
            problems.append({
                "key": f"bots:{cid}:{t}", "kind": "bots", "severity": "warn", "campaign_id": int(cid or 0),
                "title": f"{cname}: много ботов", "text": f"Боты {sem.fmt_pct(c['bot_share'])} из "
                                                           f"{sem.fmt_int(c['clicks'])} кликов с {f:%d.%m}.",
            })
        if _f(c.get("cost")) >= 30 and _f(c["conversions"]) == 0:
            problems.append({
                "key": f"spend_no_leads:{cid}:{t}", "kind": "spend_no_leads", "severity": "bad",
                "campaign_id": int(cid or 0), "title": f"{cname}: расход без лидов",
                "text": f"Расход {sem.fmt_money(c['cost'])} с {f:%d.%m}, лидов 0.",
            })
    order = {"bad": 0, "warn": 1, "info": 2}
    problems.sort(key=lambda p: order.get(p["severity"], 3))
    return problems


async def data_quality(scope: Scope, period="7d") -> dict:
    f, to, _ = sem.period_range(period)
    kf, _ = await build_filters(scope, [])
    checks = []
    total = _f((await totals(scope, f, to)).get("clicks"))
    for key, label in (("placement", "Плейсмент"), ("pixel", "Пиксель"), ("fb_campaign", "Кампания FB"),
                       ("ad_id", "ID объявления")):
        kd = sem.DIMENSIONS[key][0]
        rows = (await keitaro.report([kd], f, to, kf, limit=3000)).get("rows", [])
        bad = sum(_f(r.get("clicks")) for r in rows if (r.get(kd) in (None, "") or "{{" in str(r.get(kd))))
        checks.append({"field": key, "label": label, "bad_clicks": int(bad),
                       "share": round(bad / total * 100, 2) if total else 0})
    return {"period": {"from": str(f), "to": str(to)}, "total_clicks": int(total), "checks": checks}

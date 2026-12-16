"""Behaviour on offer pages from the tracking pixel (indexPxl.js), stored in click tokens:
sub_id_15 = seconds on the page (5 s steps), sub_id_16 = "<seconds>/<duration>" of continuous video playback with sound,
sub_id_19 = flags "pufd": p video playing, u sound on, f order form on screen, d left to the domonetka via "back".
"""
from __future__ import annotations

import re

from . import analytics, db, keitaro
from . import semantics as sem
from .access import Scope
from .landing import VSL_RE

TIME, VIDEO, FLAGS = "sub_id_15", "sub_id_16", "sub_id_19"
SINCE = {"time_on_page": "08.09.2026", "video_form_domonetka": "24.09.2026 14:45 МСК",
         "video_watch_with_sound_only": "24.09.2026 17:21 МСК (раньше в досмотр попадал и беззвучный автозапуск)"}


def _int(v) -> int | None:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _weighted(pairs: list[tuple[int, int]]) -> dict:
    """pairs: (seconds, weight) with weight > 0: average and median seconds."""
    n = sum(w for _, w in pairs)
    if not n:
        return {}
    half, acc, median = n / 2, 0, 0
    for s, w in sorted(pairs):
        acc += w
        if acc >= half:
            median = s
            break
    return {"avg_sec": round(sum(s * w for s, w in pairs) / n, 1), "median_sec": median}


def time_stats(rows: list[tuple], clicks: int) -> dict:
    """rows: (sub_id_15 value, clicks[, conversions, sales]). Clicks without a value left within 5 s or have no pixel.

    With conversions and sales in the rows, the time of the visitors who ordered (and of the approved ones) is given
    apart: how long the ones who order spend on the page was a question the AI could not answer (2026-10-09).
    """
    conv, sold, all_conv = [], [], 0
    if rows and len(rows[0]) > 2:
        for r in rows:
            sec, k = _int(r[0]), int(r[2] or 0)
            all_conv += k
            if sec is not None and sec > 0 and k > 0:
                conv.append((sec, k))
            if len(r) > 3 and sec is not None and sec > 0 and int(r[3] or 0) > 0:
                sold.append((sec, int(r[3])))
        rows = [(r[0], r[1]) for r in rows]
    tracked = [(s, c) for s, c in ((_int(v), int(c or 0)) for v, c in rows) if s is not None and s > 0]
    n = sum(c for _, c in tracked)
    total = sum(s * c for s, c in tracked)
    if not n:
        return {"tracked_clicks": 0}
    ge = lambda sec: round(100 * sum(c for s, c in tracked if s >= sec) / clicks, 1) if clicks else None  # noqa: E731
    ordered = sorted(tracked)
    half, acc, median = n / 2, 0, 0
    for s, c in ordered:
        acc += c
        if acc >= half:
            median = s
            break
    out = {"tracked_clicks": n, "coverage_pct": round(100 * n / clicks, 1) if clicks else None,
           "avg_sec_all_clicks": round(total / clicks, 1) if clicks else None, "avg_sec_stayed": round(total / n, 1),
           "median_sec_stayed": median, "left_under_5s_pct": round(100 * (clicks - n) / clicks, 1) if clicks else None,
           "stayed_30s_pct": ge(30), "stayed_60s_pct": ge(60), "stayed_180s_pct": ge(180)}
    if all_conv:
        out["ordered"] = {"conversions": all_conv, "with_time": sum(w for _, w in conv), **_weighted(conv)}
        if sold:
            out["approved"] = {"sales": sum(w for _, w in sold), **_weighted(sold)}
    return out


def min_viewers() -> int:
    """Viewers with video data needed before testing an earlier VSL offer moment (setting vsl_min_viewers)."""
    return int(db.setting_float("vsl_min_viewers", 300))


def video_stats(rows: list[tuple[str, int]], reveal_sec: int | None = None, need: int = 300) -> dict:
    """rows: ("<sec>/<duration>", clicks). reveal_sec: the second of the VSL where the offer pops up."""
    vals = []
    for v, c in rows:
        m = re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*$", str(v or ""))
        if m and int(c or 0) > 0:
            vals.append((int(m.group(1)), int(m.group(2)), int(c)))
    n = sum(c for _, _, c in vals)
    if not n:
        return {"viewers": 0}
    durs = [d for _, d, _ in vals if d > 0]
    with_d = [(s, d, c) for s, d, c in vals if d > 0]
    nd = sum(c for _, _, c in with_d)
    reach = lambda p: round(100 * sum(c for s, d, c in with_d if s / d >= p) / nd, 1) if nd else None  # noqa: E731
    extra = {}
    if reveal_sec:
        # the pixel reports continuous playback in 5 s steps, so "reached" = got within one step of the offer moment
        extra = {"reveal_sec": reveal_sec,
                 "reached_reveal_pct": round(100 * sum(c for s, _, c in vals if s >= reveal_sec - 4) / n, 1),
                 "enough_for_reveal_test": n >= need, "min_viewers_for_reveal_test": need}
    return {**extra, "viewers": n, "avg_watch_sec": round(sum(s * c for s, _, c in vals) / n, 1),
            "video_duration_sec": max(set(durs), key=durs.count) if durs else None,
            "avg_watched_pct": round(100 * sum(min(1.0, s / d) * c for s, d, c in with_d) / nd, 1) if nd else None,
            "reached_25_pct": reach(0.25), "reached_50_pct": reach(0.5), "reached_75_pct": reach(0.75),
            "reached_95_pct": reach(0.95)}


def flag_stats(rows: list[tuple[str, int]], clicks: int) -> dict:
    cnt = {ch: 0 for ch in "pufd"}
    any_flag = 0
    for v, c in rows:
        v, c = str(v or ""), int(c or 0)
        if not v or not re.fullmatch(r"[pufd]+", v):
            continue
        any_flag += c
        for ch in cnt:
            if ch in v:
                cnt[ch] += c
    if not any_flag:
        return {"events_clicks": 0}
    pct = lambda x: round(100 * x / clicks, 1) if clicks else None  # noqa: E731
    return {"events_clicks": any_flag, "video_started_pct": pct(cnt["p"]), "sound_on_pct": pct(cnt["u"]),
            "form_seen_pct": pct(cnt["f"]), "domonetka_pct": pct(cnt["d"]),
            "sound_on_of_started_pct": round(100 * cnt["u"] / cnt["p"], 1) if cnt["p"] else None}


def _watch(v) -> int | None:
    m = re.match(r"^\s*(\d+)\s*/\s*\d+\s*$", str(v or ""))
    return int(m.group(1)) if m else None


def funnel_stats(rows: list[tuple], reveal_sec: int | None = None) -> dict:
    """rows: (sub_id_16, sub_id_19, clicks, conversions). Paths to the order and the CR of each, over clicks where the
    pixel saw at least one event: sound or not, how far the video was watched, whether the form was seen before the
    offer moment (closed the video, scrolled, another trigger of this page) or after it, left to the domonetka."""
    items = []
    for v, fl, c, conv in rows:
        fl = str(fl or "") if re.fullmatch(r"[pufd]+", str(fl or "")) else ""
        w, c, conv = _watch(v), int(c or 0), int(conv or 0)
        if c > 0 and (fl or w is not None):
            items.append((w, fl, c, conv))
    total = sum(c for _, _, c, _ in items)
    if not total:
        return {"clicks_with_events": 0}

    def group(label: str, pred) -> dict:
        sel = [(c, conv) for w, fl, c, conv in items if pred(w, fl)]
        n, k = sum(c for c, _ in sel), sum(conv for _, conv in sel)
        return {"label": label, "clicks": n, "share_pct": round(100 * n / total, 1), "conversions": k,
                "cr": round(100 * k / n, 2) if n else None, "few_data": n < 30}

    sound = lambda fl: "u" in fl  # noqa: E731
    edge = (reveal_sec - 4) if reveal_sec else None
    g = {"sound_on": group("Включили звук", lambda w, fl: sound(fl)),
         "no_sound": group("Без звука", lambda w, fl: not sound(fl)),
         "sound_watch_lt30": group("Со звуком, смотрели меньше 30 с", lambda w, fl: sound(fl) and (w or 0) < 30),
         "sound_watch_30_120": group("Со звуком, 30-120 с", lambda w, fl: sound(fl) and w is not None and 30 <= w < 120)}
    if edge:
        g["sound_watch_120_offer"] = group(f"Со звуком, от 120 с до оффера ({reveal_sec} с)",
                                           lambda w, fl: sound(fl) and w is not None and 120 <= w < edge)
        g["reached_offer"] = group("Досмотрели до момента оффера", lambda w, fl: w is not None and w >= edge)
        g["form_before_offer"] = group("Увидели форму раньше момента оффера (закрыли видео, прокрутили и т.п.)",
                                       lambda w, fl: "f" in fl and (w is None or w < edge))
        g["form_after_offer"] = group("Увидели форму после момента оффера", lambda w, fl: "f" in fl and w is not None and w >= edge)
    else:
        g["sound_watch_120_plus"] = group("Со звуком, 120 с и больше", lambda w, fl: sound(fl) and w is not None and w >= 120)
        g["form_seen"] = group("Увидели форму", lambda w, fl: "f" in fl)
    g["no_form"] = group("Не увидели форму", lambda w, fl: "f" not in fl)
    g["domonetka"] = group("Ушли на домонетку", lambda w, fl: "d" in fl)
    return {"clicks_with_events": total, "groups": g}


async def _joint(f, to, flt: list[dict]) -> dict[int, list[tuple]]:
    res = await keitaro.report(["offer_id", VIDEO, FLAGS], f, to, flt, measures=["clicks", "conversions"], limit=20000)
    out: dict[int, list[tuple]] = {}
    for r in res.get("rows", []):
        if r.get("offer_id"):
            out.setdefault(int(r["offer_id"]), []).append((r.get(VIDEO), r.get(FLAGS), int(r.get("clicks") or 0),
                                                            int(r.get("conversions") or 0)))
    return out


async def _reveal_sec(offer_id: int) -> int | None:
    from . import landing, playbook
    try:
        _, path, _ = await landing.main_file(offer_id)
        sec = playbook.vsl_config(await keitaro.offer_file(offer_id, path)).get("popup3Start")
    except (landing.LandingError, keitaro.KeitaroError):
        return None
    return sec if isinstance(sec, int) and sec > 0 else None


async def _by(dim: str, f, to, flt: list[dict], outcomes: bool = False) -> dict[int, list[tuple]]:
    res = await keitaro.report(["offer_id", dim], f, to, flt,
                               measures=["clicks", "conversions", "sales"] if outcomes else ["clicks"], limit=20000)
    out: dict[int, list[tuple]] = {}
    for r in res.get("rows", []):
        if not r.get("offer_id"):
            continue
        if outcomes:
            # rows without a time still carry conversions: they count in ordered.conversions, not in its average
            out.setdefault(int(r["offer_id"]), []).append((r.get(dim) or "", int(r.get("clicks") or 0),
                                                           int(r.get("conversions") or 0), int(r.get("sales") or 0)))
        elif r.get(dim) not in (None, ""):
            out.setdefault(int(r["offer_id"]), []).append((r[dim], int(r.get("clicks") or 0)))
    return out


def _lean(res: dict) -> dict:
    """One of two answers given together: the time on page and the headline figures, so both fit in one tool result."""
    keep = ("offer_id", "name", "is_vsl", "clicks", "conversions", "cr", "sales", "approve", "time_on_page")
    return {**{k: v for k, v in res.items() if k not in ("how_to_read", "offers", "data_since")},
            "offers": [{k: o[k] for k in keep if k in o} for o in res.get("offers") or []]}


async def offers(scope: Scope, period="7d", offer_ids: list[int] | None = None, search: str = "",
                 vsl_only: bool = False, limit: int = 10, campaign_ids: list[int] | None = None) -> dict:
    f, to, label = sem.period_range(period)
    base = scope.report_filters()
    camps = [int(x) for x in campaign_ids or []]
    if camps:
        base = base + [{"name": "campaign_id", "operator": "IN_LIST", "expression": camps}]
    omap = await keitaro.offer_map()
    ids = [int(x) for x in offer_ids or []]
    if not ids and (search or vsl_only):
        s = str(search or "").lower()
        ids = [oid for oid, o in omap.items() if (not s or s in (o.get("name") or "").lower())
               and (not vsl_only or VSL_RE.search(o.get("name") or ""))]
        if not ids:
            return {"period": label, "offers": [], "note": "Нет офферов с таким названием"}
    flt = base + ([{"name": "offer_id", "operator": "IN_LIST", "expression": ids}] if ids else [])
    res = await keitaro.report(["offer_id"], f, to, flt, limit=2000)
    stats = [analytics.derive(r) for r in res.get("rows", []) if r.get("offer_id")]
    stats.sort(key=lambda r: -int(r.get("clicks") or 0))
    stats = [r for r in stats if int(r.get("clicks") or 0) > 0][:max(1, min(int(limit or 10), 25))]
    if not stats:
        if ids and camps:
            # two questions asked at once: «оффер 557, и отдельно кампания 99» came as offer_ids=[557] with
            # campaign_ids=[99] (2026-10-09), the filters intersect, 557 is not in 99 - answer both apart, not «нет данных»
            return {"period": label, "note": "Офферы и кампании пересекаются пустым множеством (этих офферов нет в "
                                             "этих кампаниях), поэтому ниже они посчитаны отдельно",
                    "by_campaigns": _lean(await offers(scope, period, None, search, vsl_only, limit, camps)),
                    "by_offers": _lean(await offers(scope, period, ids, "", vsl_only, limit))}
        return {"period": label, "offers": [], "note": "За период нет кликов по этим офферам" +
                ("" if scope.all else " в вашей зоне доступа")}
    top = [int(r["offer_id"]) for r in stats]
    flt_top = base + [{"name": "offer_id", "operator": "IN_LIST", "expression": top}]
    t_rows = await _by(TIME, f, to, flt_top, outcomes=True)
    v_rows, e_rows = await _by(VIDEO, f, to, flt_top), await _by(FLAGS, f, to, flt_top)
    reveals: dict[int, int] = {}
    joint: dict[int, list[tuple]] = {}
    if len(stats) <= 3:              # a few offers: the VSL offer moment from the page and the paths to the order
        for oid in top:
            if v_rows.get(oid):
                reveals[oid] = await _reveal_sec(oid)
        joint = await _joint(f, to, flt_top)
    out = []
    for r in stats:
        oid, clicks = int(r["offer_id"]), int(r.get("clicks") or 0)
        name = (omap.get(oid) or {}).get("name")
        out.append({"offer_id": oid, "name": name, "is_vsl": bool(VSL_RE.search(name or "")), "clicks": clicks,
                    "conversions": int(r.get("conversions") or 0), "cr": r.get("cr"), "sales": int(r.get("sales") or 0),
                    "approve": r.get("approve"), "time_on_page": time_stats(t_rows.get(oid, []), clicks),
                    "video": video_stats(v_rows.get(oid, []), reveals.get(oid), min_viewers()),
                    "events": flag_stats(e_rows.get(oid, []), clicks)})
        if oid in joint:
            out[-1]["funnel"] = funnel_stats(joint[oid], reveals.get(oid))
    result: dict = {"period": label}
    if camps:
        # the whole campaign at once, every offer in it together; first, so the 14 000-char clip of a tool result
        # (agent._clip_json) never cuts it off behind the per-offer details
        rows_all = [r for oid in top for r in t_rows.get(oid, [])]
        result["campaign_ids"] = camps
        result["all_offers_time_on_page"] = time_stats(rows_all, sum(int(r.get("clicks") or 0) for r in stats))
    result.update({"offers": out, "data_since": SINCE})
    return {**result,
            "how_to_read": "avg_sec_all_clicks считает ушедших до 5 с как 0; left_under_5s_pct включает клики без пикселя. "
                           "Проценты событий от всех кликов оффера за период; видео и форма собираются с 24.09.2026, "
                           "поэтому за периоды до этой даты их нет. У VSL форма скрыта до секунды оффера reveal_sec, "
                           "поэтому form_seen_pct у VSL ограничен долей дошедших до оффера (reached_reveal_pct). "
                           "time_on_page.ordered: время тех, кто оставил заявку (любой статус), avg_sec и median_sec по "
                           "with_time заявкам, у которых пиксель записал время; time_on_page.approved: то же по апрувам."}

"""Deterministic texts for commands, the morning digest, alerts and scheduled reports (no AI involved)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import access, actions, analytics, db, fbtool, keitaro
from . import semantics as sem
from .tg_format import details_block, esc, fmt_time_samara, header, section

ICON = {"bad": "🔴", "warn": "🟠", "info": "🔵"}


def _delta(v) -> str:
    if v is None:
        return ""
    sign = "+" if v > 0 else ""
    return f" ({sign}{sem.fmt_num(v, 0 if abs(v) >= 10 else 1)}%)"


def _pp(v) -> str:
    if v is None:
        return ""
    sign = "+" if v > 0 else ""
    return f" ({sign}{sem.fmt_num(v, 1)} п.п.)"


async def summary_text(scope: access.Scope, period="yesterday", title: str = "Сводка") -> str:
    s = await analytics.summary(scope, period)
    c, d, pp = s["current"], s["delta_pct"], s["delta_pp"]
    p = s["period"]
    lines = [header('📊', f"{title} за {p['label']}",
                    f"Сравнение с {sem.range_label(*_dates(s['previous']))}"),
             f"Клики <b>{sem.fmt_int(c['clicks'])}{_delta(d['clicks'])}</b> · Лиды <b>{sem.fmt_int(c['conversions'])}"
             f"{_delta(d['conversions'])} · CR {sem.fmt_pct(c['cr'], 2)}",
             f"Продажи {sem.fmt_int(c['sales'])}{_delta(d['sales'])} · апрув {sem.fmt_pct(c['approve'])}"
             f"{_pp(pp['approve'])}",
             f"Доход {sem.fmt_money(c['sale_revenue'])}{_delta(d['sale_revenue'])} · холд {sem.fmt_money(c['lead_revenue'])}"]
    if (c.get("cost") or 0) > 0:
        lines.append(f"Расход {sem.fmt_money(c['cost'])} · профит {sem.fmt_money(c['profit'])} · "
                     f"ROI {sem.fmt_metric('roi', c['roi'])}")
    if s["by_buyer"]:
        lines.append("")
        buyer_lines = []
        for b in s["by_buyer"][:8]:
            if not (b.get("conversions") or 0) and not (b.get("cost") or 0) and (b.get("clicks") or 0) < 100:
                continue
            roi = f", ROI {sem.fmt_metric('roi', b['roi'])}" if b.get("roi") is not None else ""
            buyer_lines.append(f"• {esc(b['buyer'])}: {sem.fmt_int(b['conversions'])} лидов, {sem.fmt_int(b['sales'])} прод., "
                               f"доход {sem.fmt_money(b['sale_revenue'])}{roi}")
        if buyer_lines:
            lines.append(section('По баерам', buyer_lines))
    lines.append(f"<i>Сформировано в {fmt_time_samara(datetime.now(timezone.utc))}</i>")
    return "\n".join(lines)


def _dates(prev: dict):
    from datetime import date
    return date.fromisoformat(prev["from"]), date.fromisoformat(prev["to"])


async def problems_text(scope: access.Scope, problems: list[dict] | None = None) -> str:
    probs = problems if problems is not None else await analytics.find_problems(scope)
    if not probs:
        return header('✅', 'Проблем не найдено', 'Офферы конвертят, лиды идут.')
    lines = [header('⚠️', 'Требует внимания', f"Сигналов: {len(probs)}")]
    for p in probs[:10]:
        lines.append(f"{ICON.get(p['severity'], '•')} <b>{esc(p['title'])}</b>\n"
                     + details_block([esc(p['text'])]))
    if len(probs) > 10:
        lines.append(f"<i>и ещё {len(probs) - 10}</i>")
    return "\n".join(lines)


async def top_text(scope: access.Scope, period="7d") -> str:
    b = await analytics.bundles(scope, period, limit=400)
    rows = [r for r in b["rows"] if (r.get("clicks") or 0) >= analytics.min_clicks()]
    if not rows:
        return "Мало данных для рейтинга связок."
    has_cost = any((r.get("cost") or 0) > 0 for r in rows)
    key = "profit" if has_cost else "sale_revenue"
    best = sorted(rows, key=lambda r: -(r.get(key) or 0))[:5]
    worst = sorted(rows, key=lambda r: (r.get(key) or 0))[:3]
    lines = [f"<b>Связки за {esc(b['period']['label'])}</b>, по {'профиту' if has_cost else 'доходу'}", "", "<b>Лучшие</b>"]
    for r in best:
        lines.append(_bundle_line(r))
    lines += ["", "<b>Худшие</b>"]
    for r in worst:
        lines.append(_bundle_line(r))
    return "\n".join(lines)


def _bundle_line(r: dict) -> str:
    roi = f" · ROI {sem.fmt_metric('roi', r['roi'])}" if r.get("roi") is not None else ""
    return (f"• {esc(r.get('offer') or '?')} <i>({esc(r.get('campaign') or '')})</i>\n"
            f"   {sem.fmt_int(r.get('clicks'))} кл · {sem.fmt_int(r.get('conversions'))} лидов "
            f"({sem.fmt_pct(r.get('cr'), 2)}) · {sem.fmt_int(r.get('sales'))} прод · "
            f"{sem.fmt_money(r.get('sale_revenue'))}{roi}")


def fb_text() -> str:
    if not fbtool.enabled():
        return "FBTool не подключён."
    ov = fbtool.account_overview()
    lines = [f"<b>Аккаунты FB</b>: работают {ov['active']} из {ov['total']}"]
    bad: dict[str, int] = {}
    for a in ov["accounts"]:
        if not a["active"]:
            bad[a["status_label"]] = bad.get(a["status_label"], 0) + 1
    for k, v in sorted(bad.items(), key=lambda x: -x[1]):
        lines.append(f"• {esc(k)}: {v}")
    y = str(sem.today() - timedelta(days=1))
    t = str(sem.today())
    sp = db.q("SELECT day, ROUND(SUM(spend),2) AS s FROM fb_stats WHERE day IN (?, ?) GROUP BY day", (y, t))
    spend = {r["day"]: r["s"] for r in sp}
    lines.append(f"Расход FB: вчера {sem.fmt_money(spend.get(y, 0))}, сегодня {sem.fmt_money(spend.get(t, 0))}")
    if ov["ad_issues"]:
        lines.append(f"⚠️ Объявлений с проблемами модерации: {len(ov['ad_issues'])}")
        for i in ov["ad_issues"][:5]:
            lines.append(f"   • {esc(i['name'])} ({esc(i['effective_status'])}), {esc(i.get('ad_account_name') or '')}")
    q = ov["quota"]
    lines.append(f"<i>Обновлено {esc(_ago(db.get_setting('fb_stats_synced_at', '')))}, запросов FBTool осталось "
                 f"{q['left']} из {q['limit']}</i>")
    return "\n".join(lines)


def _ago(ts: str) -> str:
    if not ts:
        return "ещё не обновлялось"
    from datetime import datetime, timezone
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ts
    m = int((datetime.now(timezone.utc) - dt).total_seconds() // 60)
    if m < 1:
        return "только что"
    if m < 60:
        return f"{m} мин назад"
    return f"{m // 60} ч {m % 60} мин назад"


async def actions_text(scope: access.Scope) -> str:
    rows = actions.recent(scope, 8)
    if not rows:
        return "Изменений через KT Pilot ещё не было."
    lines = ["<b>Последние изменения</b>"]
    for a in rows:
        who = access.display_name(access.get_user(a["applied_by"] or a["created_by"])) if (a["applied_by"] or a["created_by"]) else "KT Pilot"
        lines.append(f"• {esc(a['title'])}\n   <i>{esc(actions.STATUS_LABELS.get(a['status'], a['status']))}, "
                     f"{esc(who)}, {esc(_local(a['applied_at'] or a['created_at']))}</i>")
    return "\n".join(lines)


def _local(ts: str) -> str:
    from datetime import datetime, timezone
    try:
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(sem.tz())
        return f"{dt:%d.%m %H:%M}"
    except (TypeError, ValueError):
        return ts or ""


async def morning_text() -> str:
    scope = access.Scope(0, "owner")
    text = await summary_text(scope, "yesterday", "Утренняя сводка")
    probs = await analytics.find_problems(scope)
    if probs:
        text += "\n\n" + await problems_text(scope, probs[:5])
    if fbtool.enabled():
        changed = db.q("SELECT name, status, prev_status FROM fb_accounts WHERE prev_status='1' AND status!='1'")
        if changed:
            text += "\n\n<b>Аккаунты FB, которые отвалились</b>"
            for a in changed[:8]:
                text += f"\n• {esc(a['name'])}: {esc(fbtool.status_label(a['status']))}"
    return text


async def report_text(spec: dict, title: str, scope: access.Scope) -> str:
    dims = spec.get("dims") or []
    res = await analytics.run_report(scope, dims, spec.get("period") or "yesterday", spec.get("filters"),
                                     spec.get("sort_by") or "clicks", spec.get("sort_dir") or "desc", 12)
    lines = [header('📊', title, res['period']['label'])]
    rows = []
    for i, r in enumerate(res["rows"], 1):
        name = " / ".join(str(r.get(d + "_label")) for d in dims) or "Итого"
        roi = f" · ROI {sem.fmt_metric('roi', r['roi'])}" if r.get("roi") is not None else ""
        rows.append(f"{i}. <b>{esc(name)}</b>\n   {sem.fmt_int(r.get('clicks'))} кл · "
                    f"{sem.fmt_int(r.get('conversions'))} лидов ({sem.fmt_pct(r.get('cr'), 2)}) · "
                    f"{sem.fmt_int(r.get('sales'))} прод · {sem.fmt_money(r.get('sale_revenue'))}{roi}")
    if rows:
        lines.append(details_block(rows))
    else:
        lines.append('Данных за выбранный период нет.')
    t = res["total"]
    lines.append(f"<b>Итого:</b> {sem.fmt_int(t.get('clicks'))} кл · {sem.fmt_int(t.get('conversions'))} лидов · "
                 f"{sem.fmt_int(t.get('sales'))} прод · {sem.fmt_money(t.get('sale_revenue'))}")
    lines.append(f"<i>Сформировано в {fmt_time_samara(datetime.now(timezone.utc))}</i>")
    return "\n".join(lines)


__all__ = ["summary_text", "problems_text", "top_text", "fb_text", "actions_text", "morning_text", "report_text",
           "keitaro"]

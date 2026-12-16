"""Team vocabulary: Keitaro fields in human words, metric definitions, formatting, periods."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import config

# key -> (Keitaro dimension, label, filter field)
DIMENSIONS: dict[str, tuple[str, str, str]] = {
    "buyer": ("campaign_group", "Баер", "campaign_group_id"),
    "campaign": ("campaign", "Кампания", "campaign_id"),
    "campaign_id": ("campaign_id", "ID кампании", "campaign_id"),
    "stream": ("stream", "Поток", "stream_id"),
    "stream_id": ("stream_id", "ID потока", "stream_id"),
    "offer": ("offer", "Оффер", "offer_id"),
    "offer_id": ("offer_id", "ID оффера", "offer_id"),
    "network": ("affiliate_network", "Партнёрка", "affiliate_network_id"),
    "landing": ("landing", "Лендинг", "landing_id"),
    "country": ("country", "Гео", "country_code"),
    "region": ("region", "Регион", "region"),
    "city": ("city", "Город", "city"),
    "device": ("device_type", "Устройство", "device_type"),
    "os": ("os", "ОС", "os"),
    "os_version": ("os_version", "Версия ОС", "os_version"),
    "browser": ("browser", "Браузер", "browser"),
    "model": ("device_model", "Модель", "device_model"),
    "isp": ("isp", "Провайдер", "isp"),
    "connection": ("connection_type", "Тип связи", "connection_type"),
    "placement": ("sub_id_3", "Плейсмент", "sub_id_3"),
    "fb_campaign": ("sub_id_2", "Кампания FB", "sub_id_2"),
    "buyer_tag": ("sub_id_4", "Метка баера", "sub_id_4"),
    "adset_ad": ("sub_id_5", "Адсет_объявление", "sub_id_5"),
    "ad_id": ("sub_id_6", "ID объявления", "sub_id_6"),
    "pixel": ("sub_id_8", "Пиксель", "sub_id_8"),
    "site": ("sub_id_9", "Площадка FB", "sub_id_9"),
    "domonetka": ("sub_id_10", "Домонетка", "sub_id_10"),
    "fb_campaign_id": ("ad_campaign_id", "ID кампании FB", "ad_campaign_id"),
    "adset_id": ("external_id", "ID адсета", "external_id"),
    "ad_name": ("creative_id", "Название объявления", "creative_id"),
    "source": ("source", "Источник", "source"),
    "day": ("day", "День", "day"),
    "hour": ("hour", "Час", "hour"),
    "day_hour": ("day_hour", "День и час", "day_hour"),
    "week": ("week", "Неделя", "week"),
    "month": ("month", "Месяц", "month"),
    "weekday": ("weekday", "День недели", "weekday"),
}
KEITARO_TO_KEY = {v[0]: k for k, v in DIMENSIONS.items()}

# Raw measures always requested from Keitaro.
RAW_MEASURES = ["clicks", "campaign_unique_clicks", "conversions", "leads", "sales", "rejected",
                "sale_revenue", "lead_revenue", "revenue", "cost", "bots"]

METRICS: dict[str, tuple[str, str]] = {
    # key: (label, kind)  kind: int | money | pct | ratio
    "clicks": ("Клики", "int"),
    "campaign_unique_clicks": ("Уники", "int"),
    "conversions": ("Лиды", "int"),
    "leads": ("В ожидании", "int"),
    "sales": ("Продажи", "int"),
    "rejected": ("Отклонено", "int"),
    "sale_revenue": ("Доход", "money"),
    "lead_revenue": ("Холд", "money"),
    "revenue": ("Доход+холд", "money"),
    "forecast": ("Прогноз дохода", "money"),
    "cost": ("Расход", "money"),
    "profit": ("Профит", "money"),
    "roi": ("ROI", "pct"),
    "cr": ("CR", "pct"),
    "approve": ("Апрув", "pct"),
    "approve_decided": ("Апрув обработанных", "pct"),
    "epc": ("EPC", "money"),
    "cpa": ("Цена лида", "money"),
    "cps": ("Цена продажи", "money"),
    "bots": ("Боты", "int"),
    "bot_share": ("Доля ботов", "pct"),
}

METRIC_HELP = {
    "conversions": "все конверсии: в ожидании + продажи + отклонено",
    "leads": "конверсии в статусе lead, ещё не обработаны",
    "sales": "конверсии в статусе sale (апрув)",
    "sale_revenue": "выплата за продажи (подтверждённый доход)",
    "lead_revenue": "выплата, записанная на лиды в ожидании",
    "forecast": "доход + холд × апрув обработанных",
    "cost": "расход, записанный в трекер",
    "profit": "доход − расход",
    "roi": "профит / расход",
    "cr": "лиды / клики",
    "approve": "продажи / лиды",
    "approve_decided": "продажи / (продажи + отклонено)",
    "epc": "доход / клики",
}

PLACEMENTS = {
    "Instagram_Reels": "IG Reels", "Instagram_Feed": "IG Лента", "Instagram_Stories": "IG Stories",
    "Instagram_Explore": "IG Интересное", "Instagram_Explore_Grid_Home": "IG Интересное (сетка)",
    "Instagram_Search": "IG Поиск", "Instagram_Profile_Feed": "IG Профиль", "Instagram_Profile_Reels": "IG Reels в профиле",
    "an": "Audience Network", "Audience_Network": "Audience Network",
    "Facebook_Mobile_Feed": "FB Лента (моб.)", "Facebook_Desktop_Feed": "FB Лента (ПК)",
    "Facebook_Mobile_Reels": "FB Reels", "Facebook_Stories": "FB Stories", "Facebook_Profile_Feed": "FB Профиль",
    "Facebook_Right_Column": "FB Правая колонка", "Facebook_Marketplace": "FB Marketplace",
    "Facebook_Instream_Video": "FB In-stream видео", "Facebook_Search_Results": "FB Поиск",
    "Facebook_Notification": "FB Уведомления", "Facebook_Video_Feeds": "FB Видеолента",
    "Messenger_Inbox": "Messenger", "Messenger_Stories": "Messenger Stories",
    "Threads_Feed": "Threads", "Whatsapp_Status": "WhatsApp Статус", "Others": "Другие",
    "": "Не передан", "{{placement}}": "Макрос не подставился",
}
SITES = {"fb": "Facebook", "ig": "Instagram", "an": "Audience Network", "msg": "Messenger", "th": "Threads",
         "wa": "WhatsApp", "": "Не передано", "{{site_source_name}}": "Макрос не подставился"}


def tz() -> ZoneInfo:
    return ZoneInfo(config.settings.tz)


def today() -> date:
    return datetime.now(tz()).date()


def human_value(dim_key: str, value) -> str:
    v = "" if value is None else str(value)
    if dim_key == "placement":
        return PLACEMENTS.get(v, v.replace("_", " "))
    if dim_key == "site":
        return SITES.get(v, v)
    if v == "" or v == "None":
        return "Без группы" if dim_key == "buyer" else "Не передано"
    if "{{" in v:
        return "Макрос не подставился"
    return v


# ---------------------------------------------------------------- periods

PRESETS = {
    "today": "Сегодня", "yesterday": "Вчера", "3d": "3 дня", "7d": "7 дней", "10d": "10 дней",
    "14d": "14 дней", "30d": "30 дней", "this_month": "Этот месяц", "last_month": "Прошлый месяц",
}


def period_range(period) -> tuple[date, date, str]:
    """period: preset string, 'Nd', or {'from': 'YYYY-MM-DD', 'to': 'YYYY-MM-DD'} -> (from, to, label)."""
    t = today()
    if isinstance(period, dict):
        f = _parse_date(period.get("from")) or t
        to = _parse_date(period.get("to")) or t
        if to < f:
            f, to = to, f
        return f, to, f"{f:%d.%m}-{to:%d.%m}"
    p = (period or "7d").strip().lower()
    if p == "today":
        return t, t, "Сегодня"
    if p == "yesterday":
        y = t - timedelta(days=1)
        return y, y, "Вчера"
    if p == "this_month":
        return t.replace(day=1), t, "Этот месяц"
    if p == "last_month":
        last = t.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last, "Прошлый месяц"
    m = re.fullmatch(r"(\d{1,3})\s*d", p)
    if m:
        n = max(1, min(int(m.group(1)), 256))
        return t - timedelta(days=n - 1), t, f"{n} дн."
    return t - timedelta(days=6), t, "7 дн."


def previous_range(f: date, to: date) -> tuple[date, date]:
    n = (to - f).days + 1
    return f - timedelta(days=n), f - timedelta(days=1)


def _parse_date(s) -> date | None:
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def range_label(f: date, to: date) -> str:
    if f == to:
        return f"{f:%d.%m.%Y}"
    return f"{f:%d.%m}-{to:%d.%m.%Y}"


# ---------------------------------------------------------------- formatting (ru)

NBSP = " "


def fmt_int(v) -> str:
    try:
        return f"{int(round(float(v))):,}".replace(",", NBSP)
    except (TypeError, ValueError):
        return "·"


def fmt_num(v, digits: int = 2) -> str:
    try:
        s = f"{float(v):,.{digits}f}"
    except (TypeError, ValueError):
        return "·"
    return s.replace(",", NBSP).replace(".", ",")


def fmt_money(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "·"
    sign = "-" if f < 0 else ""
    f = abs(f)
    if f < 0.0005:
        return "$0"
    if f >= 100:
        return f"{sign}${fmt_int(f)}"
    if f >= 1:
        return f"{sign}${fmt_num(f, 2)}"
    return f"{sign}${fmt_num(f, 3)}"


def fmt_pct(v, digits: int = 1) -> str:
    if v is None:
        return "·"
    try:
        return f"{fmt_num(float(v), digits)}%"
    except (TypeError, ValueError):
        return "·"


def fmt_metric(key: str, v) -> str:
    kind = METRICS.get(key, ("", "int"))[1]
    if v is None:
        return "·"
    if kind == "int":
        return fmt_int(v)
    if kind == "money":
        return fmt_money(v)
    if kind == "pct":
        return fmt_pct(v, 0 if key == "roi" and abs(float(v)) >= 100 else 1)
    return fmt_num(v)


def dictionary_text() -> str:
    """Compact vocabulary for the system prompt."""
    dims = ", ".join(f"{k} ({v[1]})" for k, v in DIMENSIONS.items())
    mets = "; ".join(f"{k} = {METRICS[k][0]}" + (f" ({METRIC_HELP[k]})" if k in METRIC_HELP else "")
                     for k in METRICS)
    return f"Группировки: {dims}.\nПоказатели: {mets}."

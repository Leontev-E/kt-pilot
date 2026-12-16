"""The buyer's brief as code: when an ad set is stopped, held, started again, copied or deleted.

Every threshold comes from `zaliv.md`. Two things matter about how this is written. First, Keitaro is the source
of truth for leads, approves, revenue, profit and ROI - Facebook is only asked for the spend and the statuses, and
an ad set is never stopped because Facebook shows no lead while the tracker has one (п. 3). Second, the decisions
here are carried out by the autopilot: since 2026-10-10 the owner wants the brief's actions done without asking
(«больше свободы и автоматизации без вопросов ко мне»), so `auto_actions` lists stopping and starting ad sets and
ads and pausing a campaign. Deleting is not among them: it cannot be undone, so it still waits for «Да» (asked at
23:00, done at 03:00). An action taken out of `auto_actions` (setting `fb_rules`) goes back to waiting for «Да».

`decide` is a pure function of one ad set's figures, so the brief can be tested rather than hoped about.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .tg_format import details_block, esc, header, human_error, section

# ---------------------------------------------------------------- thresholds (п. 2, 6, 8-17)

DEFAULTS = {
    # п. 8: spent this much without a single lead in Keitaro. The brief says $0.70; the owner lowered it to $0.60 on
    # 2026-10-10 because FBTool's spend lags and the stops landed at $0.80-1.17 - at $0.60 they land near $0.70
    "spend_no_leads": 0.60,
    # the owner's rule of 2026-10-10, beyond the brief: a working ad set that spends this much in one day (МСК)
    # without a single lead that day stops until 00:00 - 12 dost_fee spent $6.26 that way at a lifetime CPL of $1.14.
    # 0 switches it off
    "day_spend_no_leads": 5.0,
    "max_cpl": 1.50,                 # п. 2, 9: a hooked ad set keeps CPL at or under this
    "keep_profitable_over_cpl": True, # Legacy exception; owners can toggle it per preset.
    "min_leads_before_eval": 11,     # п. 12: hold a hooked ad set until at least this many leads
    "leads_without_approve": 13,     # п. 12: this many leads and no approve -> pause the ad
    "wait_days_no_approve": 4,       # п. 12-13: full days to wait for an approve
    "wait_days_copies_failed": 3,    # п. 16-18: full days after ten unprofitable copies
    "max_test_copies": 10,           # п. 16: test copies allowed while nothing is profitable yet
    "max_unprofitable_streak": 10,   # п. 17: consecutive unprofitable copies that stop duplication
    "budget_min": 10.0,              # п. 6: $10-15 a day per ad set, ABO
    "budget_max": 15.0,
    "target_cpl": 3.0,               # п. 6: cost cap per lead (Uzbekistan)
    # done without «Да»: stopping an ad set since 2026-10-07, the other reversible actions since 2026-10-10
    "auto_actions": ["stop_adset", "start_adset", "stop_ad", "start_ad", "stop_campaign"],
    # owner, 2026-10-16: an ad set that spent without a single lead (Keitaro and Facebook) and no approve is queued for
    # the 03:00 deletion without asking; one with leads is still asked about
    "auto_delete_no_leads": True,
    # owner, 2026-10-16: a campaign with an ad set in profit gets its 14:00 copies switched on by itself
    "auto_duplication": True,
    # Enabled only by a scoped per-Keitaro-campaign override (owner, 2026-10-30).
    "profit_hold_enabled": False,
    "profit_hold_min_leads": 13,
    "profit_hold_hours": 72,
    "profit_hold_account": "",
    "profit_hold_ad_account": "",
}
NEVER_AUTO = {"delete_adset"}        # п. 11: an ad set with leads is never deleted without a person's «Да»
# stages an ad set moves through; `stage` is only ever changed by the engine
NEW, HOOKED, WAIT_APPROVE, WAIT_COPIES, TO_DELETE, DELETED, STOPPED, DAY_PAUSED = (
    "new", "hooked", "wait_approve", "wait_copies", "to_delete", "deleted", "stopped", "day_paused")
DAY_RULE = "доп. правило"           # the rule label of the day stop: not a paragraph of the brief
WAIT_PROFIT = "wait_profit"
ACTIVE_STATUSES = {"ACTIVE"}


@dataclass
class AdsetView:
    """One ad set as both systems see it, plus what we remember about it."""
    adset_id: str
    name: str = ""
    account: str = ""
    ad_account: str = ""
    campaign_id: str = ""
    campaign_name: str = ""
    status: str = "ACTIVE"           # the ad set's effective status in Facebook
    ad_status: str = "ACTIVE"        # its ad's effective status: п. 10 keeps a paused ad paused
    spend: float = 0.0               # Facebook, lifetime of the ad set
    leads_fb: int = 0                # what Facebook reports, for the mismatch note of п. 3
    leads: int = 0                   # Keitaro conversions - the number every rule uses
    sales: int = 0                   # approves
    revenue: float = 0.0             # confirmed income
    stage: str = NEW
    ad_paused_at: str = ""           # when the ad was paused by п. 12 / п. 16-17
    wait_until: str = ""
    unprofitable_streak: int = 0
    test_copies: int = 0
    dup_enabled: bool = False
    is_copy: bool = False
    bundle: str = ""                 # the original ad set this one belongs to
    daily_budget: float = 0.0
    leads_at_stop: int = 0           # Keitaro leads when the autopilot last stopped it: п. 9 restarts on new ones only
    spend_today: float = 0.0         # since 00:00 МСК: lifetime spend now minus at the last check before midnight
    leads_today: int = 0             # Keitaro leads since 00:00 МСК, the same way
    campaign_status: str = "ACTIVE" # parent's own switch; CAMPAIGN_PAUSED is not an ad-set-level pause

    @property
    def parent_blocked(self) -> bool:
        return (self.status.upper() == "CAMPAIGN_PAUSED"
                or str(getattr(self, "effective", "")).upper() == "CAMPAIGN_PAUSED"
                or bool(self.campaign_status and self.campaign_status.upper() != "ACTIVE"))

    @property
    def blocked_reason(self) -> str:
        if not self.parent_blocked:
            return ""
        status = self.campaign_status if self.campaign_status and self.campaign_status.upper() != "ACTIVE" else "PAUSED"
        return f"Родительская кампания {self.campaign_id}: {status}. Дочерние объекты сохранены; проверьте кампанию вручную."

    @property
    def cpl(self) -> float | None:
        return round(self.spend / self.leads, 3) if self.leads else None

    @property
    def profit(self) -> float:
        return round(self.revenue - self.spend, 2)

    @property
    def roi(self) -> float | None:
        return round((self.revenue - self.spend) / self.spend * 100, 1) if self.spend > 0.009 else None

    @property
    def running(self) -> bool:
        return str(self.status).upper() in ACTIVE_STATUSES

    @property
    def ad_running(self) -> bool:
        return str(self.ad_status).upper() in ACTIVE_STATUSES

    @property
    def profitable(self) -> bool:
        """п. 2: profit above $0 and ROI above 0%."""
        return self.profit > 0 and (self.roi or 0) > 0


@dataclass
class Decision:
    action: str                      # stop_adset | start_adset | stop_ad | start_ad | delete_adset | stop_campaign
    rule: str                        # which paragraph of the brief
    reason: str
    confirm: bool = True             # п. 4: waits for a person, unless the action is in `auto_actions`
    stage: str = ""                  # the stage to move to once it is done
    wait_days: int = 0
    notes: list[str] = field(default_factory=list)


def is_hooked(v: AdsetView, cfg: dict) -> bool:
    cpl = v.cpl
    return bool(v.leads) and cpl is not None and cpl <= cfg["max_cpl"]


def _mismatch(v: AdsetView) -> list[str]:
    """п. 3: a difference between the two systems is reported, and Keitaro wins."""
    if v.leads_fb != v.leads:
        return [f"Лиды расходятся: Meta {v.leads_fb}, Keitaro {v.leads}. В расчётах Keitaro."]
    return []


def _days_passed(since: str, now: datetime, days: int) -> bool:
    """Full days, as the brief says: four full days after the pause, not 96 hours."""
    if not since:
        return False
    try:
        start = datetime.fromisoformat(since.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return False
    return (now.date() - start.date()).days >= days


def decide(v: AdsetView, cfg: dict | None = None, now: datetime | None = None,
           review: bool = False) -> Decision | None:
    """What the brief says to do with this ad set right now, or None to leave it alone.

    Deleting a stopped ad set (п. 8, 9, 11) is only asked about in the evening review (`review=True`): an ad set
    stopped half an hour ago has not had its chance at a late lead, and п. 8 keeps it a candidate for the 03:00
    window rather than for the next check.
    """
    c = {**DEFAULTS, **(cfg or {})}
    d = _decide(v, c, now or datetime.now(), review)
    if d:
        d.confirm = d.action in NEVER_AUTO or d.action not in set(c.get("auto_actions") or [])
        if d.action == "delete_adset" and c.get("auto_delete_no_leads") and no_leads(v):
            d.confirm = False
    return d


def no_leads(v: AdsetView) -> bool:
    """Nothing came of it at all: no lead in Keitaro, none in Facebook, no approve."""
    return not v.leads and not v.leads_fb and not v.sales


def in_profit(v: AdsetView) -> bool:
    """An approve and money made: such an ad set is kept whatever its CPL (owner, 2026-10-16 - 11___120 with an
    approve and $18 profit was put up for deletion over a CPL of $1.65)."""
    return v.sales >= 1 and v.profitable


def strict_cpl_exceeded(v: AdsetView, cfg: dict) -> bool:
    """A current hard CPL ceiling uses the unrounded ratio, irrespective of profit."""
    return (cfg.get('keep_profitable_over_cpl',True) is False
            and (cfg.get('_rule_modes') or {}).get('stop_cpl')!='off'
            and v.leads>=int(cfg.get('min_leads_before_eval') or 1)
            and v.leads>0 and v.spend>float(cfg['max_cpl'])*v.leads)


COPY_SETUP_FAILED = "copy_setup_failed"


def _decide(v: AdsetView, c: dict, now: datetime, review: bool) -> Decision | None:
    if getattr(v,'scheduled_pending',False):
        return None
    if v.stage == WAIT_PROFIT:
        return None  # Its persisted 72-hour lifecycle is handled by profit_hold, never by the legacy restarts.
    if v.parent_blocked:
        return None
    # An incompletely prepared copy needs an operator; no automatic restart can make it safe.
    if v.stage == COPY_SETUP_FAILED:
        return None
    notes = _mismatch(v)
    modes = c.get('_rule_modes') or {}
    active = lambda key: modes.get(key) != 'off'

    if strict_cpl_exceeded(v,c):
        if v.running:
            return Decision('stop_adset','9',f"Общий CPL ${v.cpl} выше ${c['max_cpl']:.2f} при {v.leads} лидах; исключение по прибыли выключено",
                            stage=STOPPED,notes=notes)
        if review and v.stage in (NEW,HOOKED,STOPPED) and not in_profit(v) and active('delete_stopped'):
            return Decision('delete_adset','11',f"CPL ${v.cpl} выше ${c['max_cpl']:.2f}, лидов {v.leads}",stage=TO_DELETE,notes=notes)
        return None  # Profit or a late approve cannot override the current hard ceiling.

    # п. 13 / п. 18: the ad is paused and we are waiting for an approve
    if v.stage in (WAIT_APPROVE, WAIT_COPIES) and not v.ad_running:
        if v.ad_status in ('UNKNOWN','DELETED','ARCHIVED'):
            return None
        days = c["wait_days_no_approve"] if v.stage == WAIT_APPROVE else c["wait_days_copies_failed"]
        if v.sales >= 1 and v.profitable and active('resume'):
            return Decision("start_ad", "13", "Появился апрув, связка в плюсе: "
                            f"апрувов {v.sales}, доход ${v.revenue:.2f}, прибыль ${v.profit:.2f}, "
                            f"ROI {v.roi}%", stage=HOOKED, notes=notes)
        if v.sales >= 1:
            return None          # п. 13: approve but still unprofitable - nothing happens, we wait
        if _days_passed(v.ad_paused_at, now, days) and active('delete_stopped' if v.stage == WAIT_APPROVE else 'expired_copies'):
            if v.stage == WAIT_APPROVE:
                return Decision("delete_adset", "13", f"{days} дня без апрува после {v.leads} лидов",
                                stage=TO_DELETE, notes=notes)
            return Decision("stop_campaign", "18", "10 последовательных копий не вышли в прибыль, "
                            f"апрува за {days} дня нет", notes=notes)
        return None

    # the day stop (owner, 2026-10-10): it waits for 00:00 (п. 10), or for a lead today, and is never a deletion
    if v.stage == DAY_PAUSED and not v.running:
        if v.leads_today and is_hooked(v, c) and active('resume'):
            return Decision("start_adset", DAY_RULE, f"Пришёл лид за сегодня: лидов за день {v.leads_today}, "
                            f"CPL ${v.cpl} - в пределах ${c['max_cpl']:.2f}", stage=HOOKED, notes=notes)
        return None

    # п. 8: spent the threshold and Keitaro has no lead at all
    if not v.leads and v.spend >= c["spend_no_leads"] and active('stop_no_results'):
        if v.running:
            return Decision("stop_adset", "8", f"Расход достиг ${v.spend:.2f}. В Keitaro лидов нет",
                            stage=STOPPED, notes=notes)
        if review and active('delete_stopped'):
            return Decision("delete_adset", "11", f"Расход ${v.spend:.2f} без лидов, запоздалых лидов нет",
                            stage=TO_DELETE, notes=notes)
        return None

    # п. 8, 9: leads arrived after the ad set was stopped. п. 9 asks for *additional* leads: an ad set stopped at a
    # CPL of $1.52 must not be offered back at $1.49 because FBTool re-read the spend a few cents lower (2026-10-08)
    if v.leads and not v.running and v.stage in (NEW, HOOKED, STOPPED) and active('resume'):
        if in_profit(v):
            return Decision("start_adset", "8/9", f"Адсет в плюсе: апрувов {v.sales}, доход ${v.revenue:.2f}, "
                            f"прибыль ${v.profit:.2f}, ROI {v.roi}% - CPL ${v.cpl} не повод держать его на паузе",
                            stage=HOOKED, notes=notes)
        if is_hooked(v, c) and v.leads > v.leads_at_stop:
            return Decision("start_adset", "8/9", f"Появились лиды: {v.leads}, CPL ${v.cpl} - в пределах "
                            f"${c['max_cpl']:.2f}", stage=HOOKED, notes=notes)
        if review:
            why = (f"CPL ${v.cpl} выше ${c['max_cpl']:.2f}, лидов {v.leads}" if not is_hooked(v, c) else
                   f"после остановки новых лидов нет: лидов {v.leads}, CPL ${v.cpl}")
            return Decision("delete_adset", "11", why, stage=TO_DELETE, notes=notes)
        return None

    # п. 9: has leads but they cost too much - unless they already pay for themselves
    if (v.leads and not is_hooked(v, c) and v.running and not in_profit(v) and active('stop_cpl')
            and (not modes or v.leads >= c['min_leads_before_eval'])):
        return Decision("stop_adset", "9", f"CPL ${v.cpl} выше ${c['max_cpl']:.2f} при {v.leads} лидах",
                        stage=STOPPED, notes=notes)

    # the day stop: a working ad set burning money today without a single lead today, whatever its lifetime CPL says
    day = float(c.get("day_spend_no_leads") or 0)
    if day and v.running and v.leads and not v.leads_today and v.spend_today >= day and active('day_stop'):
        return Decision("stop_adset", DAY_RULE, f"За сегодня потрачено ${v.spend_today:.2f}, лидов за день нет "
                        f"(за всё время CPL ${v.cpl}). Пауза до 00:00", stage=DAY_PAUSED, notes=notes)

    # п. 12: hooked, enough leads, still no approve
    if is_hooked(v, c) and v.leads >= c["leads_without_approve"] and not v.sales and v.ad_running and active('no_approve'):
        return Decision("stop_ad", "12", f"{v.leads} лидов без апрува, CPL ${v.cpl}",
                        stage=WAIT_APPROVE, wait_days=c["wait_days_no_approve"], notes=notes)

    # п. 17: ten copies in a row brought nothing. A copy that is itself in profit is not one of them.
    if v.unprofitable_streak >= c["max_unprofitable_streak"] and v.ad_running and not in_profit(v) and active('copies_failed'):
        return Decision("stop_ad", "17", f"{v.unprofitable_streak} копий подряд без прибыли",
                        stage=WAIT_COPIES, wait_days=c["wait_days_copies_failed"], notes=notes)

    return None


NEAR_NO_LEADS = 0.5      # share of the п. 8 threshold already spent
NEAR_CPL = 0.7           # share of the п. 9 CPL limit already reached


def near_stop(v: AdsetView, cfg: dict | None = None) -> bool:
    """A running ad set close to a п. 8 or п. 9 stop, so the next check should come sooner.

    FBTool's spend lags behind Facebook: on 2026-10-07 one ad set read $0.54 at a check and $1.00 three minutes
    later, and with checks half an hour apart the $0.70 stops landed at $0.99-1.62.
    """
    c = {**DEFAULTS, **(cfg or {})}
    if not v.running or v.parent_blocked:
        return False
    if not v.leads:
        return v.spend >= c["spend_no_leads"] * NEAR_NO_LEADS
    day = float(c.get("day_spend_no_leads") or 0)
    if day and not v.leads_today and v.spend_today >= day * NEAR_CPL:
        return True
    return v.spend >= c["max_cpl"] * v.leads * NEAR_CPL


# ---------------------------------------------------------------- п. 14-17: who gets copied at 14:00

def copy_candidates(views: list[AdsetView], cfg: dict | None = None) -> dict:
    """The ad sets worth duplicating today, strongest first, and why the others were left out.

    п. 14: only ad sets with leads in Keitaro and a CPL at or under the limit. Profitable ones come before the
    hooked-but-unapproved. п. 16: while nothing is profitable yet a bundle may have at most ten test copies.
    Copies are candidates too («анализирует исходные адсеты и ранее созданные копии»): on 2026-10-09 the only
    profitable ad set was a copy and 14:00 copied its unprofitable original instead.
    """
    c = {**DEFAULTS, **(cfg or {})}
    eligible, skipped = [], []
    for v in views:
        if getattr(v,'scheduled_pending',False):
            skipped.append({'adset_id':v.adset_id,'why':'Источник ещё ожидает запланированного запуска'})
            continue
        if v.parent_blocked:
            skipped.append({"adset_id": v.adset_id, "why": v.blocked_reason})
            continue
        if v.stage == COPY_SETUP_FAILED:
            skipped.append({"adset_id": v.adset_id, "why": "ошибка подготовки копии - нужна ручная проверка"})
            continue
        if not v.dup_enabled:
            continue
        if not v.ad_running or v.stage in (WAIT_APPROVE, WAIT_COPIES, WAIT_PROFIT, TO_DELETE, DELETED):
            skipped.append({"adset_id": v.adset_id,
                            "why": "объявление остановлено или связка ждёт апрув/удаление - копирование отложено"})
            continue
        if not v.leads:
            skipped.append({"adset_id": v.adset_id, "why": "нет лидов в Keitaro"})
            continue
        if not is_hooked(v, c):
            skipped.append({"adset_id": v.adset_id, "why": f"CPL ${v.cpl} выше ${c['max_cpl']:.2f}"})
            continue
        eligible.append(v)

    # п. 16 is per bundle (an ad set and its copies): another bundle's profit does not lift this one's ten-copy limit
    profitable = {v.bundle or v.adset_id for v in views if v.dup_enabled and v.profitable}
    chosen = []
    for v in sorted(eligible, key=_strength, reverse=True):
        if (v.bundle or v.adset_id) not in profitable and v.test_copies >= c["max_test_copies"]:
            skipped.append({"adset_id": v.adset_id,
                            "why": f"{v.test_copies} тестовых копий без прибыли - дублирование связки остановлено"})
            continue
        if v.unprofitable_streak >= c["max_unprofitable_streak"]:
            skipped.append({"adset_id": v.adset_id,
                            "why": f"{v.unprofitable_streak} копий подряд без прибыли"})
            continue
        chosen.append(v)
    return {"chosen": chosen, "skipped": skipped, "only_tests": not profitable, "profitable_bundles": profitable}


def _strength(v: AdsetView) -> tuple:
    """п. 14: profit, then ROI, then CPL, then approves. Profitable always beats not yet approved."""
    return (1 if v.profitable else 0, v.profit, v.roi or 0, -(v.cpl or 99), v.sales, v.leads)


# ---------------------------------------------------------------- п. 10: midnight restart

def midnight_restarts(views: list[AdsetView]) -> dict:
    """Ad sets to switch on at 00:00, and the ones deliberately left alone.

    п. 10: every ad set paused at the ad set level goes back on without asking. An ad paused at the ad level -
    the four-day wait of п. 12, the three-day wait of п. 18 - stays off, which is the whole point of pausing it
    at that level.
    """
    start, held = [], []
    for v in views:
        if v.parent_blocked:
            held.append({"adset_id": v.adset_id, "why": v.blocked_reason})
            continue
        if v.running:
            continue
        if v.stage == COPY_SETUP_FAILED:
            held.append({"adset_id": v.adset_id, "why": "копия не подготовлена - нужна ручная проверка"})
        elif v.stage == WAIT_PROFIT or getattr(v, 'profit_source_blocked', False):
            held.append({"adset_id": v.adset_id, "why": "пауза до подтверждённого положительного ROI"})
        elif v.stage in (TO_DELETE, DELETED):
            held.append({"adset_id": v.adset_id, "why": "в очереди на удаление"})
        elif not v.ad_running and v.stage in (WAIT_APPROVE, WAIT_COPIES):
            held.append({"adset_id": v.adset_id, "why": "объявление остановлено на уровне объявления, ждём апрув"})
        else:
            start.append(v)
    return {"start": start, "held": held}


# ---------------------------------------------------------------- the message a person answers (п. 5)

ACTION_TITLES = {
    "copy_adset": "??????? ????? ??????",
    "stop_adset": "остановить адсет", "start_adset": "включить адсет",
    "stop_ad": "остановить объявление", "start_ad": "включить объявление",
    "delete_adset": "удалить адсет", "stop_campaign": "остановить кампанию",
}


def proposal_text(v: AdsetView, d: Decision) -> str:
    """п. 5: the exact fields the brief asks for, in its order."""
    action = ACTION_TITLES.get(d.action, d.action)
    fields = _fields(v, d)
    return "\n".join([
        header('📝', 'Нужно подтверждение', f"Предлагаемое действие: {action}"),
        section('Метрики и причина', fields[:1] + fields[5:]),
        details_block(fields[1:5]),
        "Разрешаете выполнить это действие?",
    ])


def report_text(v: AdsetView, d: Decision, result: str, ok: bool, cfg: dict | None = None,
                retry: dict | None = None) -> str:
    """п. 4, 21: an action taken without asking - the same figures as a proposal, then what happened."""
    c = {**DEFAULTS, **(cfg or {})}
    fields = [f.replace("Текущий статус:", "Статус до действия:", 1) for f in _fields(v, d)]
    lines = [header('✅' if ok else '🔴', 'Действие выполнено' if ok else 'Действие не выполнено',
                    f"{ACTION_TITLES.get(d.action, d.action)}: автоматически, без подтверждения"),
             section('Метрики и причина', fields[:1] + fields[5:]),
             details_block(fields[1:5]),
             f"Результат: {esc(result)}"]
    if not ok:
        lines.append(human_error(result))
        if retry and retry.get("manual_required"):
            lines.append(f"Автоматические повторы остановлены после {retry['attempts']} ошибок. Нужна ручная проверка в FBTool.")
        else:
            lines.append("Попробую снова после паузы. Не больше трёх попыток при тех же данных; затем ручная проверка в FBTool.")
    elif d.action == "stop_adset":
        lines.append(f"Дальше: если придёт запоздалый лид и CPL будет не выше ${c['max_cpl']:.2f}, предложу "
                     "включить. Иначе в 23:00 МСК (00:00 Самара) спрошу, удалять ли адсет. "
                     "Удаление только после вашего «Да», в 03:00 МСК (04:00 Самара).")
    return "\n".join(lines)


def _money(x: float) -> str:
    return f"-${-x:.2f}" if x < 0 else f"${x:.2f}"


def _fields(v: AdsetView, d: Decision) -> list[str]:
    lines = [
        f"Кампания: {esc(v.campaign_name or '·')}",
        f"ID кампании: {esc(v.campaign_id or '·')}",
        f"Адсет: {esc(v.name or '·')}",
        f"ID адсета: {esc(v.adset_id)}",
        f"Текущий статус: {esc(v.status)}" + ("" if v.ad_running else " (объявление остановлено)"),
        f"Расход Meta Ads: ${v.spend:.2f}",
        f"Лиды Meta Ads: {v.leads_fb}",
        f"Лиды Keitaro: {v.leads}",
        f"Фактический CPL по Keitaro: {('$%.2f' % v.cpl) if v.cpl is not None else 'нет данных'}",
        f"Апрувы: {v.sales}",
        f"Доход: ${v.revenue:.2f}",
        f"Прибыль: {_money(v.profit)}",
        f"ROI: {str(v.roi) + '%' if v.roi is not None else 'нет данных'}",
        f"Причина действия: {esc(d.reason)}",
    ]
    if d.wait_days:
        lines.append(f"Период ожидания: {d.wait_days} полных дня")
    return lines + [esc(note) for note in d.notes]

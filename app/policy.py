"""One policy boundary for checks, proposals, scheduled actions and copy capacity.

Published configurations are immutable. The current assignment governs permission;
an ongoing waiting cycle retains the terms with which it started.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db, rules as R, rule_presets as P, semantics as sem


def binding(campaign_id: str) -> dict | None:
    return P.effective(campaign_id)


def owner_limits(user_id: int) -> dict:
    return P.get_limits(user_id)


def config_to_rules(config: dict) -> dict:
    c = {**R.DEFAULTS, **config['thresholds']}
    c['auto_delete_no_leads'] = False
    c['auto_duplication'] = bool(config['scaling']['enabled'])
    c['_rule_modes'] = dict(config['rule_modes'])
    return c


def resolve(v: R.AdsetView, legacy: dict) -> dict:
    b = binding(v.campaign_id)
    v.policy_snapshot = b
    if not b:
        return legacy
    c = config_to_rules(b['config'])
    if b['legacy']:
        c.pop('_rule_modes', None)
        # Imported profiles retain the fine-grained switches of the original engine.
        for key in ('auto_actions', 'auto_delete_no_leads', 'auto_duplication',
                    'profit_hold_enabled', 'profit_hold_account', 'profit_hold_ad_account'):
            c[key] = legacy[key]
    state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
    frozen = db.jload(state.get('rule_cycle_config'), {})
    if frozen and state.get('stage') in (R.WAIT_PROFIT, R.WAIT_APPROVE, R.WAIT_COPIES):
        c.update(frozen.get('thresholds', {}))
    current=b['config']['thresholds']
    c['keep_profitable_over_cpl']=current.get('keep_profitable_over_cpl',True)
    if c['keep_profitable_over_cpl'] is False:
        for key in ('max_cpl','min_leads_before_eval'):c[key]=current[key]
    if not b['legacy'] or (frozen and state.get('rule_cycle_version_id') != b['version_id']):
        c.update(profit_hold_account=v.account, profit_hold_ad_account=v.ad_account)
    return c


def authorized(cid: str, b: dict) -> bool:
    return bool(b['owner_id'] and P.can_manage(b['owner_id'], cid))


def context_error(cid: str, b: dict) -> str:
    if b['legacy']:
        return ''
    row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (cid,)) or {}
    context = P.campaign_context(row) if row else {}
    expected = b['config']['context']['currency']
    # Spend and tracker revenue currently share the engine's USD normalization only.
    if expected != 'USD' or context.get('currency') != expected:
        return 'Валюта расхода не подтверждена или не поддерживается для денежных правил'
    return ''


def key_for(d: R.Decision | dict) -> str:
    action, rule = ((d['action'], d.get('rule', '')) if isinstance(d, dict) else (d.action, d.rule))
    if rule == 'ROI / 72 часа':
        return {'stop_ad': 'roi_hold', 'start_ad': 'roi_resume', 'delete_adset': 'roi_expired'}.get(action, 'roi_hold')
    if action.startswith('start'):
        return 'resume'
    if action == 'delete_adset':
        return 'delete_stopped'
    return {'8': 'stop_no_results', '9': 'stop_cpl', R.DAY_RULE: 'day_stop',
            '12': 'no_approve', '17': 'copies_failed', '18': 'expired_copies',
            'copy': 'copy'}.get(rule, 'resume')


def mode(cid: str, key: str, *, decision: R.Decision | dict | None = None) -> str:
    b = binding(cid)
    if not b:
        return 'legacy'
    if b['mode'] != 'auto':
        return b['mode']
    if not authorized(cid, b) or context_error(cid, b):
        return 'blocked'
    result = b['config']['rule_modes'].get(key, 'off')
    limits = owner_limits(b['owner_id'])
    legacy = b['legacy'] and not limits.get('revision')
    if legacy and key == 'copy':
        return 'auto'  # The original manual duplication switch remains authoritative.
    if b['legacy'] and decision is not None and key != 'copy':
        # ROI rule was explicitly authorized as automatic; ordinary legacy decisions
        # already contain their original confirmation requirement.
        result = 'confirm' if (decision.get('confirm', False) if isinstance(decision, dict) else decision.confirm) else 'auto'
    if key in ('delete_stopped', 'roi_expired', 'expired_copies') and not legacy:
        if not limits.get('allow_delete'):
            return 'off'
        if result == 'auto' and not limits.get('allow_auto_delete'):
            result = 'confirm'
    if key == 'copy' and not legacy and not limits.get('allow_copy'):
        return 'off'
    return result


def prepare(v: R.AdsetView, d: R.Decision | None) -> R.Decision | None:
    if d is None:
        return None
    if getattr(d, 'policy_checked', False):
        return d
    b = getattr(v, 'policy_snapshot', None) or binding(v.campaign_id)
    if not b:
        return d
    key = key_for(d)
    d.policy_version_id, d.policy_revision, d.rule_key = b['version_id'], b['assignment_revision'], key
    d.policy_checked = True
    m = mode(v.campaign_id, key, decision=d)
    if b['cycle_handling'] == 'confirm' and v.stage in (R.WAIT_PROFIT, R.WAIT_APPROVE, R.WAIT_COPIES) and d.action != 'stop_ad':
        m = 'confirm' if m == 'auto' else m
    if m not in ('auto', 'confirm', 'legacy'):
        from . import autopilot as A
        A.journal('policy_observation', v, proposed=R.ACTION_TITLES.get(d.action, d.action),
                  reason=d.reason, result=m, rule_key=key)
        if m == 'notify':
            v.policy_notification = (key, d)
        return None
    if m != 'legacy':
        d.confirm = m == 'confirm'
    return d


async def notify(v: R.AdsetView, send: bool) -> None:
    item = getattr(v,'policy_notification',None)
    if not send or not item:
        return
    from . import notifications, telegram
    key,d = item
    stamp_key = f'policy_notice:{v.adset_id}:{key}'
    now = _utc()
    last = db.get_setting(stamp_key)
    if last and now-datetime.fromisoformat(last)<timedelta(hours=3):
        return
    await notifications.send(notifications.targets(v),
        f'ℹ Правило пресета: {telegram.esc(R.ACTION_TITLES.get(d.action,d.action))}\n'
        f'Адсет {telegram.esc(v.adset_id)}: {telegram.esc(d.reason)}\nРежим «Только сообщать»: реклама не изменена.')
    db.set_setting(stamp_key,now.isoformat())


def stamp(pid: str, d: R.Decision) -> None:
    db.exe('UPDATE fb_proposals SET policy_version_id=?,policy_revision=?,rule_key=? WHERE id=?',
           (getattr(d, 'policy_version_id', None), getattr(d, 'policy_revision', None), key_for(d), pid))


def execution_error(p: dict, v: R.AdsetView) -> str:
    campaign = db.one('SELECT managed,deleted_at FROM fb_campaigns WHERE campaign_id=?',(v.campaign_id,))
    if not campaign or not campaign.get('managed') or campaign.get('deleted_at'):
        return 'Кампания больше не находится под управлением автопилота'
    b = binding(v.campaign_id)
    if not b:
        return 'Назначение пресета удалено' if p.get('policy_version_id') else ''
    if p.get('policy_version_id') != b['version_id'] or p.get('policy_revision') != b['assignment_revision']:
        if not (b['legacy'] and b['assignment_revision'] == 1 and not p.get('policy_version_id')):
            return 'Пресет изменился: требуется новая проверка'
    key = p.get('rule_key') or key_for(p)
    m = mode(v.campaign_id, key, decision=p)
    state = db.one('SELECT stage FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
    if b['cycle_handling'] == 'confirm' and (state.get('stage') or v.stage) in (R.WAIT_PROFIT,R.WAIT_APPROVE,R.WAIT_COPIES) and p['action'] != 'stop_ad' and m == 'auto':
        m = 'confirm'
    if m in ('auto', 'legacy'):
        return ''
    if m == 'confirm' and p.get('decided_by') and p.get('reply') != 'автоматически':
        return ''
    return f'Действие заблокировано текущим режимом пресета: {m}'


def copy_start_error(state: dict) -> str:
    b = binding(state['campaign_id'])
    if not b:
        return ''
    limits = owner_limits(b['owner_id'])
    if b['legacy'] and not limits.get('revision'):
        return ''
    budget = state.get('policy_daily_budget')
    if budget is None or budget <= 0 or budget > limits.get('max_copy_budget',0):
        return 'Бюджет подготовленной копии не подтверждён или превышает текущий лимит'
    if budget > b['config']['scaling']['copy_budget']:
        return 'Бюджет копии превышает назначенный пресет'
    usage = db.one('SELECT COUNT(*) AS count,SUM(COALESCE(s.policy_daily_budget,0)) AS budget '
                   'FROM fb_adsets s JOIN fb_campaigns c ON c.campaign_id=s.campaign_id '
                   'JOIN fb_cabinets cab ON cab.account=c.account AND cab.ad_account=c.ad_account '
                   'WHERE cab.user_id=? AND c.managed=1 AND s.deleted_at IS NULL AND s.stage<>?',
                   (b['owner_id'],R.DELETED)) or {}
    if int(usage.get('count') or 0)>min(limits.get('max_active_adsets',0),b['config']['scaling']['max_active_adsets']):
        return 'Текущий общий предел адсетов владельца превышен'
    if float(usage.get('budget') or 0)>min(limits.get('max_total_budget',0),b['config']['scaling']['max_total_budget']):
        return 'Текущий общий предел бюджета владельца превышен'
    return ''


def copy_approved(state: dict) -> bool:
    b = binding(state['campaign_id'])
    if not b:
        return False
    for row in db.q("SELECT created_ids FROM policy_copy_reservations WHERE campaign_id=? AND version_id=? AND policy_revision=? AND status='confirmed'",
                    (state['campaign_id'],b['version_id'],b['assignment_revision'])):
        if state['adset_id'] in (db.jload(row['created_ids'],[]) or []):
            return True
    return False


def day_start(cid: str, now=None) -> str:
    b = binding(cid)
    zone = ZoneInfo(b['config']['schedule']['timezone']) if b and not b['legacy'] else sem.tz()
    local = _utc(now).astimezone(zone).replace(hour=0,minute=0,second=0,microsecond=0)
    return local.astimezone(sem.tz()).replace(tzinfo=None).isoformat()


def direct_error(cid: str, key: str, expected: dict | None = None, *, confirmed=False) -> str:
    campaign = db.one('SELECT managed,deleted_at FROM fb_campaigns WHERE campaign_id=?',(cid,))
    if not campaign or not campaign.get('managed') or campaign.get('deleted_at'):
        return 'Кампания больше не находится под управлением автопилота'
    current = binding(cid)
    if expected and (not current or current['version_id'] != expected['version_id'] or current['assignment_revision'] != expected['assignment_revision'] or current['owner_id'] != expected['owner_id']):
        return 'Назначение пресета изменилось во время проверки'
    allowed = ('auto','legacy','confirm') if confirmed else ('auto','legacy')
    return '' if mode(cid,key) in allowed else 'Текущий пресет запрещает действие'


def freeze_cycle(adset_id: str, cid: str, version_id: str | None = None) -> None:
    b = binding(cid)
    if b:
        config, original_id = b['config'], b['version_id']
        if version_id and version_id != original_id:
            old = db.one('SELECT config FROM rule_preset_versions WHERE id=?',(version_id,))
            if old:
                config, original_id = db.jload(old['config'],{}), version_id
        db.exe('UPDATE fb_adsets SET rule_cycle_config=COALESCE(rule_cycle_config,?),'
               'rule_cycle_version_id=COALESCE(rule_cycle_version_id,?),rule_cycle_mode=COALESCE(rule_cycle_mode,?) WHERE adset_id=?',
               (db.jdump(config), original_id, b['mode'], adset_id))


def close_cycle(adset_id: str) -> None:
    db.exe('UPDATE fb_adsets SET rule_cycle_config=NULL,rule_cycle_version_id=NULL,rule_cycle_mode=NULL WHERE adset_id=?', (adset_id,))


def observing(cid: str) -> bool:
    b = binding(cid)
    return bool(b and (b['mode'] != 'auto' or not authorized(cid, b) or context_error(cid, b)))


def check_due(cid: str, now, *, soon=False) -> bool:
    b = binding(cid)
    if not b or b['legacy']:
        return True
    limits = owner_limits(b['owner_id'])
    minutes = max(limits['min_check_minutes'], min(10 if soon else 1440, b['config']['schedule']['check_minutes']))
    last = db.get_setting(f'policy_check:{cid}')
    return not last or _utc(now) - datetime.fromisoformat(last) >= timedelta(minutes=minutes)


def mark_check(cid: str, now) -> None:
    db.set_setting(f'policy_check:{cid}', _utc(now).isoformat())


def _utc(now=None):
    now = now or datetime.now(timezone.utc)
    return (now.replace(tzinfo=sem.tz()) if now.tzinfo is None else now).astimezone(timezone.utc)


def _slot(cid: str, job: str, now=None):
    b = binding(cid)
    if not b or b['legacy']:
        return None
    config = b['config']
    schedule = config['schedule']
    time = schedule.get(job)
    if not time or b['mode'] != 'auto':
        return None
    if job == 'copies' and (not config.get('scaling', {}).get('enabled')
                            or config.get('rule_modes', {}).get('copy') not in ('auto', 'confirm', 'notify')):
        return None
    local = _utc(now).astimezone(ZoneInfo(schedule['timezone']))
    h, m = map(int, time.split(':'))
    due = local.replace(hour=h, minute=m, second=0, microsecond=0)
    return local, due


def job_due(cid: str, job: str, now=None) -> bool:
    slot = _slot(cid, job, now)
    if not slot:
        return False
    local, due = slot
    return (timedelta(0) <= local - due < timedelta(minutes=15)
            and db.get_setting(f'policy_job:{cid}:{job}') != local.date().isoformat())


def mark_job(cid: str, job: str, now=None) -> None:
    slot = _slot(cid, job, now)
    if slot:
        db.set_setting(f'policy_job:{cid}:{job}', slot[0].date().isoformat())


def scheduled(cid: str, campaign_ids: set[str] | None) -> bool:
    if campaign_ids is not None:
        return cid in campaign_ids
    b = binding(cid)
    return not b or bool(b['legacy'])


def next_start(cid: str) -> str:
    b = binding(cid)
    if not b or b['legacy']:
        now = datetime.now(sem.tz())
        return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None).isoformat()
    schedule = b['config']['schedule']
    if not schedule.get('midnight'):
        raise ValueError('В пресете отключён запуск подготовленных копий')
    local = datetime.now(ZoneInfo(schedule['timezone']))
    h, m = map(int, schedule['midnight'].split(':'))
    at = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if at <= local:
        at += timedelta(days=1)
    # Existing DB comparisons use Moscow-naive timestamps; API labels use explicit zone.
    return at.astimezone(sem.tz()).replace(tzinfo=None).isoformat()


def copy_candidates(views: list[R.AdsetView], cfg_for) -> dict:
    groups = {}
    for v in views:
        groups.setdefault(v.campaign_id, []).append(v)
    out = dict(chosen=[], confirm=[], notify=[], skipped=[], profitable_bundles=set(), only_tests=True)
    for cid, group in groups.items():
        b = binding(cid)
        m = mode(cid, 'copy')
        if m not in ('auto', 'confirm', 'notify', 'legacy') or (b and not b['legacy'] and not b['config']['scaling']['enabled']):
            out['skipped'] += [dict(adset_id=v.adset_id, why=f'Копии: режим {m}') for v in group]
            continue
        plan = R.copy_candidates(group, cfg_for(group[0]))
        if b and not b['legacy']:
            s = b['config']['scaling']
            plan['chosen'] = [v for v in plan['chosen'] if v.leads >= s['min_results'] and
                              v.spend > 0 and v.revenue > v.spend and (v.roi or 0) >= s['min_roi']]
        out[m if m in ('confirm','notify') else 'chosen'] += plan['chosen']
        out['skipped'] += plan['skipped']
        out['profitable_bundles'] |= plan['profitable_bundles']
    out['only_tests'] = not out['profitable_bundles']
    return out


def latest_copy_at(source_ids: list[str], *, exclude_job=None):
    """The owner's per-source cooldown spans automatic and explicit copies."""
    wanted = {str(value) for value in source_ids}
    stamps = [row['created_at'] for row in db.q("SELECT adset_id,created_at FROM policy_copy_reservations WHERE status<>'cancelled'")
              if str(row['adset_id']) in wanted]
    if db.one("SELECT name FROM sqlite_master WHERE type='table' AND name='ai_copy_capacity'"):
        for row in db.q("SELECT r.job_id,r.created_at,j.state FROM ai_copy_capacity r JOIN ai_copy_jobs j ON j.id=r.job_id WHERE r.status<>'cancelled'"):
            if row['job_id'] == exclude_job:
                continue
            state = db.jload(row['state'], {})
            if wanted & {str(s.get('id')) for s in (state.get('plan') or {}).get('adsets', [])}:
                stamps.append(row['created_at'])
    values = []
    for stamp in stamps:
        try:
            value = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
            values.append(value if value.tzinfo else value.replace(tzinfo=timezone.utc))
        except (TypeError, ValueError):
            return _utc()  # A damaged receipt cannot shorten the cooldown.
    return max(values) if values else None


def copy_capacity_usage(owner_id: int, now=None) -> dict:
    """Read both copy ledgers under the caller's capacity transaction.

    A receipt may precede registration and uncertain writes can outlive the daily
    rate window. Only a registered or deleted exact ID releases its reservation.
    """
    now = _utc(now)
    retained = db.q('SELECT s.adset_id,s.policy_daily_budget FROM fb_adsets s '
        'JOIN fb_campaigns c ON c.campaign_id=s.campaign_id JOIN fb_cabinets b '
        'ON b.account=c.account AND b.ad_account=c.ad_account '
        "WHERE b.user_id=? AND c.managed=1 AND s.deleted_at IS NULL AND s.stage<>?", (int(owner_id), R.DELETED))
    if any(r['policy_daily_budget'] is None or r['policy_daily_budget'] <= 0 for r in retained):
        raise ValueError('Не подтверждены бюджеты всех управляемых адсетов владельца')
    active_ids = {r['adset_id'] for r in retained}
    result = {'count': len(retained), 'budget': sum(float(r['policy_daily_budget']) for r in retained),
              'extra_count': 0, 'extra_budget': 0., 'rate_count': 0}

    def recent(stamp):
        try:
            value = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return now - value < timedelta(hours=24)
        except (ValueError, TypeError):
            return True  # An invalid reservation timestamp never frees capacity.

    def add(n, budget, ids, allocation, stamp):
        if recent(stamp):
            result['rate_count'] += n
        count, remaining = n, budget
        for index, aid in enumerate(ids[:n]):
            state = db.one('SELECT stage,deleted_at FROM fb_adsets WHERE adset_id=?', (str(aid),))
            freed = state and (state.get('deleted_at') or state.get('stage') == R.DELETED)
            if str(aid) in active_ids or freed:
                count -= 1
                remaining -= allocation[index]
        result['extra_count'] += max(0, count)
        result['extra_budget'] += max(0., round(remaining, 2))

    for reservation in db.q("SELECT * FROM policy_copy_reservations WHERE owner_id=? AND status<>'cancelled'", (int(owner_id),)):
        n = int(reservation['copies']); per = float(reservation['budget'])
        ids = list(dict.fromkeys(db.jload(reservation.get('created_ids'), []) or []))
        add(n, n * per, ids, [per] * n, reservation['created_at'])
    if db.one("SELECT name FROM sqlite_master WHERE type='table' AND name='ai_copy_capacity'"):
        for reservation in db.q("SELECT r.*,j.state FROM ai_copy_capacity r JOIN ai_copy_jobs j ON j.id=r.job_id WHERE r.owner_id=? AND r.status<>'cancelled'", (int(owner_id),)):
            state = db.jload(reservation['state'], {}); plan = state.get('plan') or {}
            copies = (state.get('result') or {}).get('adsets', [])
            copies = list({str(item['id']): item for item in copies if item.get('id')}.values())
            n = int(reservation['adsets']); total = float(reservation['budget'])
            cents = round(total * 100)
            allocations = [((cents // n) + (i < cents % n)) / 100 for i in range(n)] if n else []
            source = {s['id']: s for s in plan.get('adsets', [])}
            if float((plan.get('source') or {}).get('daily_budget') or 0) <= 0 and float((plan.get('source') or {}).get('lifetime_budget') or 0) <= 0:
                allocations = [float((source.get(item.get('source_id')) or {}).get('daily_budget') or 0) / 100 for item in copies]
                # Missing source metadata never under-reserves a partly created job.
                if len(allocations) < n:
                    allocations += [0] * (n - len(allocations))
            add(n, total, [item['id'] for item in copies], allocations, reservation['created_at'])
    return result


def reserve_copy(v: R.AdsetView, n: int, *, confirmed=False) -> str | None:
    b = binding(v.campaign_id)
    if not b:
        return None
    if mode(v.campaign_id, 'copy') not in (('auto', 'confirm') if confirmed else ('auto',)):
        raise ValueError('Автоматическое копирование запрещено пресетом')
    limits, s = owner_limits(b['owner_id']), b['config']['scaling']
    if b['legacy'] and not limits.get('revision'):
        return None
    if not s['enabled'] or not limits.get('allow_copy'):
        raise ValueError('Масштабирование отключено')
    if b['config']['context']['budget_mode'] == 'CBO' or getattr(v,'budget_mode','ABO') == 'CBO' or v.daily_budget <= 0:
        raise ValueError('Копирование требует подтверждённого бюджета ABO на уровне адсета')
    if n > min(s['copies_per_run'], limits['max_copies_per_run']) or s['copy_budget'] > limits['max_copy_budget']:
        raise ValueError('Превышен предел копий или бюджета')
    now = _utc()
    stamp = now.isoformat()
    with db._lock:
        con = db.conn()
        con.execute('BEGIN IMMEDIATE')
        try:
            if db.one("SELECT id FROM policy_copy_reservations WHERE adset_id=? AND status IN ('reserved','unknown')", (v.adset_id,)):
                raise ValueError('Предыдущий результат копирования ещё не подтверждён')
            previous = latest_copy_at([v.adset_id])
            if previous and now - previous < timedelta(hours=max(s['cooldown_hours'], limits['min_cooldown_hours'])):
                raise ValueError('Не закончилась пауза между копиями')
            usage = copy_capacity_usage(b['owner_id'], now)
            if usage['rate_count'] + n > min(s['max_copies_24h'], limits['max_copies_24h']):
                raise ValueError('Исчерпан общий лимит копий за 24 часа')
            # Count all retained sets conservatively: paused and prepared copies can still resume.
            if usage['count'] + usage['extra_count'] + n > min(s['max_active_adsets'], limits['max_active_adsets']):
                raise ValueError('Достигнут общий предел адсетов')
            if usage['budget'] + usage['extra_budget'] + n*s['copy_budget'] > min(s['max_total_budget'], limits['max_total_budget']):
                raise ValueError('Достигнут общий предел бюджета')
            rid = secrets.token_hex(12)
            db.exe('INSERT INTO policy_copy_reservations(id,campaign_id,adset_id,owner_id,version_id,policy_revision,copies,budget,status,created_at) '
                   "VALUES (?,?,?,?,?,?,?,?,'reserved',?)", (rid,v.campaign_id,v.adset_id,b['owner_id'],b['version_id'],b['assignment_revision'],n,s['copy_budget'],stamp))
            con.commit()
            return rid
        except Exception:
            con.rollback()
            raise


def finish_copy(rid: str | None, ids: list[str], *, dry_run=False) -> None:
    if rid:
        db.exe('UPDATE policy_copy_reservations SET status=?,created_ids=? WHERE id=?',
               ('cancelled' if dry_run else ('confirmed' if ids else 'unknown'), db.jdump(ids), rid))

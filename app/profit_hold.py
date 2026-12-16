"""Scoped, durable ROI pauses. Legacy rules never decide the lifecycle of these pauses."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from . import bridge, db, keitaro, notifications, rules as R, semantics as sem, writes

RULE = "ROI / 72 часа"


def enabled(v: R.AdsetView, c: dict) -> bool:
    return (c.get("profit_hold_enabled") is True
            and bool(c.get("profit_hold_account")) and bool(c.get("profit_hold_ad_account"))
            and v.account == str(c["profit_hold_account"])
            and v.ad_account == str(c["profit_hold_ad_account"]))


def utc(now: datetime) -> datetime:
    return (now.replace(tzinfo=sem.tz()) if now.tzinfo is None else now).astimezone(timezone.utc)


def parse(value: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        return utc(dt)
    except (TypeError, ValueError):
        return None


def positive(v: R.AdsetView) -> bool:
    # The rounded percentage is presentation only; a small real profit must block deletion too.
    return v.spend > 0 and v.revenue > v.spend


def mature(v: R.AdsetView, c: dict) -> bool:
    return v.leads >= int(c.get("profit_hold_min_leads") or 13)


def source_block_reason(state: dict) -> str:
    if not state.get('launch_at'):
        return ''  # Copies which already launched are evaluated on their own lifetime results.
    source = state.get('copy_source_id') or (state.get('bundle') if state.get('is_copy') else None)
    if source and source != state.get('adset_id'):
        held = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (source,)) or {}
        if held.get('stage') == R.WAIT_PROFIT or (held.get('profit_hold_started_at')
                                                and held.get('stage') in (R.TO_DELETE, R.DELETED)):
            return f'Исходный адсет {source} ожидает положительный ROI или удаление'
    return ''


def start_block_reason(account: str, ids: list[str]) -> str:
    """The same guard is used by scheduled jobs, old proposals and the Mini App."""
    wanted = set(ids)
    for state in db.q('SELECT s.* FROM fb_adsets s JOIN fb_campaigns c ON c.campaign_id=s.campaign_id '
                      'WHERE s.account=? AND c.managed=1', (account,)):
        reason = 'Адсет ждёт подтверждённый положительный ROI' if state['stage'] == R.WAIT_PROFIT else source_block_reason(state)
        if not reason:
            continue
        ads = db.one("SELECT ad_id FROM fb_journal WHERE adset_id=? AND ad_id IS NOT NULL "
                     "ORDER BY id DESC LIMIT 1", (state['adset_id'],)) or {}
        if wanted & ({state['adset_id']} | set((ads.get('ad_id') or '').split(','))):
            until = parse(state.get('profit_hold_until'))
            deadline = until.astimezone(sem.tz()).strftime('%d.%m %H:%M МСК') if until else 'до решения по источнику'
            return f"{reason}: {state['adset_id']}. Срок: {deadline}"
    return ''


def copy_block_reason(v: R.AdsetView) -> str:
    from . import autopilot as A
    state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
    if state.get('stage') == R.WAIT_PROFIT:
        return 'Объявления ждут положительный ROI'
    c = A.cfg_for(v)
    if enabled(v, c) and mature(v, c) and not positive(v):
        return 'После 13 лидов ROI не положительный - копирование запрещено'
    return source_block_reason(state)


def record_pause(adset_id: str, observed: str, hours: int = 72) -> None:
    """Called only after a real ad-level pause; repeated stops preserve the original deadline."""
    state = db.one("SELECT * FROM fb_adsets WHERE adset_id=?", (adset_id,)) or {}
    started = parse(state.get("profit_hold_started_at")) or parse(observed)
    if started is None:
        raise ValueError("Неизвестно время подтверждённой паузы")
    until = parse(state.get("profit_hold_until")) or started + timedelta(hours=hours)
    db.exe("UPDATE fb_adsets SET stage=?, profit_hold_started_at=?, profit_hold_until=?, "
           "profit_positive_since=NULL, launch_at=NULL, delete_approved_at=NULL WHERE adset_id=?",
           (R.WAIT_PROFIT, started.isoformat(), until.isoformat(), adset_id))
    db.exe("UPDATE fb_proposals SET status='cancelled', result=? WHERE adset_id=? AND action='delete_adset' "
           "AND status IN ('approved','pending')", ("действует ожидание положительного ROI на 72 часа", adset_id))


async def fresh(v: R.AdsetView, cache: dict) -> R.AdsetView:
    from . import autopilot as A
    key = (v.account, v.campaign_id)
    if key not in cache:
        try:
            camp = db.one("SELECT * FROM fb_campaigns WHERE campaign_id=? AND managed=1", (v.campaign_id,))
            if not camp or camp['account'] != v.account or camp['ad_account'] != v.ad_account:
                raise ValueError("Адсет больше не находится под управлением")
            if A.providers.bulka_external_id(v.account):
                scope=A.bulka_ap.Scope.resolve(v.account,v.ad_account)
                views,_=await A._bulka_views(scope,[camp])
            else:
                start = A._parse(camp['created_at']) or A._now_msk()
                stats = await bridge.stats(v.account, dates=A._range(start), ad_account=v.ad_account)
                rows = [r for r in stats.get('rows', []) if str(r.get('campaign_id')) == v.campaign_id]
                if not rows or any(not math.isfinite(float(r.get('spend', -1))) or float(r.get('spend', -1)) < 0 for r in rows):
                    raise ValueError("Нет полного расхода Meta")
                tracker = await A._tracker([camp], [str(r['id']) for r in rows], start, strict=True)
                live = await A._read_live(v.account, v.ad_account)
                views = A._views(rows, tracker, {v.campaign_id: camp}, live)
            cache[key] = {x.adset_id: x for x in views}
        except (bridge.BridgeError, keitaro.KeitaroError, ValueError, KeyError, TypeError, OverflowError) as error:
            cache[key] = error
    if isinstance(cache[key], Exception):
        raise cache[key]
    result = cache[key].get(v.adset_id)
    if result is None or not all(math.isfinite(float(x)) for x in [result.spend, result.revenue]):
        raise ValueError("Неполная статистика адсета")
    if not getattr(result, 'live', False) or not getattr(result, 'ad_live', False):
        raise ValueError("Meta не подтвердила статусы всех объявлений адсета")
    return result


async def error(v: R.AdsetView, message: str, send: bool) -> None:
    from . import autopilot as A
    now = A._now_msk()
    last = db.one("SELECT ts FROM fb_journal WHERE event='profit_hold_error' AND adset_id=? ORDER BY id DESC LIMIT 1",
                  (v.adset_id,)) or {}
    A.journal('profit_hold_error', v, error=message[:300], result='ошибка', reason='Решение по ROI отложено')
    db.exe("UPDATE fb_adsets SET profit_positive_since=NULL WHERE adset_id=?", (v.adset_id,))
    if send and (not A._parse(last.get('ts')) or A._parse(last['ts']) + timedelta(minutes=30) <= now):
        await notifications.send(notifications.targets(v),
                                 f"⚠ ROI: адсет {v.adset_id}. {A.esc(message[:200])}. Включение и удаление отложены.")


async def handle(v: R.AdsetView, c: dict, now: datetime, *, send: bool, cache: dict) -> dict | None:
    from . import autopilot as A, policy
    if policy.observing(v.campaign_id):
        return {"reason": "Пресет в наблюдении, на паузе или контекст не подтверждён"}
    if not enabled(v, c):
        return {'reason': 'Ожидание ROI сохранено; правило не включено для этого кабинета'} if v.stage == R.WAIT_PROFIT else None
    state = db.one("SELECT * FROM fb_adsets WHERE adset_id=?", (v.adset_id,)) or {}
    if state.get('stage') == R.DELETED:
        return {'reason': 'Удаление уже подтверждено в Meta'}
    waiting = state.get('stage') == R.WAIT_PROFIT
    if not waiting and policy.mode(v.campaign_id, 'roi_hold') == 'off':
        return None
    adopting = state.get('stage') in (R.WAIT_APPROVE, R.WAIT_COPIES) and mature(v, c)
    if not waiting and not adopting and (not mature(v, c) or positive(v)):
        return None
    try:
        current = await fresh(v, cache)
        v.__dict__.update(current.__dict__)
        if v.parent_blocked:
            return {'reason': v.blocked_reason}
        if not waiting and not adopting and (not mature(v, c) or positive(v)):
            return None
        if v.ad_running:
            decision = R.Decision('stop_ad', RULE,
                                  f'{v.leads} лидов, апрувов {v.sales}, прибыль ${v.profit:.2f}, ROI {v.roi}%. '
                                  f'Пауза на {int(c.get("profit_hold_hours") or 72)} часов до подтверждённого положительного ROI',
                                  confirm=False, stage=R.WAIT_PROFIT, wait_days=3)
            retry = A._failed_attempts(A._fingerprint(v, decision), v)
            if retry and (retry['manual_required'] or (A._parse(retry['next_retry_at']) or now) > now):
                return {'reason': 'Повтор остановки отложен после ошибки'}
            result = await A.act(v, decision, send=send)
            stored = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
            v.stage = stored.get('stage', v.stage)
            if stored.get('last_ad_status') == 'PAUSED':
                v.ad_status = 'PAUSED'
            return {'id': result.get('id'), 'reason': decision.reason}
        if not waiting or not state.get('profit_hold_until'):
            observed = state.get('ad_paused_at') if adopting else A._iso(now)
            if policy.mode(v.campaign_id, 'roi_hold') not in ('auto', 'legacy'):
                return {'reason': 'Режим правила не разрешает начинать цикл ROI'}
            policy.freeze_cycle(v.adset_id, v.campaign_id)
            record_pause(v.adset_id, observed or A._iso(now), int(c.get('profit_hold_hours') or 72))
            v.stage = R.WAIT_PROFIT
            A.journal('profit_hold', v, executed='Объявления на паузе, сохранён срок ожидания ROI', reason=RULE)
            if send:
                saved = db.one('SELECT profit_hold_until FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
                deadline = parse(saved.get('profit_hold_until')).astimezone(A.sem.tz()).strftime('%d.%m %H:%M МСК')
                await notifications.send(notifications.targets(v),
                                         f"⏸ Адсет {v.adset_id}: действует ожидание положительного ROI на 72 часа. "
                                         f"Срок: {deadline}. "
                                         "Если плюс не появится, адсет будет удалён автоматически после новой сверки.")
        state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
        current_time = utc(now)
        deadline = parse(state.get('profit_hold_until'))
        if deadline is None:
            raise ValueError('Неизвестен крайний срок ожидания ROI')
        if positive(v):
            since = parse(state.get('profit_positive_since'))
            last_check = parse(state.get('last_check_at'))
            if since is None or (last_check and current_time - last_check > timedelta(minutes=45)):
                db.exe('UPDATE fb_adsets SET profit_positive_since=? WHERE adset_id=?',
                       (current_time.isoformat(), v.adset_id))
                return {'reason': 'ROI стал положительным; ждём вторую проверку через 10 минут'}
            if current_time - since < timedelta(minutes=10):
                return {'reason': 'Положительный ROI: ожидается подтверждение второй проверкой'}
            v.profit_resume_ready = True
            decision = R.Decision('start_ad', RULE,
                                  f'ROI положительный на двух проверках: прибыль ${v.profit:.2f}, ROI {v.roi}%',
                                  confirm=False, stage=R.HOOKED)
        else:
            db.exe('UPDATE fb_adsets SET profit_positive_since=NULL WHERE adset_id=?', (v.adset_id,))
            if current_time < deadline:
                return {'reason': f'Объявления на паузе: ждём положительный ROI до {deadline.isoformat()}'}
            decision = R.Decision('delete_adset', RULE,
                                  f'За срок ожидания положительный ROI не появился: прибыль ${v.profit:.2f}, ROI {v.roi}%',
                                  confirm=False, stage=R.DELETED)
        retry = A._failed_attempts(A._fingerprint(v, decision), v)
        if retry and (retry['manual_required'] or (A._parse(retry['next_retry_at']) or now) > now):
            return {'reason': 'Повтор действия по ROI отложен после ошибки'}
        result = await A.act(v, decision, send=send)
        saved = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
        v.stage = saved.get('stage', v.stage)
        if saved.get('last_ad_status'):
            v.ad_status = saved['last_ad_status']
        return {'id': result.get('id'), 'reason': decision.reason}
    except (bridge.BridgeError, keitaro.KeitaroError, ValueError, KeyError, TypeError, OverflowError) as failure:
        await error(v, str(failure), send)
        return {'reason': 'Решение по ROI отложено: данные не подтверждены'}


def status_allowed(action,current,cfg,state,now):
    if not enabled(current,cfg) or current.parent_blocked:
        return False
    if action=='stop_ad':
        return mature(current,cfg) and not positive(current) and current.ad_running
    if action=='start_ad':
        since=parse(state.get('profit_positive_since'))
        return bool(state.get('stage')==R.WAIT_PROFIT and positive(current) and since and utc(now)-since>=timedelta(minutes=10))
    return False


async def confirm(p: dict, v: R.AdsetView) -> str:
    """A human confirmation uses the same fresh ROI conditions as automatic execution."""
    from . import autopilot as A
    current = await fresh(v, {})
    cfg = A.cfg_for(current)
    state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
    valid = p['action']=='delete_adset' or status_allowed(p['action'],current,cfg,state,A._now_msk())
    if p['action']=='start_ad':
        current.profit_resume_ready=valid
    if not valid:
        db.exe("UPDATE fb_proposals SET status='stale',result=? WHERE id=?", ('Условия ROI изменились',p['id']))
        return 'Условия ROI изменились: действие отменено.'
    result = await A.execute(p, current)
    result=A._save_action_result(p["id"],result)
    if not result.get("already_reported"):
        A.journal('answer',current,reply='Да',executed=result['text'],result='ok' if result['ok'] else 'ошибка',rule_key=p.get('rule_key'))
    return result['text']


async def execute_delete(p: dict, v: R.AdsetView) -> dict:
    """A narrow exception: only an enabled, expired, still losing 72-hour hold can delete with leads."""
    from . import autopilot as A, policy
    if p.get('rule') != RULE or p.get('action') != 'delete_adset':
        return {'ok': False, 'blocked': True, 'text': 'Удаление не относится к правилу ROI'}
    try:
        current = await fresh(v, {})  # New complete tracker + console read immediately before the irreversible write.
        state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (v.adset_id,)) or {}
        deadline = parse(state.get('profit_hold_until'))
        if (not enabled(current, A.cfg_for(current)) or state.get('stage') != R.WAIT_PROFIT
                or deadline is None or utc(A._now_msk()) < deadline or positive(current)
                or current.parent_blocked or current.ad_running):
            return {'ok': False, 'blocked': True, 'text': 'Удаление отменено: условия ROI или паузы изменились'}
        blocked = policy.execution_error(p,current)
        if blocked:
            return {'ok':False,'blocked':True,'text':blocked}
        writes.require_enabled()
        if A.providers.bulka_external_id(v.account) or getattr(current,'bulka_scope',None):
            from . import bulka_pilot_operations as operations
            scope=A.bulka_ap.Scope.resolve(v.account,v.ad_account)
            roi_paused_ads=tuple(sorted(getattr(current,"ad_ids",())))
            def guard():
                scope.check()
                writes.require_enabled()
                state=db.one("SELECT * FROM fb_adsets WHERE adset_id=?",(p['adset_id'],)) or {}
                deadline=parse(state.get('profit_hold_until'))
                if (not db.setting_bool("fb_autopilot") or state.get('stage')!=R.WAIT_PROFIT or
                        deadline is None or utc(A._now_msk())<deadline or not enabled(current,A.cfg_for(current)) or
                        policy.execution_error(p,current) or positive(current) or current.ad_running or current.parent_blocked
                        or not roi_paused_ads or tuple(sorted(getattr(current,"ad_ids",())))!=roi_paused_ads):
                    raise A.bulka_ap.Unavailable("Условия подтверждённого удаления по ROI изменились.")
            if not p.get('id'):raise A.bulka_ap.Unavailable("Нет идентификатора решения об удалении по ROI.")
            async def recheck_finance():
                nonlocal current
                current=await fresh(v,{})
                guard()
            proof=await operations.delete(scope,"profitdelete:proposal:"+p['id'],v.campaign_id,'adsets',v.adset_id,guard,
                                          before_execute=recheck_finance,roi_paused_ads=roi_paused_ads)
            if not isinstance(proof,dict) or proof.get("ids")!=[v.adset_id] or not proof.get("request_id") or not proof.get("plan_id"):
                return {'ok':False,'blocked':True,'text':'Нет подтверждённой квитанции удаления Булки.'}
            A._done(p)
            return {'ok':True,'text':'Удаление по ROI подтверждено квитанцией Булки и иерархией Meta.'}
        result = await bridge.delete_objects(v.account, [v.adset_id], caller='autopilot:roi-72h')
        if result.get('dry_run'):
            return {'ok': True, 'dry_run': True, 'text': 'Удаление по ROI - сухой режим'}
        if not await A._adset_gone(v.account, v.ad_account, v.adset_id, v.campaign_id, current.ad_ids):
            return {'ok': False, 'text': 'Meta не подтвердила удаление адсета по ROI', 'error': 'deletion_not_confirmed'}
        A._done(p)
        return {'ok': True, 'text': 'Адсет удалён: за 72 часа не вышел в положительный ROI'}
    except (bridge.BridgeError, keitaro.KeitaroError, ValueError, KeyError, TypeError, OverflowError, writes.WriteDisabled) as failure:
        return {'ok': False, 'text': 'Удаление по ROI отложено', 'error': str(failure)[:300]}


async def recover_deletions(views: list[R.AdsetView], send: bool) -> None:
    """A timeout after deletion must lead to a status read, not to another delete request."""
    from . import autopilot as A
    seen = set()
    rows = db.q("SELECT p.* FROM fb_proposals p JOIN fb_adsets s ON s.adset_id=p.adset_id "
                "JOIN fb_campaigns c ON c.campaign_id=s.campaign_id WHERE s.stage=? AND c.managed=1 "
                "AND p.action='delete_adset' AND p.rule=? AND p.status IN ('failed','executing') ORDER BY p.rowid DESC",
                (R.WAIT_PROFIT, RULE))
    for p in rows:
        if p['adset_id'] in seen:
            continue
        seen.add(p['adset_id'])
        state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (p['adset_id'],)) or {}
        started, submitted = parse(state.get('profit_hold_started_at')), parse(p.get('created_at'))
        if not started or not submitted or submitted < started:
            continue
        v = R.AdsetView(adset_id=p['adset_id'], campaign_id=p['campaign_id'], account=p['account'],
                        ad_account=state.get('ad_account') or '')
        if not enabled(v, A.cfg_for(v)):
            continue
        if A.providers.bulka_external_id(v.account):
            from . import bulka_pilot_operations as operations
            try:
                scope=A.bulka_ap.Scope.resolve(v.account,v.ad_account)
                if not await operations.reconcile_delete(scope,"profitdelete:proposal:"+p['id'],v.campaign_id,'adsets',v.adset_id):
                    continue
            except bridge.BridgeError:
                continue
        elif not await A._adset_gone(v.account, v.ad_account, v.adset_id, v.campaign_id,
                                    [a for a in (p.get('ad_id') or '').split(',') if a]):
            continue
        A._done(p)
        message = 'Удаление по ROI подтверждено в Meta после потери ответа'
        db.exe("UPDATE fb_proposals SET status='done',executed_at=?,result=?,error=NULL,text=? WHERE id=?",
               (A._iso(A._now_msk()), message, message, p['id']))
        A.journal('auto', v, proposed='удалить адсет', executed=message, reason=RULE, result='ok')
        for view in views:
            if view.adset_id == v.adset_id:
                view.stage, view.ad_status = R.DELETED, 'PAUSED'
        if send:
            await A._send_proposal(p['id'], buttons=False)


async def report_missing(views: list[R.AdsetView], send: bool) -> None:
    from . import autopilot as A
    known = {v.adset_id for v in views}
    for state in db.q('SELECT s.* FROM fb_adsets s JOIN fb_campaigns c ON c.campaign_id=s.campaign_id '
                      'WHERE s.stage=? AND c.managed=1', (R.WAIT_PROFIT,)):
        if state['adset_id'] in known:
            continue
        v = R.AdsetView(adset_id=state['adset_id'], account=state['account'], ad_account=state['ad_account'],
                        campaign_id=state['campaign_id'], stage=R.WAIT_PROFIT)
        if enabled(v, A.cfg_for(v)):
            await error(v, 'Адсет с паузой ROI отсутствует в статистике: включение и удаление запрещены', send)

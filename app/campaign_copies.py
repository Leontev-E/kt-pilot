"""Durable, scoped native Meta campaign copies; every creation is staged on pause.

The authenticated message authorizes one hierarchy. Native shallow copies preserve
fields which a hand-built campaign template would lose. No uncertain POST repeats.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import math
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import access, autopilot as A, bridge, cabinets, copy_intent, db, fbtool, providers
from . import keitaro, launcher, meta_graph, policy, profit_hold, rule_presets, rules as R, writes, winner_intent

_tasks = {}
OPEN = ('queued', 'preparing')
CAMPAIGN_FIELDS = 'id,account_id,name,status,objective,daily_budget,lifetime_budget,created_time,source_campaign_id'
ADSET_FIELDS = ('id,account_id,campaign_id,name,status,daily_budget,lifetime_budget,bid_strategy,bid_amount,'
                'targeting,promoted_object,start_time,end_time,source_adset_id,optimization_goal,billing_event,attribution_spec')
AD_FIELDS = ('id,account_id,campaign_id,adset_id,name,status,source_ad_id,'
             'creative{id,name,url_tags,effective_object_story_id,object_story_spec,image_hash,video_id}')
PRESERVED = ('daily_budget', 'lifetime_budget', 'bid_strategy', 'bid_amount', 'targeting', 'promoted_object',
             'objective', 'optimization_goal', 'billing_event', 'attribution_spec', 'end_time')


class CopyError(ValueError):
    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


class NeedInput(CopyError):
    def __init__(self, message, missing, choices=None):
        super().__init__(message)
        self.missing, self.choices = missing, choices or {}


class Cancelled(Exception):
    pass


def tables():
    db.exe('''CREATE TABLE IF NOT EXISTS ai_copy_jobs(id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,
        conv_id TEXT NOT NULL,request_id INTEGER UNIQUE NOT NULL,status TEXT NOT NULL,state TEXT NOT NULL,
        error TEXT,created_at TEXT,updated_at TEXT,lease TEXT,lease_until REAL DEFAULT 0,cancel_requested INTEGER DEFAULT 0)''')
    db.exe('''CREATE TABLE IF NOT EXISTS ai_copy_receipts(job_id TEXT NOT NULL,op TEXT NOT NULL,status TEXT NOT NULL,
        response TEXT,created_at TEXT,PRIMARY KEY(job_id,op))''')
    db.exe('''CREATE TABLE IF NOT EXISTS ai_copy_capacity(job_id TEXT PRIMARY KEY,owner_id INTEGER NOT NULL,
        adsets INTEGER NOT NULL,budget REAL NOT NULL,created_at TEXT NOT NULL,status TEXT NOT NULL)''')


def _get(jid):
    tables()
    row = db.one('SELECT * FROM ai_copy_jobs WHERE id=?', (str(jid),))
    if not row:
        raise CopyError('Задание не найдено', 404)
    row['state'] = db.jload(row['state'], {})
    return row


def _save(row, status=None, error=None):
    if status:
        row['status'] = status
    row['error'] = error
    sql = 'UPDATE ai_copy_jobs SET status=?,state=?,error=?,updated_at=? WHERE id=?'
    values = (row['status'], db.jdump(row['state']), error, db.now(), row['id'])
    if row.get('_lease'):
        sql += ' AND lease=?'
        values += (row['_lease'],)
    with db._lock:
        if db.conn().execute(sql, values).rowcount != 1:
            raise CopyError('Задание передано другому обработчику')


def public(user_id, jid):
    row = _get(jid)
    scope = access.scope_for(user_id)
    if int(row['user_id']) != int(user_id) or not scope.can_write:
        raise CopyError('Задание не найдено', 404)
    state = row['state']; plan = state.get('plan') or {}; result = state.get('result') or {}
    if state.get('group_id') and not scope.allows_group(state['group_id']):
        raise CopyError('Задание не найдено', 404)
    adsets = [r['id'] for r in result.get('adsets', []) if r.get('id')]
    ads = [r['id'] for r in result.get('ads', []) if r.get('id')]
    cid = result.get('campaign_id')
    return {'id': row['id'], 'conv_id': row['conv_id'], 'status': row['status'],
            'source_campaign_id': state['intent']['campaign_id'], 'source_campaign_name': plan.get('source', {}).get('name'),
            'campaign_id': cid, 'campaign_name': result.get('name'), 'activate': state['intent']['activate'],
            'account': plan.get('account'), 'ad_account': plan.get('ad_account'), 'currency': plan.get('currency'),
            'budget_total': plan.get('budget_total'), 'budget_kind': plan.get('budget_kind'),
            'policy_name': (plan.get('rule_policy') or {}).get('name'), 'warning': state.get('warning'),
            'counts': {'adsets': len(adsets), 'ads': len(ads)},
            'expected_counts': {'adsets': len(plan.get('adsets', [])), 'ads': len(plan.get('ads', []))},
            'created_ids': {'campaigns': [cid] if cid else [], 'adsets': adsets, 'ads': ads},
            'missing': state.get('missing', []), 'choices': state.get('choices', {}), 'error': row.get('error'),
            'created_at': row['created_at'], 'updated_at': row['updated_at'], 'url': '/#campaigncopy/' + row['id']}


def list_for(user_id):
    tables(); result = []
    for row in db.q('SELECT id FROM ai_copy_jobs WHERE user_id=? ORDER BY created_at DESC LIMIT 30', (int(user_id),)):
        try:
            result.append(public(user_id, row['id']))
        except CopyError:
            continue
    return result


def _message(ctx):
    row = db.one('SELECT m.*,c.user_id,c.surface FROM messages m JOIN conversations c ON c.id=m.conv_id WHERE m.id=?', (ctx.request_id,))
    if (not row or row['role'] != 'user' or row['content'] != ctx.request_text or row['conv_id'] != ctx.conv_id
            or int(row['user_id']) != int(ctx.scope.user_id) or row['surface'] not in ('app', 'private')):
        raise CopyError('Не подтверждено исходное личное поручение пользователя')


async def submit(ctx, args):
    tables(); _message(ctx)
    scope = access.scope_for(ctx.scope.user_id)
    if not scope.can_write or not writes.allowed() or not db.setting_bool('fb_autopilot'):
        raise CopyError('Права записи или автопилот сейчас выключены')
    existing = db.one('SELECT id FROM ai_copy_jobs WHERE request_id=?', (ctx.request_id,))
    if existing:
        return public(scope.user_id, existing['id'])
    if args.get('job_id'):
        return await _continue(ctx, args)
    try:
        intent = copy_intent.parse_intent(ctx.request_text)
    except copy_intent.CopyIntentError as error:
        raise CopyError(str(error)) from None
    if args.get('campaign_id') is not None and str(args['campaign_id']) != intent['campaign_id']:
        raise CopyError('ID кампании отличается от исходного поручения')
    if args.get('activate') is not None and args['activate'] is not intent['activate']:
        raise CopyError('Режим запуска отличается от исходного поручения')
    jid = secrets.token_hex(10)
    state = {'intent': intent, 'request_sha': hashlib.sha256(ctx.request_text.encode()).hexdigest()}
    db.exe('INSERT OR IGNORE INTO ai_copy_jobs(id,user_id,conv_id,request_id,status,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
           (jid, scope.user_id, ctx.conv_id, ctx.request_id, 'queued', db.jdump(state), db.now(), db.now()))
    actual = db.one('SELECT id FROM ai_copy_jobs WHERE request_id=?', (ctx.request_id,))['id']
    start(actual)
    return public(scope.user_id, actual)


def start(jid):
    if jid in _tasks and not _tasks[jid].done():
        return
    task = asyncio.create_task(process(jid)); _tasks[jid] = task
    def finished(done):
        if _tasks.get(jid) is done:
            _tasks.pop(jid, None)
        if not done.cancelled() and done.exception():
            db.audit(None, 'ai_copy_worker_error', {'job_id': jid, 'error_type': type(done.exception()).__name__})
    task.add_done_callback(finished)


def recover():
    tables()
    if not writes.allowed() or not db.setting_bool('fb_autopilot'):
        return
    for row in db.q("SELECT id FROM ai_copy_jobs WHERE status IN ('queued','preparing') AND lease_until<?", (time.time(),)):
        start(row['id'])


async def stop():
    tasks = list(_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def cancel(user_id, jid):
    public(user_id, jid); row = _get(jid)
    if row['status'] not in (*OPEN, 'needs_input'):
        raise CopyError('Задание уже завершено или требует сверки; созданные объекты меняются отдельно')
    db.exe('UPDATE ai_copy_jobs SET cancel_requested=1 WHERE id=?', (jid,))
    if row['status'] == 'needs_input':
        _save(row, 'cancelled')
    return public(user_id, jid)


async def _authorized(row):
    scope = access.scope_for(row['user_id'])
    if not scope.can_write or not writes.allowed() or not db.setting_bool('fb_autopilot'):
        raise CopyError('Права записи или автопилот изменились')
    current = _get(row['id'])
    if current['cancel_requested']:
        raise Cancelled()
    if row.get('_lease'):
        with db._lock:
            changed = db.conn().execute('UPDATE ai_copy_jobs SET lease_until=? WHERE id=? AND lease=?',
                                      (time.time() + 900, row['id'], row['_lease'])).rowcount
        if changed != 1:
            raise CopyError('Задание передано другому обработчику')
    msg = db.one('SELECT m.*,c.user_id,c.surface FROM messages m JOIN conversations c ON c.id=m.conv_id WHERE m.id=?', (row['request_id'],))
    if (not msg or msg['role'] != 'user' or msg['conv_id'] != row['conv_id'] or msg['user_id'] != row['user_id']
            or msg['surface'] not in ('app', 'private') or hashlib.sha256(msg['content'].encode()).hexdigest() != row['state']['request_sha']):
        raise CopyError('Исходное поручение изменилось или стало недоступно')
    for item in row['state'].get('clarifications', []):
        msg = db.one('SELECT * FROM messages WHERE id=?', (item['id'],))
        if not msg or msg['role'] != 'user' or msg['conv_id'] != row['conv_id'] or hashlib.sha256(msg['content'].encode()).hexdigest() != item['sha']:
            raise CopyError('Уточнение больше не подтверждено')
    plan = row['state'].get('plan')
    if plan:
        reason = cabinets.may_launch(scope, plan['account'], plan['ad_account'])
        if reason:
            raise CopyError(reason, 403)
        owner = cabinets.owner_of(plan['account'], plan['ad_account'])
        if int(owner['user_id']) != plan['owner_id']:
            raise CopyError('Владелец кабинета изменился')
        campaign = await keitaro.campaign(plan['keitaro_campaign_id'])
        if not scope.allows_group(campaign.get('group_id')) or launcher.campaign_link(campaign) != plan['link']:
            raise CopyError('Доступ или ссылка Keitaro изменились')
        rule_presets.validate_launch(row['user_id'], plan['rule_policy']['version_id'], campaign,
            plan['account'], plan['ad_account'], accepted=True, pinned=plan['rule_policy'])
        source = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (plan['source']['id'],))
        if source and (source['account'] != plan['account'] or source['ad_account'] != plan['ad_account']
                       or int(source.get('rule_revision') or 0) != plan['source_revision']):
            raise CopyError('Источник или его правила изменились')
        _local_holds(plan['adsets'])
        _check_limits(row, plan)
    return scope


def _local_holds(adsets):
    for aset in adsets:
        state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', (aset['id'],)) or {}
        if state.get('stage') == R.WAIT_PROFIT or (state.get('profit_hold_started_at') and state.get('stage') in (R.TO_DELETE, R.DELETED)):
            raise CopyError('Адсет ' + aset['id'] + ' ожидает положительный ROI: копирование не обходит паузу на 72 часа')
        reason = profit_hold.source_block_reason(state)
        if reason:
            raise CopyError(reason)


def _money(value):
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        raise CopyError('Некорректный бюджет Meta') from None
    if not math.isfinite(number) or number < 0:
        raise CopyError('Некорректный бюджет Meta')
    return number / 100


def _budget(campaign, adsets):
    if _money(campaign.get('daily_budget')) > 0 and _money(campaign.get('lifetime_budget')) > 0:
        raise CopyError('У кампании одновременно указаны дневной и общий бюджеты')
    if _money(campaign.get('daily_budget')) > 0:
        return _money(campaign['daily_budget']), 'daily', [_money(campaign['daily_budget'])]
    if _money(campaign.get('lifetime_budget')) > 0:
        return _money(campaign['lifetime_budget']), 'lifetime', [_money(campaign['lifetime_budget'])]
    kinds = {('lifetime' if _money(a.get('lifetime_budget')) > 0 else 'daily') for a in adsets}
    if len(kinds) != 1:
        raise CopyError('У адсетов разные типы бюджета: нужна отдельная проверка')
    kind = kinds.pop(); values = [_money(a.get(kind + '_budget')) for a in adsets]
    if not values or min(values) <= 0:
        raise CopyError('Не подтверждены бюджеты всех адсетов')
    return round(sum(values), 2), kind, values


def _date(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(timezone.utc)
    except (TypeError, ValueError):
        raise CopyError('Meta вернула некорректное время адсета') from None


def _identity(campaign):
    parameters = campaign.get('parameters') or {}
    result = {}
    for field, fallback in [('external_id', 'external_id'), ('ad_campaign_id', 'ad_campaign_id'), ('sub_id_6', 'ad')]:
        value = parameters.get(field) or {}
        result[field] = str(value.get('name') or fallback)
    # Existing tracker installations sometimes use another sub_id for the ad macro.
    for field, value in parameters.items():
        if str((value or {}).get('placeholder') or '').strip() == '{{ad.id}}':
            result['sub_id_6'] = str(value.get('name') or field)
    if len(set(result.values())) != 3 or 'ktl' in result.values():
        raise CopyError('Параметры идентификации Keitaro пересекаются')
    return result


def _check_limits(row, plan, reserve=False):
    limits = policy.owner_limits(plan['owner_id'])
    if not limits.get('revision'):
        return
    if not limits.get('allow_copy'):
        raise CopyError('Владелец запретил копирование в общих лимитах')
    if plan['budget_kind'] != 'daily':
        raise CopyError('Для копирования с общими дневными лимитами нужен дневной бюджет')
    if len(plan['adsets']) > limits['max_copies_per_run'] or max(plan['budget_parts']) > limits['max_copy_budget']:
        raise CopyError('Копия превышает предел количества адсетов или бюджета владельца')
    with db._lock:
        con = db.conn(); con.execute('BEGIN IMMEDIATE')
        try:
            now = datetime.now(timezone.utc)
            previous = policy.latest_copy_at([s['id'] for s in plan['adsets']], exclude_job=row['id'])
            if previous and (now - previous).total_seconds() < limits['min_cooldown_hours'] * 3600:
                raise CopyError('Не закончилась установленная владельцем пауза между копиями источника')
            try:
                usage = policy.copy_capacity_usage(plan['owner_id'], now)
            except ValueError as error:
                raise CopyError(str(error)) from None
            existing = db.one("SELECT job_id FROM ai_copy_capacity WHERE job_id=? AND status<>'cancelled'", (row['id'],))
            extra = 0 if existing else len(plan['adsets']); budget = 0 if existing else plan['budget_total']
            if usage['rate_count'] + extra > limits['max_copies_24h']:
                raise CopyError('Исчерпан общий предел копий за 24 часа')
            if usage['count'] + usage['extra_count'] + extra > limits['max_active_adsets']:
                raise CopyError('Достигнут общий предел адсетов владельца')
            if usage['budget'] + usage['extra_budget'] + budget > limits['max_total_budget']:
                raise CopyError('Достигнут общий предел бюджета владельца')
            if reserve:
                con.execute("INSERT OR IGNORE INTO ai_copy_capacity VALUES (?,?,?,?,?,'reserved')",
                            (row['id'], plan['owner_id'], len(plan['adsets']), plan['budget_total'], now.isoformat()))
            con.commit()
        except BaseException:
            con.rollback(); raise


async def _resolve(scope, cid):
    row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (cid,))
    if row:
        matches = [(row['account'], row['ad_account'])]
        if row.get('deleted_at'):
            raise CopyError('Исходная кампания удалена')
    else:
        matches = [(r['account_id'], r['ad_account_id']) for r in db.q('SELECT DISTINCT account_id,ad_account_id FROM fb_ads WHERE campaign_id=?', (cid,))]
    allowed = [(account, cabinet) for account, cabinet in matches if not cabinets.may_launch(scope, account, cabinet)]
    if len(allowed) != 1:
        raise CopyError('Кампания Facebook не найдена однозначно в ваших кабинетах. Обновите данные FBTool', 404)
    return row or {}, *allowed[0]


def _landing(link):
    parsed = urlsplit(link)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or parsed.query:
        raise CopyError('Исходная ссылка содержит отдельные параметры или якорь: нужна проверка ссылки перед копированием')
    return parsed.scheme + '://' + parsed.netloc + parsed.path


def _destination(ad, posts=None):
    story = (ad.get('creative') or {}).get('object_story_spec') or {}
    link = (story.get('link_data') or {}).get('link') or ((story.get('video_data') or {}).get('call_to_action') or {}).get('value', {}).get('link')
    if not link:
        post = (ad.get('creative') or {}).get('effective_object_story_id')
        if post and posts and post in posts:
            return posts[post]
        raise CopyError('Для объявления ' + ad['id'] + ' не подтверждена ссылка. Этот формат пока не поддержан')
    return _landing(link)


def _post_link(value):
    """Decode Meta's known link shim locally; never follow arbitrary redirects."""
    if not isinstance(value, str) or not value:
        return None
    parsed = urlsplit(value)
    if parsed.hostname in ('l.facebook.com', 'lm.facebook.com'):
        values = [v for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k == 'u']
        if parsed.scheme != 'https' or parsed.path != '/l.php' or len(values) != 1:
            raise CopyError('Meta вернула неоднозначную ссылку поста')
        value = values[0]; parsed = urlsplit(value)
        if parsed.hostname in ('l.facebook.com', 'lm.facebook.com'):
            raise CopyError('В ссылке поста повторный редирект Meta; нужна проверка')
    host = (parsed.hostname or '').lower()
    if host in ('facebook.com', 'www.facebook.com', 'm.facebook.com', 'fb.watch') or host.endswith(('.facebook.com', '.fbcdn.net')):
        return None  # A video/permalink is not an external advertisement destination.
    return _landing(value)


def _attachment_links(value):
    if not isinstance(value, dict) or not isinstance(value.get('data'), list):
        raise CopyError('Meta не вернула полные вложения исходного поста')
    if (value.get('paging') or {}).get('next'):
        raise CopyError('Вложения поста получены не полностью; копирование не отправлено')
    result = set()
    for item in value['data']:
        if not isinstance(item, dict):
            raise CopyError('Meta вернула некорректное вложение поста')
        for url in (item.get('url'), (item.get('target') or {}).get('url')):
            candidate = _post_link(url)
            if candidate:
                result.add(candidate)
        if item.get('subattachments') is not None:
            result.update(_attachment_links(item['subattachments']))
    return result


async def resolve_destinations(graph, ads):
    """Hydrate post-only creative destinations from their exact live Meta posts."""
    result = {}
    for ad in ads:
        try:
            _destination(ad)
            continue
        except CopyError:
            # An existing but malformed explicit link must not be replaced by a
            # convenient post URL. Only genuinely post-only creatives use this path.
            if (ad.get('creative') or {}).get('object_story_spec'):
                raise
        post = str((ad.get('creative') or {}).get('effective_object_story_id') or '')
        if not re.fullmatch(r'\d{1,30}_\d{1,30}', post):
            raise CopyError('У объявления ' + ad['id'] + ' нет подтверждённого ID исходного поста')
        if post in result:
            continue
        data = await graph.call(post, fields='id,call_to_action,attachments{url,target,subattachments{url,target}},permalink_url')
        if data.get('id') != post:
            raise CopyError('Meta вернула другой исходный пост')
        candidates = _attachment_links(data.get('attachments') or {'data': []})
        # Video attachment URLs often identify a Facebook video. Its button's
        # external destination must agree with every external attachment URL.
        candidate = _post_link(((data.get('call_to_action') or {}).get('value') or {}).get('link'))
        if candidate:
            candidates.add(candidate)
        if len(candidates) != 1:
            raise CopyError('Для исходного поста ' + post + ' не подтверждена одна точная внешняя ссылка')
        result[post] = candidates.pop()
    return result


async def _tracker_campaign(row, source_record, ads, scope, posts=None):
    candidates = [c for c in (await keitaro.campaign_map()).values() if scope.allows_group(c.get('group_id'))]
    links = {_destination(ad, posts) for ad in ads}
    if len(links) != 1:
        raise CopyError('Объявления ведут на разные связки: полная копия требует проверки')
    exact = [c for c in candidates if launcher.campaign_link(c) in links]
    wanted = row['state'].get('keitaro_campaign_id') or source_record.get('keitaro_campaign_id')
    if wanted:
        exact = [c for c in exact if int(c['id']) == int(wanted)]
    if len(exact) != 1:
        raise NeedInput('Не удалось однозначно сопоставить источник с Keitaro', ['Кампания Keitaro'],
                        {'campaigns': [{'id': str(c['id']), 'name': c['name']} for c in exact]})
    return await keitaro.campaign(exact[0]['id'])


def _eligible_policies(user_id, campaign, account, cabinet, activate):
    valid = []
    for preset in rule_presets.list_presets(user_id):
        latest = preset.get('latest_version') or {}
        try:
            choice = rule_presets.validate_launch(user_id, latest.get('id'), campaign, account, cabinet)
        except rule_presets.PolicyError:
            continue
        config = latest.get('config') or db.jload(db.one('SELECT config FROM rule_preset_versions WHERE id=?', (choice['version_id'],))['config'], {})
        if activate and any(config['rule_modes'][key] != 'auto' for key in ('stop_no_results', 'stop_cpl')):
            continue
        valid.append({'id': choice['version_id'], 'name': choice['name']})
    return valid


def _need_policy(row, campaign, account, cabinet, reason):
    choices = _eligible_policies(row['user_id'], campaign, account, cabinet, row['state']['intent']['activate'])
    if not choices:
        raise CopyError(reason + '. Создайте совместимый пресет с автоматической остановкой в разделе правил')
    raise NeedInput(reason, ['Правила'], {'rules': choices})


async def prepare(row):
    scope = await _authorized(row); cid = row['state']['intent']['campaign_id']
    source_record, account, cabinet = await _resolve(scope, cid)
    if providers.bulka_external_id(account):
        raise CopyError("Для копии с заменой меток КТ нужно подтвердить исходный пост, креатив и пиксель каждого объявления. Мост Булки возвращает ссылку и URL-теги.")
    row['state']['resolved_account'] = account; _save(row)
    async with meta_graph.profile(account) as graph:
        source = await graph.call(cid, fields=CAMPAIGN_FIELDS)
        if source.get('id') != cid or str(source.get('account_id')) != cabinet or source.get('status') in ('DELETED', 'ARCHIVED'):
            raise CopyError('Meta не подтвердила источник в выбранном кабинете')
        meta_account = await graph.call('act_' + cabinet, fields='id,name,account_status,currency')
        if meta_account.get('account_status') != 1 or meta_account.get('currency') != 'USD':
            raise CopyError('Кабинет недоступен или его валюта не поддерживается правилами')
        adsets = (await graph.call(cid + '/adsets', fields=ADSET_FIELDS, limit=100)).get('data')
        ads = (await graph.call(cid + '/ads', fields=AD_FIELDS, limit=100)).get('data')
        if not isinstance(adsets, list) or not isinstance(ads, list):
            raise CopyError('Meta вернула неполную структуру кампании')
        adsets = [a for a in adsets if a.get('status') not in ('DELETED', 'ARCHIVED')]
        ads = [a for a in ads if a.get('status') not in ('DELETED', 'ARCHIVED')]
        if not adsets or not ads or len(adsets) > 100 or len(ads) > 300:
            raise CopyError('Для копирования нужны 1–100 адсетов и 1–300 объявлений')
        aset_ids = {a['id'] for a in adsets}
        if len(aset_ids) != len(adsets) or len({a['id'] for a in ads}) != len(ads):
            raise CopyError('Meta вернула повторяющиеся объекты')
        for obj in [*adsets, *ads]:
            if str(obj.get('account_id')) != cabinet or str(obj.get('campaign_id')) != cid or not str(obj.get('id', '')).isdigit():
                raise CopyError('Meta вернула объект другой кампании или кабинета')
        if any(a.get('adset_id') not in aset_ids for a in ads):
            raise CopyError('Не подтверждена связь всех объявлений с адсетами')
        for aset in adsets:
            if row['state']['intent']['activate'] and aset.get('start_time') and _date(aset['start_time']) > datetime.now(timezone.utc):
                raise CopyError('Для будущего расписания нужна отдельная команда запуска; доступна копия на паузе')
            if row['state']['intent']['activate'] and aset.get('end_time') and _date(aset['end_time']) <= datetime.now(timezone.utc):
                raise CopyError('Срок исходного адсета ' + aset['id'] + ' закончился. Укажите новый срок перед запуском копии')
        _local_holds(adsets)
        posts = await resolve_destinations(graph, ads)
        campaign = await _tracker_campaign(row, source_record, ads, scope, posts)
        row['state']['group_id'] = campaign.get('group_id')
        rule_presets.record_context(campaign)
        binding = rule_presets.effective(cid)
        version = row['state'].get('rule_version_id') or (binding or {}).get('version_id')
        try:
            pinned = rule_presets.validate_launch(row['user_id'], version, campaign, account, cabinet)
        except rule_presets.PolicyError as error:
            _need_policy(row, campaign, account, cabinet, str(error))
        if binding and not row['state'].get('rule_version_id'):
            pinned['mode'] = binding['mode']
        cfg = db.jload(db.one('SELECT config FROM rule_preset_versions WHERE id=?', (pinned['version_id'],))['config'], {})
        if row['state']['intent']['activate'] and (pinned['mode'] != 'auto' or any(cfg['rule_modes'][key] != 'auto' for key in ('stop_no_results', 'stop_cpl'))):
            _need_policy(row, campaign, account, cabinet, 'Для включения копии нужен пресет с автоматической остановкой')
        budget, kind, parts = _budget(source, adsets)
        plan = {'source': source, 'source_revision': int(source_record.get('rule_revision') or 0),
            'account': account, 'ad_account': cabinet, 'owner_id': int(cabinets.owner_of(account, cabinet)['user_id']),
            'keitaro_campaign_id': int(campaign['id']), 'link': launcher.campaign_link(campaign),
            'rule_policy': pinned, 'currency': 'USD', 'budget_total': budget, 'budget_kind': kind,
            'budget_parts': parts, 'adsets': adsets, 'ads': ads, 'config': cfg, 'identity': _identity(campaign),
            'cbo': _money(source.get('daily_budget')) > 0,
            'dup_enabled': bool(source_record.get('dup_enabled')), 'copies_per_day': int(source_record.get('copies_per_day') or 1),
            'post_destinations': posts}
        await _fresh_roi(graph, plan)
        _check_limits(row, plan, reserve=True)
        return plan


async def _fresh_roi(graph, plan):
    _local_holds(plan['adsets'])
    cfg = plan['config']['thresholds']
    if not cfg.get('profit_hold_enabled'):
        return
    stats = (await graph.call(plan['source']['id'] + '/insights', level='ad', date_preset='maximum', fields='ad_id,adset_id,spend', limit=500)).get('data')
    if not isinstance(stats, list):
        raise CopyError('Не получена свежая статистика Meta для проверки ROI')
    current = {a['id']: a['adset_id'] for a in plan['ads']}
    retained = {s['id'] for s in plan['adsets']}
    if len({s.get('ad_id') for s in stats}) != len(stats):
        raise CopyError('Неполная статистика источника для проверки ROI')
    normalized = []
    for item in stats:
        aid = str(item.get('ad_id') or '')
        sid = str(item.get('adset_id') or current.get(aid) or '')
        if not aid.isdigit() or not sid.isdigit() or (aid in current and current[aid] != sid):
            raise CopyError('Не подтверждён адсет исторического объявления для проверки ROI')
        if sid in retained:
            normalized.append({**item, 'ad_id': aid, 'adset_id': sid})
    # Deleted ads still contributed to their retained adset's lifetime outcome.
    # Whole deleted adsets are outside the copied hierarchy and are not restarted.
    wanted = set(current) | {item['ad_id'] for item in normalized}
    try:
        start = datetime.fromisoformat(plan['source']['created_time']).astimezone(A.sem.tz()).replace(tzinfo=None)
    except (KeyError, TypeError, ValueError):
        raise CopyError('Не подтверждена дата источника для проверки ROI') from None
    tracking = await A._tracker([{'keitaro_campaign_id': plan['keitaro_campaign_id']}], list(wanted), start, strict=True)
    for aset in plan['adsets']:
        aids = {aid for aid, sid in current.items() if sid == aset['id']} | {
            item['ad_id'] for item in normalized if item['adset_id'] == aset['id']}
        values = [tracking.get(aid, {}) for aid in aids]
        leads = sum(int(v.get('conversions') or 0) for v in values)
        income = sum(_money(float(v.get('sale_revenue') or 0) * 100) for v in values)
        spend = sum(_money(float(s['spend']) * 100) for s in normalized if s['ad_id'] in aids)
        if leads >= cfg.get('profit_hold_min_leads', 13) and (spend <= 0 or income <= spend):
            raise CopyError('Источник ' + aset['id'] + ' после 13 лидов не подтвердил положительный ROI; копирование запрещено')


def _tags(source, campaign_id, adset_id, identity):
    original = str(source['creative'].get('url_tags') or '').lstrip('?')
    pairs = parse_qsl(original, keep_blank_values=True)
    if len({k for k, _ in pairs}) != len(pairs):
        raise CopyError('Повторяющиеся URL-параметры источника требуют проверки')
    values = dict(pairs)
    values.update({identity['external_id']: adset_id, identity['ad_campaign_id']: campaign_id,
                   identity['sub_id_6']: '{{ad.id}}', 'ktl': secrets.token_hex(6)})
    values.setdefault('creative_id', '{{ad.name}}')
    if launcher._expanded_size(urlencode(values, safe='{}')) > launcher.URL_TAGS_BUDGET:
        raise CopyError('Полные параметры трекера не помещаются в ссылку')
    return urlencode(values, safe='{}')


async def _post(row, graph, op, path, *, copied_key=None, **params):
    state = await bridge.state(); fence = await bridge.call('GET', '/granted')
    if state.get('ok') is not True or state.get('dry_run') is not False or row['state']['plan']['account'] not in {str(a) for a in fence.get('fence', [])}:
        raise CopyError('FBTool-мост не готов, разрешение отозвано или включён сухой режим')
    await _authorized(row)
    with db._lock:
        con = db.conn(); con.execute('BEGIN IMMEDIATE')
        try:
            rec = con.execute('SELECT * FROM ai_copy_receipts WHERE job_id=? AND op=?', (row['id'], op)).fetchone()
            if not rec:
                con.execute("INSERT INTO ai_copy_receipts VALUES (?,?,'pending',NULL,?)", (row['id'], op, db.now()))
            con.commit()
        except BaseException:
            con.rollback(); raise
    if rec:
        if rec['status'] == 'done':
            return db.jload(rec['response'], {})
        raise meta_graph.GraphError('Предыдущий запрос копирования требует сверки; повтор не отправлен', ambiguous=True)
    try:
        result = await graph.call(path, method='POST', **params)
    except meta_graph.GraphError as error:
        db.exe('UPDATE ai_copy_receipts SET status=?,response=? WHERE job_id=? AND op=?',
               ('pending' if error.ambiguous else 'rejected', db.jdump(error.error), row['id'], op))
        raise
    valid = str(result.get(copied_key) or '').isdigit() if copied_key else result.get('success') is True
    if not valid:
        raise meta_graph.GraphError('Meta не вернула точный ID копии; нужна сверка', ambiguous=True)
    db.exe("UPDATE ai_copy_receipts SET status='done',response=? WHERE job_id=? AND op=?", (db.jdump(result), row['id'], op))
    return result


def _proof(source, obj, cabinet, parent_key=None, parent=None, expected_status='PAUSED'):
    if str(obj.get('account_id')) != cabinet or not str(obj.get('id', '')).isdigit():
        raise CopyError('Не подтверждён кабинет созданной копии')
    if obj.get('id') == source['id'] or (parent_key and str(obj.get(parent_key)) != parent):
        raise CopyError('Meta не подтвердила новую иерархию копии')
    for key in PRESERVED:
        if key in source and obj.get(key) != source[key]:
            raise CopyError('Meta изменила параметр копии: ' + key)
    if source.get('start_time') and _date(source['start_time']) > datetime.now(timezone.utc) and _date(obj.get('start_time')) != _date(source['start_time']):
        raise CopyError('Будущее время старта источника не сохранено в копии')
    if obj.get('status') != expected_status:
        raise CopyError('Meta не подтвердила паузу копии')


def _receipt_status(row, op):
    receipt = db.one("SELECT status FROM ai_copy_receipts WHERE job_id=? AND op=?", (row['id'], op))
    return 'ACTIVE' if receipt and receipt['status'] == 'done' else 'PAUSED'


async def _source_unchanged(graph, plan):
    """A user stopping a source while we copy must never have that stop undone."""
    cid = plan['source']['id']
    current = await graph.call(cid, fields=CAMPAIGN_FIELDS)
    if str(current.get('account_id')) != plan['ad_account']:
        raise CopyError('Кабинет источника изменился')
    for key in ('status', *PRESERVED):
        if current.get(key) != plan['source'].get(key):
            raise CopyError('Источник изменился во время копирования; копия оставлена на паузе')
    for edge, fields, originals in [('adsets', ADSET_FIELDS, plan['adsets']), ('ads', AD_FIELDS, plan['ads'])]:
        rows = (await graph.call(cid + '/' + edge, fields=fields, limit=100)).get('data')
        if not isinstance(rows, list):
            raise CopyError('Не получена свежая структура источника')
        rows = [obj for obj in rows if obj.get('status') not in ('DELETED', 'ARCHIVED')]
        mapping = {obj['id']: obj for obj in rows}
        if len(rows) != len(mapping) or set(mapping) != {obj['id'] for obj in originals}:
            raise CopyError('Структура источника изменилась; копия оставлена на паузе')
        for original in originals:
            obj = mapping[original['id']]
            for key in ('account_id', 'campaign_id', 'adset_id', 'status', 'name', 'creative', 'start_time', *PRESERVED):
                if obj.get(key) != original.get(key):
                    raise CopyError('Настройки или статус источника изменились; копия оставлена на паузе')
        if edge == 'ads' and plan.get('post_destinations'):
            if await resolve_destinations(graph, rows) != plan['post_destinations']:
                raise CopyError('Ссылка исходного поста изменилась; копия оставлена на паузе')


async def execute(row):
    if providers.bulka_external_id(str((row.get('state',{}).get('plan') or {}).get('account') or '')):
        raise CopyError("Источник плана теперь в Булке. Для копии с заменой URL-тегов нужны новая подготовка и подтверждённые данные исходных креативов.")
    plan = row['state']['plan']; await _authorized(row)
    async with meta_graph.profile(plan['account']) as graph:
        await _source_unchanged(graph, plan)
        await _fresh_roi(graph, plan)
        result = row['state'].setdefault('result', {'adsets': [], 'ads': []})
        if not result.get('campaign_id'):
            receipt = await _post(row, graph, 'campaign:copy', plan['source']['id'] + '/copies',
                copied_key='copied_campaign_id', deep_copy=False, status_option='PAUSED',
                rename_options={'rename_strategy': 'ONLY_TOP_LEVEL_RENAME', 'rename_suffix': ' · Pilot copy ' + row['id'][:6]})
            result['campaign_id'] = receipt['copied_campaign_id']; _save(row)
        cid = result['campaign_id']; campaign = await graph.call(cid, fields=CAMPAIGN_FIELDS)
        _proof(plan['source'], campaign, plan['ad_account'], expected_status=_receipt_status(row, 'campaign:activate')); result['name'] = campaign.get('name')
        for source in plan['adsets']:
            item = next((s for s in result['adsets'] if s['source_id'] == source['id']), None)
            if not item:
                schedule = {}
                if source.get('start_time') and _date(source['start_time']) > datetime.now(timezone.utc):
                    schedule['start_time'] = source['start_time']
                    row['state']['warning'] = 'Время старта будущих адсетов сохранено как в источнике'
                receipt = await _post(row, graph, 'adset:copy:' + source['id'], source['id'] + '/copies',
                    copied_key='copied_adset_id', campaign_id=cid, deep_copy=False, status_option='PAUSED',
                    rename_options={'rename_strategy': 'NO_RENAME'}, **schedule)
                item = {'source_id': source['id'], 'id': receipt['copied_adset_id']}; result['adsets'].append(item); _save(row)
            obj = await graph.call(item['id'], fields=ADSET_FIELDS)
            _proof(source, obj, plan['ad_account'], 'campaign_id', cid, _receipt_status(row, 'adset:activate:' + source['id']))
        for source in plan['ads']:
            aset = next(s for s in result['adsets'] if s['source_id'] == source['adset_id'])
            item = next((a for a in result['ads'] if a['source_id'] == source['id']), None)
            if not item:
                item = {'source_id': source['id'], 'url_tags': _tags(source, cid, aset['id'], plan['identity'])}
                result['ads'].append(item); _save(row)
            if not item.get('id'):
                receipt = await _post(row, graph, 'ad:copy:' + source['id'], source['id'] + '/copies',
                    copied_key='copied_ad_id', adset_id=aset['id'], status_option='PAUSED',
                    creative_parameters={'url_tags': item['url_tags']}, rename_options={'rename_strategy': 'NO_RENAME'})
                item['id'] = receipt['copied_ad_id']; _save(row)
            obj = await graph.call(item['id'], fields=AD_FIELDS)
            _proof(source, obj, plan['ad_account'], 'adset_id', aset['id'], _receipt_status(row, 'ad:activate:' + source['id']))
            creative = obj.get('creative') or {}; original = source['creative']
            copied_posts = await resolve_destinations(graph, [obj])
            if (creative.get('id') == original.get('id') or parse_qsl(creative.get('url_tags', '')) != parse_qsl(item['url_tags'])
                    or creative.get('effective_object_story_id') != original.get('effective_object_story_id')
                    or _destination(obj, copied_posts) != plan['link']):
                raise CopyError('Не подтверждены креатив, ссылка и параметры новой копии')
        # The new parent stays paused until every child has a receipt, proof and policy.
        A.manage(cid, plan['account'], plan['ad_account'], result['name'], plan['keitaro_campaign_id'], row['user_id'], managed=False)
        rule_presets.attach_launch_policy(row['user_id'], cid, plan['rule_policy'])
        if not row['state']['intent']['activate']:
            A.set_duplication(cid, False, user_id=row['user_id'], why='Пользователь запросил копию на паузе')
        else:
            db.exe('UPDATE fb_campaigns SET dup_enabled=?,copies_per_day=? WHERE campaign_id=?',
                   (int(plan['dup_enabled']), plan['copies_per_day'], cid))
        source_sets = {s['id']: s for s in plan['adsets']}
        allocated_cents = round(plan['budget_total'] * 100)
        for index, aset in enumerate(result['adsets']):
            source = source_sets[aset['source_id']]
            A._state(aset['id'], {'account': plan['account'], 'ad_account_id': plan['ad_account'], 'campaign_id': cid, 'adset_name': source['name']}, {}, db.now())
            budget = _money(source.get('daily_budget')) if plan['budget_kind'] == 'daily' else None
            if plan['cbo']:
                # The engine sums per-set exposure. Allocate CBO cents once, with
                # an exact total, instead of treating empty child budgets as zero.
                cents = allocated_cents // len(result['adsets']) + (1 if index < allocated_cents % len(result['adsets']) else 0)
                budget = cents / 100
            db.exe('UPDATE fb_adsets SET policy_daily_budget=?,copy_source_id=?,launch_at=NULL WHERE adset_id=?',
                   (budget, source['id'], aset['id']))
        if not row['state']['intent']['activate']:
            db.exe("UPDATE ai_copy_capacity SET status='prepared' WHERE job_id=?", (row['id'],))
            return 'paused'
        await _source_unchanged(graph, plan)
        await _fresh_roi(graph, plan)
        active_sets = {s['id'] for s in plan['adsets'] if s['status'] == 'ACTIVE'}
        active_ads = [a for a in plan['ads'] if a['status'] == 'ACTIVE' and a['adset_id'] in active_sets]
        if not active_ads:
            row['state']['warning'] = 'В источнике нет включённых объявлений. Копия сохранена на паузе'
            db.exe("UPDATE ai_copy_capacity SET status='prepared' WHERE job_id=?", (row['id'],))
            return 'paused'
        A.manage(cid, plan['account'], plan['ad_account'], managed=True)
        result['registered'] = True; _save(row)
        # Seed currency before policy context is evaluated, exactly as the launch path does.
        for ad in result['ads']:
            obj = await graph.call(ad['id'], fields=AD_FIELDS)
            aset = await graph.call(obj['adset_id'], fields=ADSET_FIELDS)
            cached = copy.deepcopy(obj); cached.update(adset=aset, campaign=campaign)
            fbtool._store_stats(plan['account'], {'data': [{'account_id': plan['ad_account'], 'currency': 'USD', 'ads': {'data': [cached]}}]})
        if policy.mode(cid, 'stop_no_results') != 'auto' or policy.mode(cid, 'stop_cpl') != 'auto':
            raise CopyError('Правила не включают автоматическую остановку; копия оставлена на паузе')
        if len(active_sets) < len(plan['adsets']) or len(active_ads) < len(plan['ads']):
            row['state']['warning'] = 'Остановленные адсеты и объявления источника оставлены на паузе'
        for source in active_ads:
            target = next(a['id'] for a in result['ads'] if a['source_id'] == source['id'])
            await _post(row, graph, 'ad:activate:' + source['id'], target, status='ACTIVE')
        for source_id in active_sets:
            target = next(s['id'] for s in result['adsets'] if s['source_id'] == source_id)
            await _post(row, graph, 'adset:activate:' + source_id, target, status='ACTIVE')
        await _fresh_roi(graph, plan)
        await _source_unchanged(graph, plan)
        await _post(row, graph, 'campaign:activate', cid, status='ACTIVE')
        for oid in [cid, *[s['id'] for s in result['adsets'] if s['source_id'] in active_sets],
                    *[a['id'] for a in result['ads'] if a['source_id'] in {s['id'] for s in active_ads}]]:
            obj = await graph.call(oid, fields='id,status,account_id')
            if obj.get('status') != 'ACTIVE' or str(obj.get('account_id')) != plan['ad_account']:
                raise CopyError('Meta не подтвердила включение всех выбранных объектов')
        A._remember_parents({cid: {'status': 'ACTIVE'}})
        db.exe("UPDATE ai_copy_capacity SET status='confirmed' WHERE job_id=?", (row['id'],))
        return 'done'


async def process(jid):
    row = _get(jid)
    if row['status'] not in OPEN:
        return
    lease = secrets.token_hex(12)
    with db._lock:
        claimed = db.conn().execute('UPDATE ai_copy_jobs SET lease=?,lease_until=? WHERE id=? AND lease_until<? AND status=?',
                                   (lease, time.time() + 900, jid, time.time(), row['status'])).rowcount
    if not claimed:
        return
    row['_lease'] = lease
    try:
        if db.one("SELECT op FROM ai_copy_receipts WHERE job_id=? AND status='pending' LIMIT 1", (jid,)):
            raise meta_graph.GraphError('Предыдущая запись Meta требует сверки; повторное копирование не отправлено', ambiguous=True)
        if not row['state'].get('plan'):
            _save(row, 'preparing'); row['state']['plan'] = await prepare(row); _save(row)
        final = await execute(row); _save(row, final)
        db.audit(row['user_id'], 'ai_campaign_copied', {'job_id': jid, 'source_campaign_id': row['state']['intent']['campaign_id'],
                                                      'campaign_id': row['state']['result']['campaign_id'], 'status': final})
    except asyncio.CancelledError:
        raise
    except NeedInput as error:
        row['state'].update(missing=error.missing, choices=error.choices); _save(row, 'needs_input', str(error))
    except Cancelled:
        _save(row, 'cancelled', 'Остаток копирования отменён. Уже созданные объекты перечислены в задании')
        _release_empty_reservation(row)
    except Exception as error:
        ambiguous = isinstance(error, meta_graph.GraphError) and error.ambiguous
        safe = str(error) if isinstance(error, (CopyError, meta_graph.GraphError, rule_presets.PolicyError, keitaro.KeitaroError)) else 'Не удалось завершить копирование. Повторные записи не отправлены'
        if isinstance(error, meta_graph.GraphError) and error.checkpoint:
            safe = 'Meta требует подтверждения входа в Ads Manager для профиля ' + str((row['state'].get('plan') or {}).get('account') or row['state'].get('resolved_account') or '') + '. Повторное копирование не отправлено'
        partial = bool((row['state'].get('result') or {}).get('campaign_id'))
        _save(row, 'needs_attention' if ambiguous else 'partial' if partial else 'failed', safe[:650])
        db.audit(row['user_id'], 'ai_copy_job_error', {'job_id': jid, 'error_type': type(error).__name__})
        if not db.one("SELECT op FROM ai_copy_receipts WHERE job_id=? AND status IN ('pending','done')", (jid,)):
            _release_empty_reservation(row)
        elif ambiguous:
            db.exe("UPDATE ai_copy_capacity SET status='unknown' WHERE job_id=?", (jid,))
    finally:
        db.exe('UPDATE ai_copy_jobs SET lease=NULL,lease_until=0 WHERE id=? AND lease=?', (jid, lease))


def _release_empty_reservation(row):
    if not (row['state'].get('result') or {}).get('campaign_id') and not db.one(
            "SELECT op FROM ai_copy_receipts WHERE job_id=? AND status IN ('pending','done')", (row['id'],)):
        db.exe("UPDATE ai_copy_capacity SET status='cancelled' WHERE job_id=?", (row['id'],))


async def _continue(ctx, args):
    row = _get(str(args['job_id']))
    if row['user_id'] != ctx.scope.user_id or row['conv_id'] != ctx.conv_id or row['status'] != 'needs_input':
        raise CopyError('Нет ожидающего уточнения в этом диалоге', 404)
    try:
        text = winner_intent.safe_reply(ctx.request_text)
    except ValueError as error:
        raise CopyError(str(error)) from None
    choices = row['state'].get('choices') or {}; missing = row['state'].get('missing') or []; changed = False
    for field, key, pattern, target in [('Кампания Keitaro', 'campaigns', r'\b(?:кт|кейтаро|keitaro)\s*(\d+)\b', 'keitaro_campaign_id'),
                                         ('Правила', 'rules', r'\b(?:пресет|правила)\s*(?:id\s*)?([a-z0-9_-]+)\b', 'rule_version_id')]:
        if field not in missing:
            continue
        match = re.search(pattern, text)
        if match and any(str(item['id']) == match[1] for item in choices.get(key, [])):
            row['state'][target] = int(match[1]) if target == 'keitaro_campaign_id' else match[1]
            missing.remove(field); changed = True
    if not changed or missing:
        raise CopyError('Укажите точный вариант из предложенных данных задания')
    row['state'].setdefault('clarifications', []).append({'id': ctx.request_id, 'sha': hashlib.sha256(ctx.request_text.encode()).hexdigest()})
    row['state'].update(missing=[], choices={}); _save(row, 'queued'); start(row['id'])
    return public(ctx.scope.user_id, row['id'])

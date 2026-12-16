"""Authenticated rule-library API. Local previews never call the advertising bridge."""
from fastapi import APIRouter, Depends, HTTPException

from . import db, keitaro, rule_presets as P
from .api import Who, who

router = APIRouter(prefix='/api/fb')


def _body(body, allowed):
    if not isinstance(body, dict) or set(body) - set(allowed):
        raise HTTPException(422, 'Неизвестные поля запроса')


def _call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except P.PolicyError as error:
        raise HTTPException(error.status, {'message': str(error), 'code': error.code, 'field': error.field}) from None


async def _refresh():
    try:
        rows = await keitaro.campaigns() or []
        P.refresh_context(rows)
        return rows
    except keitaro.KeitaroError:
        # Permissions cannot rely on a stale successful scope snapshot after a source outage.
        raise HTTPException(503, 'Не удалось проверить текущие группы Keitaro. Повторите позже') from None


@router.get('/rule-presets')
async def listing(w: Who = Depends(who)):
    keitaro_rows = await _refresh()
    uid = w.user['tg_id']
    return {'presets': P.list_presets(uid), 'defaults': P.default_config(), 'capabilities': P.capabilities(uid),
            'campaigns': P.campaigns_for(uid),
            'keitaro_campaigns': [{'id': c['id'], 'name': c.get('name'), 'group_id': c.get('group_id')}
                                  for c in keitaro_rows if w.scope.allows_group(c.get('group_id')) and
                                  c.get('state') == 'active'],
            'launch_defaults': [{**row, 'context': db.jload(row['context'], {})} for row in
                                db.q('SELECT d.*,COALESCE(v.name,p.name) AS preset_name,v.number FROM rule_preset_defaults d '
                                     'JOIN rule_preset_versions v ON v.id=d.version_id JOIN rule_presets p ON p.id=v.preset_id '
                                     'WHERE d.user_id=?', (uid,))]}


@router.post('/rule-presets')
async def create(body: dict, w: Who = Depends(who)):
    _body(body, {'name', 'config', 'from_campaign_id', 'clone_id', 'visibility'})
    await _refresh()
    return _call(P.create, w.user['tg_id'], body.get('name', ''), body.get('config'),
                 from_campaign_id=body.get('from_campaign_id'), clone_id=body.get('clone_id'),
                 visibility=body.get('visibility', 'private'))


@router.get('/rule-presets/{preset_id}')
async def detail(preset_id: str, w: Who = Depends(who)):
    await _refresh()
    return _call(P.detail, w.user['tg_id'], preset_id)


@router.patch('/rule-presets/{preset_id}/draft')
async def draft(preset_id: str, body: dict, w: Who = Depends(who)):
    _body(body, {'revision', 'name', 'config'})
    return _call(P.save_draft, w.user['tg_id'], preset_id, body.get('name'), body.get('config'), body.get('revision'))


@router.post('/rule-presets/{preset_id}/versions')
async def version(preset_id: str, body: dict, w: Who = Depends(who)):
    _body(body, {'revision', 'name', 'config'})
    return _call(P.save_version, w.user['tg_id'], preset_id, body.get('name'), body.get('config'), body.get('revision'))


@router.post('/rule-presets/{preset_id}/clone')
async def clone(preset_id: str, body: dict, w: Who = Depends(who)):
    _body(body, {'name'})
    return _call(P.create, w.user['tg_id'], body.get('name', 'Копия пресета'), clone_id=preset_id)


@router.post('/rule-presets/{preset_id}/archive')
async def archive(preset_id: str, body: dict, w: Who = Depends(who)):
    _body(body, {'archived'})
    return _call(P.archive, w.user['tg_id'], preset_id, body.get('archived'))


@router.post('/rule-presets/{preset_id}/preview')
async def draft_preview(preset_id: str, body: dict, w: Who = Depends(who)):
    _body(body, {'revision', 'config', 'campaign_ids', 'mode', 'cycle_handling'})
    await _refresh()
    detail = _call(P.detail, w.user['tg_id'], preset_id)
    if not detail['preset']['can_edit']:
        raise HTTPException(403, 'Нельзя проверять чужой черновик')
    if body.get('revision') != detail['draft']['revision']:
        raise HTTPException(409, 'Черновик уже изменён')
    config = _call(P.normalize_config, body.get('config', detail['draft']['config']), detail['preset']['owner_id'])
    actions, errors, warnings, holds = [], [], [], []
    ids = body.get('campaign_ids', [])
    if not isinstance(ids, list) or len(ids) > 500:
        raise HTTPException(422, 'Выберите до 500 кампаний')
    for cid in ids:
        if not P.can_manage(w.user['tg_id'], cid):
            raise HTTPException(404, 'Кампания недоступна')
        row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (cid,))
        try:
            P.normalize_config(config, P._campaign_owner(row))
        except P.PolicyError as error:
            errors.append({'campaign_id': cid, 'message': str(error), 'field': error.field})
        incompatible, uncertain = P._compatible(config, row)
        errors.extend({'campaign_id': cid, 'message': msg} for msg in incompatible)
        warnings.extend({'campaign_id': cid, 'message': msg} for msg in uncertain)
        actions.extend(P._snapshot_actions(config, cid, mode=body.get('mode', 'auto'),
                                           cycle_handling=body.get('cycle_handling', 'preserve')))
        holds.extend(db.q("SELECT adset_id,stage,ad_paused_at,profit_hold_until FROM fb_adsets WHERE campaign_id=? "
                          "AND stage IN ('wait_profit','wait_approve','wait_copies')", (cid,)))
    return {'valid': not errors, 'can_apply': False, 'revision': detail['draft']['revision'], 'actions': actions,
            'active_holds': holds, 'errors': errors, 'warnings': warnings, 'statistics_source': 'latest_journal',
            'message': 'Черновик проверен. Для назначения сохраните версию и проверьте применение.'}


@router.post('/rule-assignments/preview')
async def assignment_preview(body: dict, w: Who = Depends(who)):
    _body(body, {'version_id', 'campaign_ids', 'mode', 'cycle_handling'})
    await _refresh()
    return _call(P.preview_assignment, w.user['tg_id'], body.get('version_id'), body.get('campaign_ids'),
                 body.get('mode', 'auto'), body.get('cycle_handling', 'preserve'))


@router.get('/rule-assignments')
async def assignments(w: Who = Depends(who)):
    await _refresh()
    return {'campaigns': P.campaigns_for(w.user['tg_id'])}


@router.post('/rule-assignments')
async def assignment_apply(body: dict, w: Who = Depends(who)):
    _body(body, {'preview_id', 'idempotency_key'})
    await _refresh()
    return _call(P.apply_assignment, w.user['tg_id'], body.get('preview_id'), body.get('idempotency_key'))


@router.get('/policy-capabilities')
async def policy_capabilities(w: Who = Depends(who)):
    return P.capabilities(w.user['tg_id'])


@router.get('/rule-limits')
async def limits(user_id: int | None = None, w: Who = Depends(who)):
    target = user_id if user_id is not None else w.user['tg_id']
    if target != w.user['tg_id'] and not w.scope.all:
        raise HTTPException(403, 'Чужие лимиты недоступны')
    return {'user_id': target, 'limits': P.get_limits(target), 'fields': P.capabilities(w.user['tg_id'])['limit_fields']}


@router.patch('/rule-limits')
async def change_limits(body: dict, user_id: int | None = None, w: Who = Depends(who)):
    if not w.scope.all:
        raise HTTPException(403, 'Только владелец может менять лимиты')
    target = user_id if user_id is not None else w.user['tg_id']
    return {'user_id': target, 'limits': _call(P.update_limits, w.user['tg_id'], target, body)}


@router.post('/rule-defaults')
async def default(body: dict, w: Who = Depends(who)):
    _body(body, {'version_id', 'keitaro_campaign_id', 'context'})
    await _refresh()
    return _call(P.set_default, w.user['tg_id'], body.get('version_id'), body.get('keitaro_campaign_id'), body.get('context'))


@router.delete('/rule-defaults/{default_id}')
async def remove_default(default_id: str, w: Who = Depends(who)):
    return _call(P.remove_default, w.user['tg_id'], default_id)

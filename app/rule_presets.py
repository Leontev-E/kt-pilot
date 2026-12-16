"""Version-pinned rule library. All mutations here are local SQLite writes, never ad API writes."""
from __future__ import annotations

import copy
import hashlib
import math
import re
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import access, cabinets, db, rules


class PolicyError(ValueError):
    def __init__(self, message: str, status: int = 422, field: str = '', code: str = 'invalid_policy'):
        super().__init__(message)
        self.status, self.field, self.code = status, field, code


THRESHOLDS = {
    'spend_no_leads': ('money', 0, 100000), 'day_spend_no_leads': ('money', 0, 100000),
    'max_cpl': ('money', .01, 100000), 'min_leads_before_eval': ('integer', 1, 100000),
    'keep_profitable_over_cpl': ('boolean', None, None),
    'leads_without_approve': ('integer', 1, 100000), 'wait_days_no_approve': ('integer', 1, 365),
    'wait_days_copies_failed': ('integer', 1, 365), 'max_test_copies': ('integer', 0, 1000),
    'max_unprofitable_streak': ('integer', 1, 1000), 'budget_min': ('money', .01, 100000),
    'budget_max': ('money', .01, 100000), 'target_cpl': ('money', .01, 100000),
    'profit_hold_enabled': ('boolean', None, None), 'profit_hold_min_leads': ('integer', 1, 100000),
    'profit_hold_hours': ('integer', 1, 8760),
}
RULE_CATALOG = {
    'stop_no_results': 'Расход без результатов', 'stop_cpl': 'Дорогой результат', 'day_stop': 'Расход за день',
    'no_approve': 'Результаты без апрува', 'resume': 'Возобновление', 'delete_stopped': 'Удаление остановленных',
    'copies_failed': 'Убыточные копии', 'expired_copies': 'Окончание ожидания копий',
    'roi_hold': 'Ожидание положительного ROI', 'roi_resume': 'Возврат по ROI',
    'roi_expired': 'Окончание ожидания ROI', 'copy': 'Копирование',
}
LIMIT_FIELDS = {
    'allow_delete': ('boolean', None, None), 'allow_auto_delete': ('boolean', None, None),
    'allow_copy': ('boolean', None, None), 'max_copy_budget': ('money', 0, 100000),
    'max_copies_per_run': ('integer', 0, 1000), 'max_copies_24h': ('integer', 0, 10000),
    'max_active_adsets': ('integer', 0, 100000), 'max_total_budget': ('money', 0, 10000000),
    'min_cooldown_hours': ('number', 0, 8760), 'min_check_minutes': ('integer', 10, 1440),
}
DEFAULT_LIMITS = {'allow_delete': True, 'allow_auto_delete': False, 'allow_copy': False,
                  'max_copy_budget': 0, 'max_copies_per_run': 0, 'max_copies_24h': 0,
                  'max_active_adsets': 0, 'max_total_budget': 0, 'min_cooldown_hours': 24,
                  'min_check_minutes': 10}
SCALING_FIELDS = {'enabled': ('boolean', None, None), 'copies_per_run': ('integer', 1, 1000),
                  'copy_budget': ('money', .01, 100000), 'min_results': ('integer', 1, 100000),
                  'min_roi': ('number', 0, 100000), 'cooldown_hours': ('number', 0, 8760),
                  'max_copies_24h': ('integer', 1, 10000), 'max_active_adsets': ('integer', 1, 100000),
                  'max_total_budget': ('money', .01, 10000000)}
MODES = {'auto', 'confirm', 'notify', 'off'}
PREVIEW_TTL = 300


def default_config() -> dict:
    return {'context': {'geos': [], 'vertical': 'other', 'result_model': 'lead_to_sale',
                        'currency': 'USD', 'budget_mode': 'any'},
            'thresholds': {k: rules.DEFAULTS[k] for k in THRESHOLDS},
            'rule_modes': {k: ('off' if k == 'copy' else 'confirm' if k in
                              {'delete_stopped', 'expired_copies', 'roi_expired'} else 'auto') for k in RULE_CATALOG},
            'schedule': {'timezone': 'Europe/Samara', 'midnight': '00:00', 'copies': '14:00',
                         'review': '23:00', 'deletions': '03:00', 'check_minutes': 30},
            'scaling': {'enabled': False, 'copies_per_run': 1, 'copy_budget': 10, 'min_results': 13,
                        'min_roi': 0, 'cooldown_hours': 24, 'max_copies_24h': 1,
                        'max_active_adsets': 10, 'max_total_budget': 100}}


def _hash(value) -> str:
    import json
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@contextmanager
def _transaction():
    with db._lock:
        connection = db.conn()
        connection.execute('BEGIN IMMEDIATE')
        try:
            yield
            connection.execute('COMMIT')
        except BaseException:
            connection.execute('ROLLBACK')
            raise


def _object(value, allowed, field):
    if not isinstance(value, dict):
        raise PolicyError('Ожидается объект настроек', field=field)
    unknown = set(value) - set(allowed)
    if unknown:
        raise PolicyError('Неизвестное поле: ' + sorted(unknown)[0], field=field + '.' + sorted(unknown)[0])


def _typed(value, spec, field):
    kind, low, high = spec
    if kind == 'boolean':
        if type(value) is not bool:
            raise PolicyError('Ожидается переключатель да/нет', field=field)
        return value
    if isinstance(value, bool) or value is None:
        raise PolicyError('Ожидается число', field=field)
    if isinstance(value, str):
        value = value.strip().replace(',', '.')
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise PolicyError('Ожидается число', field=field) from None
    if not math.isfinite(number) or number < low or number > high or (kind == 'integer' and not number.is_integer()):
        raise PolicyError(f'Допустимое значение: {low}–{high}' + ('; целое' if kind == 'integer' else ''), field=field)
    return int(number) if kind == 'integer' else round(number, 6)


def get_limits(user_id: int) -> dict:
    row = db.one('SELECT * FROM rule_limits WHERE user_id=?', (int(user_id),))
    return {**DEFAULT_LIMITS, **(db.jload((row or {}).get('config'), {}) or {}),
            'revision': int((row or {}).get('revision') or 0)}


def update_limits(actor: int, user_id: int, config: dict) -> dict:
    if not access.scope_for(actor).all:
        raise PolicyError('Ограничения меняет только владелец', 403)
    _object(config, LIMIT_FIELDS, 'limits')
    result = {k: v for k, v in get_limits(user_id).items() if k != 'revision'}
    result.update({k: _typed(v, LIMIT_FIELDS[k], 'limits.' + k) for k, v in config.items()})
    if result['allow_auto_delete'] and not result['allow_delete']:
        raise PolicyError('Автоудаление требует разрешения удаления', field='limits.allow_auto_delete')
    with _transaction():
        db.exe('INSERT INTO rule_limits(user_id,config,updated_by,updated_at) VALUES (?,?,?,?) '
               'ON CONFLICT(user_id) DO UPDATE SET config=excluded.config,revision=rule_limits.revision+1,'
               'updated_by=excluded.updated_by,updated_at=excluded.updated_at',
               (int(user_id), db.jdump(result), actor, db.now()))
        db.audit(actor, 'rule_limits_changed', {'user_id': user_id, 'limits': result})
    return get_limits(user_id)


def normalize_config(config: dict, user_id: int, *, legacy: bool = False) -> dict:
    """Strict typed input. `legacy` is a server-only import path, never exposed by HTTP."""
    defaults = default_config()
    _object(config, defaults, 'config')
    result = copy.deepcopy(defaults)
    for section, value in config.items():
        _object(value, defaults[section], section)
        result[section].update(value)
    context = result['context']
    geos = context['geos']
    if not isinstance(geos, list) or len(geos) > 250 or any(not isinstance(g, str) or not re.fullmatch('[A-Za-z]{2}', g) for g in geos):
        raise PolicyError('ГЕО: список двухбуквенных кодов стран', field='context.geos')
    context['geos'] = sorted(set(g.upper() for g in geos))
    choices = {'vertical': {'nutra', 'sweepstakes', 'ecommerce', 'other'},
               'result_model': {'lead_to_sale', 'purchase', 'delayed_revenue'}, 'budget_mode': {'any', 'ABO', 'CBO'}}
    for key, values in choices.items():
        if not isinstance(context[key], str) or context[key] not in values:
            raise PolicyError('Неподдерживаемое значение', field='context.' + key)
    if not isinstance(context['currency'], str) or not re.fullmatch('[A-Za-z]{3}', context['currency']):
        raise PolicyError('Укажите трёхбуквенный код валюты', field='context.currency')
    context['currency'] = context['currency'].upper()
    for key, spec in THRESHOLDS.items():
        result['thresholds'][key] = _typed(result['thresholds'][key], spec, 'thresholds.' + key)
    if result['thresholds']['budget_min'] > result['thresholds']['budget_max']:
        raise PolicyError('Минимальный бюджет больше максимального', field='thresholds.budget_max')
    for key, value in result['rule_modes'].items():
        if not isinstance(value, str) or value not in MODES:
            raise PolicyError('Режим: auto, confirm, notify или off', field='rule_modes.' + key)
    schedule = result['schedule']
    try:
        ZoneInfo(schedule['timezone'])
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        raise PolicyError('Неизвестный часовой пояс IANA', field='schedule.timezone') from None
    for key in ('midnight', 'copies', 'review', 'deletions'):
        if schedule[key] is not None and (not isinstance(schedule[key], str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', schedule[key])):
            raise PolicyError('Время в формате ЧЧ:ММ или выключено', field='schedule.' + key)
    schedule['check_minutes'] = _typed(schedule['check_minutes'], ('integer', 10, 1440), 'schedule.check_minutes')
    for key, spec in SCALING_FIELDS.items():
        result['scaling'][key] = _typed(result['scaling'][key], spec, 'scaling.' + key)
    if legacy:
        return result
    if context['result_model'] != 'lead_to_sale':
        if result['rule_modes']['no_approve'] != 'off':
            raise PolicyError('Для этой модели отключите правило ожидания апрува', field='rule_modes.no_approve')
        if result['thresholds']['profit_hold_enabled']:
            raise PolicyError('Для этой модели ожидание ROI пока не поддерживается', field='thresholds.profit_hold_enabled')
    limits = get_limits(user_id)
    if schedule['check_minutes'] < limits['min_check_minutes']:
        raise PolicyError('Интервал меньше разрешённого владельцем', field='schedule.check_minutes')
    delete_modes = [result['rule_modes'][k] for k in ('delete_stopped', 'expired_copies', 'roi_expired')]
    if 'auto' in delete_modes and not limits['allow_auto_delete']:
        raise PolicyError('Владелец не разрешил автоматическое удаление', field='rule_modes.roi_expired')
    if any(v in {'confirm', 'auto'} for v in delete_modes) and not limits['allow_delete']:
        raise PolicyError('Владелец не разрешил удаление', field='rule_modes.delete_stopped')
    scaling = result['scaling']
    if scaling['enabled']:
        if not limits['allow_copy']:
            raise PolicyError('Владелец не разрешил масштабирование', field='scaling.enabled')
        for key, cap in [('copy_budget', 'max_copy_budget'), ('copies_per_run', 'max_copies_per_run'),
                         ('max_copies_24h', 'max_copies_24h'), ('max_active_adsets', 'max_active_adsets'),
                         ('max_total_budget', 'max_total_budget')]:
            if scaling[key] > limits[cap]:
                raise PolicyError('Превышен лимит владельца', field='scaling.' + key)
        if scaling['cooldown_hours'] < limits['min_cooldown_hours']:
            raise PolicyError('Интервал копирования меньше разрешённого', field='scaling.cooldown_hours')
        if result['rule_modes']['copy'] == 'off':
            raise PolicyError('Включите режим правила копирования', field='rule_modes.copy')
    return result


def refresh_context(rows: list[dict]) -> None:
    """Refresh current KT group membership once per collector/API, with no ad requests."""
    from .launcher import campaign_geo
    values = []
    for row in rows or []:
        if not str(row.get('id', '')).isdigit():
            continue
        context = {'geos': campaign_geo(row)['codes'], 'vertical': None,
                   'result_model': None, 'currency': None, 'budget_mode': 'any'}
        values.append((int(row['id']), int(row.get('group_id') or 0), db.jdump(context), row.get('state'), db.now()))
    with _transaction():
        db.exe('DELETE FROM rule_campaign_context')
        db.conn().executemany('INSERT INTO rule_campaign_context(keitaro_campaign_id,group_id,context,state,updated_at) '
                             'VALUES (?,?,?,?,?)', values)


def record_context(campaign: dict) -> None:
    """A targeted fresh read must not erase the collector's other campaign scopes."""
    from .launcher import campaign_geo
    if not campaign or not str(campaign.get('id', '')).isdigit():
        return
    context = {'geos': campaign_geo(campaign)['codes'], 'vertical': None, 'result_model': None,
               'currency': None, 'budget_mode': 'any'}
    db.exe('INSERT INTO rule_campaign_context(keitaro_campaign_id,group_id,context,state,updated_at) VALUES (?,?,?,?,?) '
           'ON CONFLICT(keitaro_campaign_id) DO UPDATE SET group_id=excluded.group_id,context=excluded.context,'
           'state=excluded.state,updated_at=excluded.updated_at',
           (int(campaign['id']), int(campaign.get('group_id') or 0), db.jdump(context), campaign.get('state'), db.now()))


def validate_launch(user_id: int, version_id: str, campaign: dict, account: str, ad_account: str,
                    *, accepted: bool = False, pinned: dict | None = None) -> dict:
    """Validate a pinned library version, independently of any FBTool creative/template spec."""
    _require_write(user_id)
    if not isinstance(version_id, str) or not version_id:
        raise PolicyError('Выберите сохранённую версию правил', field='rule_version_id')
    scope = access.scope_for(user_id)
    if not campaign or not scope.allows_group(campaign.get('group_id')):
        raise PolicyError('Кампания Keitaro недоступна', 403)
    reason = cabinets.may_launch(scope, account, ad_account)
    if reason:
        raise PolicyError(reason, 403)
    if accepted:
        # The saved server-created job grants use of its already accepted snapshot, not library editing access.
        stored = db.one('SELECT * FROM rule_preset_versions WHERE id=?', (version_id,))
        if not stored or not pinned or pinned.get('version_id') != version_id or pinned.get('config_hash') != stored['config_hash']:
            raise PolicyError('Сохранённая версия запуска не подтверждена', 409)
        version = _version(stored)
        preset = db.one('SELECT * FROM rule_presets WHERE id=?', (stored['preset_id'],))
    else:
        version, preset = version_for(user_id, version_id, assign=True)
        stored = db.one('SELECT * FROM rule_preset_versions WHERE id=?', (version_id,))
    cabinet = cabinets.owner_of(account, ad_account)
    owner = int(cabinet['user_id'])
    if accepted and int(pinned.get('owner_id') or 0) != owner:
        raise PolicyError('Владелец кабинета изменился после принятия запуска', 409)
    warnings = _validate_launch_config(version['config'], owner, campaign, account, ad_account)
    return {'version_id': version_id, 'preset_id': preset['id'], 'name': version.get('name') or preset['name'],
            'number': version['number'], 'config_hash': stored['config_hash'], 'owner_id': owner,
            'mode': (pinned or {}).get('mode', 'auto'), 'warnings': warnings}


def _validate_launch_config(config: dict, owner: int, campaign: dict, account: str, ad_account: str) -> list[str]:
    normalize_config(config, owner)  # legacy never grants permissions to a new campaign
    record_context(campaign)
    row = {'campaign_id': '', 'keitaro_campaign_id': campaign['id']}
    errors, warnings = _compatible(config, row)
    currencies = db.q("SELECT DISTINCT currency FROM fb_ads WHERE account_id=? AND ad_account_id=? AND currency IS NOT NULL AND currency<>''",
                      (str(account), str(ad_account)))
    if len(currencies) == 1 and currencies[0]['currency'].upper() != config['context']['currency']:
        errors.append('Валюта кабинета не совпадает с пресетом правил')
    if errors:
        raise PolicyError('; '.join(errors), 409, 'rule_version_id')
    return warnings


def launch_alternative(user_id: int, version_id: str, campaign: dict, account: str,
                       ad_accounts: list[str]) -> dict | None:
    """Propose an explicit new copy; never save, assign, or weaken the owner's limits."""
    version, _ = version_for(user_id, version_id, assign=True)
    original = normalize_config(version['config'], user_id, legacy=True)
    config, changes = copy.deepcopy(original), []
    owners = {int(user_id)} | {int(cabinets.owner_of(account, ad)['user_id']) for ad in ad_accounts}
    names = {'delete_stopped': 'Удаление остановленных адсетов', 'expired_copies': 'Удаление копий',
             'roi_expired': 'Удаление после ожидания ROI'}
    for owner in owners:
        limits = get_limits(owner)
        for key, name in names.items():
            mode = config['rule_modes'][key]
            if mode == 'auto' and not limits['allow_auto_delete']:
                mode = 'confirm' if limits['allow_delete'] else 'notify'
            if mode in ('auto', 'confirm') and not limits['allow_delete']:
                mode = 'notify'
            config['rule_modes'][key] = mode
        config['schedule']['check_minutes'] = max(config['schedule']['check_minutes'], limits['min_check_minutes'])
        scaling = config['scaling']
        fields = [('copy_budget', 'max_copy_budget'), ('copies_per_run', 'max_copies_per_run'),
                  ('max_copies_24h', 'max_copies_24h'), ('max_active_adsets', 'max_active_adsets'),
                  ('max_total_budget', 'max_total_budget')]
        if scaling['enabled'] and (not limits['allow_copy'] or any(scaling[key] > limits[cap] for key, cap in fields)
                                   or scaling['cooldown_hours'] < limits['min_cooldown_hours']):
            scaling['enabled'] = False
    for key, name in names.items():
        if config['rule_modes'][key] != original['rule_modes'][key]:
            mode = 'с подтверждением' if config['rule_modes'][key] == 'confirm' else 'только уведомление'
            changes.append(f'{name}: {mode} вместо автоматического действия')
    if config['scaling']['enabled'] != original['scaling']['enabled']:
        changes.append('Автоматическое масштабирование выключено: текущие лимиты владельца его не разрешают')
    if config['schedule']['check_minutes'] != original['schedule']['check_minutes']:
        changes.append(f"Интервал проверки: {config['schedule']['check_minutes']} минут по лимитам владельца")
    if not changes:
        return None
    try:
        normalize_config(config, user_id)
        for ad in ad_accounts:
            _validate_launch_config(config, int(cabinets.owner_of(account, ad)['user_id']), campaign, account, ad)
    except PolicyError:
        return None
    return {'config': config, 'changes': changes}


def attach_launch_policy(user_id: int, campaign_id: str, pinned: dict) -> None:
    """Bind a correlated real campaign to the accepted snapshot; no Meta operation is performed."""
    row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (str(campaign_id),))
    if not row or not can_manage(user_id, campaign_id):
        raise PolicyError('Нет доступа к созданной кампании', 403)
    version = db.one('SELECT * FROM rule_preset_versions WHERE id=?', (pinned.get('version_id'),))
    if not version or version['config_hash'] != pinned.get('config_hash') or _campaign_owner(row) != int(pinned.get('owner_id') or 0):
        raise PolicyError('Версия или владелец запуска изменились', 409)
    normalize_config(db.jload(version['config'], {}), _campaign_owner(row))
    if row.get('rule_version_id'):
        if row['rule_version_id'] == version['id']:
            return
        raise PolicyError('Созданной кампании уже назначены другие правила', 409)
    db.exe('UPDATE fb_campaigns SET rule_version_id=?,rule_mode=?,rule_cycle_handling=?,rule_revision=rule_revision+1,'
           'rule_assigned_by=?,rule_assigned_at=? WHERE campaign_id=?',
           (version['id'], pinned.get('mode', 'auto'), 'preserve', user_id, db.now(), campaign_id))


def _campaign_owner(row: dict) -> int:
    cabinet = cabinets.owner_of(row.get('account'), row.get('ad_account'))
    return int((cabinet or {}).get('user_id') or row.get('created_by') or 0)


def can_manage(user_id: int, campaign_id: str) -> bool:
    scope = access.scope_for(user_id)
    row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (str(campaign_id),))
    if not row or not scope.can_write:
        return False
    if scope.all:
        return True
    cabinet = cabinets.owner_of(row.get('account'), row.get('ad_account'))
    if not cabinet or int(cabinet['user_id']) != int(user_id):
        return False
    context = db.one('SELECT group_id FROM rule_campaign_context WHERE keitaro_campaign_id=?', (row.get('keitaro_campaign_id'),))
    return bool(context and scope.allows_group(context['group_id']))


def campaign_context(row: dict) -> dict:
    kt = db.one('SELECT * FROM rule_campaign_context WHERE keitaro_campaign_id=?', (row.get('keitaro_campaign_id'),)) or {}
    context = db.jload(kt.get('context'), {}) or {}
    currencies = db.q("SELECT DISTINCT currency FROM fb_ads WHERE campaign_id=? AND currency IS NOT NULL AND currency<>''",
                      (row['campaign_id'],))
    if len(currencies) == 1:
        context['currency'] = str(currencies[0]['currency']).upper()
    # Existing spend/revenue rules are denominated in USD; never assume another currency from a name.
    context.setdefault('currency', None)
    return {**context, 'group_id': kt.get('group_id'), 'known': bool(kt)}


def effective(campaign_id: str) -> dict | None:
    row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (str(campaign_id),))
    if not row or not row.get('rule_version_id'):
        return None
    version = db.one('SELECT v.*,p.name AS preset_name,p.owner_id FROM rule_preset_versions v JOIN rule_presets p ON p.id=v.preset_id '
                     'WHERE v.id=?', (row['rule_version_id'],))
    if not version:
        return None
    return {'version_id': version['id'], 'preset_id': version['preset_id'], 'name': version.get('name') or version['preset_name'],
            'number': version['number'], 'config': db.jload(version['config'], {}), 'legacy': bool(version['legacy']),
            'mode': row.get('rule_mode') or 'auto', 'assignment_revision': int(row.get('rule_revision') or 0),
            'owner_id': _campaign_owner(row), 'cycle_handling': row.get('rule_cycle_handling') or 'preserve'}


def campaigns_for(user_id: int) -> list[dict]:
    rows = []
    for row in db.q('SELECT * FROM fb_campaigns WHERE deleted_at IS NULL ORDER BY created_at DESC,campaign_id'):
        if not can_manage(user_id, row['campaign_id']):
            continue
        row['context'] = campaign_context(row)
        row['policy'] = row['rule_preset'] = effective(row['campaign_id'])
        rows.append(row)
    return rows


def _require_write(user_id: int):
    if not access.scope_for(user_id).can_write:
        raise PolicyError('Недостаточно прав', 403)


def _preset(user_id: int, preset_id: str, *, edit=False) -> dict:
    row = db.one('SELECT * FROM rule_presets WHERE id=?', (str(preset_id),))
    scope = access.scope_for(user_id)
    if not row or not scope.active or (int(row['owner_id']) != int(user_id) and not scope.all and
                                      (row['visibility'] != 'shared' or edit)):
        raise PolicyError('Пресет не найден', 404)
    if edit:
        _require_write(user_id)
    return row


def _version(row: dict) -> dict:
    return {'id': row['id'], 'number': row['number'], 'config': db.jload(row['config'], {}),
            'legacy': bool(row['legacy']), 'created_at': row['created_at'], 'preset_id': row['preset_id'],
            'name': row.get('name')}


def version_for(user_id: int, version_id: str, *, assign=False) -> tuple[dict, dict]:
    row = db.one('SELECT * FROM rule_preset_versions WHERE id=?', (str(version_id),))
    if not row:
        raise PolicyError('Версия не найдена', 404)
    preset = _preset(user_id, row['preset_id'])
    if assign and preset['archived_at']:
        raise PolicyError('Архивный пресет нельзя назначать', 409)
    return _version(row), preset


def detail(user_id: int, preset_id: str) -> dict:
    row = _preset(user_id, preset_id)
    versions = [_version(v) for v in db.q('SELECT * FROM rule_preset_versions WHERE preset_id=? ORDER BY number DESC', (preset_id,))]
    scope = access.scope_for(user_id)
    used = [c for c in db.q('SELECT campaign_id FROM fb_campaigns WHERE rule_version_id IN '
                           '(SELECT id FROM rule_preset_versions WHERE preset_id=?)', (preset_id,))
            if can_manage(user_id, c['campaign_id'])]
    can_edit = scope.can_write and (scope.all or int(row['owner_id']) == int(user_id))
    return {'preset': {k: row[k] for k in ('id', 'name', 'owner_id', 'visibility', 'archived_at', 'created_at', 'updated_at')} |
                     {'can_edit': scope.can_write and (scope.all or int(row['owner_id']) == int(user_id)),
                      'latest_version': versions[0] if versions else None, 'usage_count': len(used),
                      'has_draft': bool(versions and (db.jload(row['draft_config'], {}) != versions[0]['config'] or
                                                     (row.get('draft_name') or row['name']) != (versions[0].get('name') or row['name'])))},
            'versions': versions, 'draft': {'revision': row['draft_revision'], 'name': row.get('draft_name') or row['name'],
                                          'config': db.jload(row['draft_config'], {})} if can_edit else None,
            'limits': get_limits(row['owner_id'] if can_edit else user_id)}


def list_presets(user_id: int) -> list[dict]:
    scope = access.scope_for(user_id)
    rows = db.q('SELECT id FROM rule_presets WHERE owner_id=? OR visibility=?' + (' OR 1=1' if scope.all else '') +
                ' ORDER BY updated_at DESC,id', (int(user_id), 'shared')) if scope.active else []
    return [detail(user_id, r['id'])['preset'] for r in rows]


def _name(value) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120 or any(ord(c) < 32 for c in value):
        raise PolicyError('Название: от 1 до 120 символов', field='name')
    return value.strip()


def _insert_version(preset_id, config, user_id, legacy=False):
    row = db.one('SELECT MAX(number) AS number FROM rule_preset_versions WHERE preset_id=?', (preset_id,))
    number = int((row or {}).get('number') or 0) + 1
    vid = secrets.token_hex(12)
    preset = db.one('SELECT name,draft_name FROM rule_presets WHERE id=?', (preset_id,))
    db.exe('INSERT INTO rule_preset_versions(id,preset_id,number,config,legacy,config_hash,created_by,created_at,name) '
           'VALUES (?,?,?,?,?,?,?,?,?)', (vid, preset_id, number, db.jdump(config), int(legacy), _hash(config), user_id,
                                         db.now(), preset.get('draft_name') or preset['name']))
    return vid


def create(user_id: int, name: str, config: dict | None = None, *, from_campaign_id=None, clone_id=None,
           visibility='private') -> dict:
    _require_write(user_id)
    if not isinstance(visibility, str) or visibility not in {'private', 'shared'} or (visibility == 'shared' and not access.scope_for(user_id).all):
        raise PolicyError('Командными пресетами управляет владелец', 403, 'visibility')
    if sum(v is not None for v in (config, from_campaign_id, clone_id)) > 1:
        raise PolicyError('Выберите один источник настроек')
    if clone_id is not None:
        source = detail(user_id, str(clone_id))
        config = source['preset']['latest_version']['config']
    elif from_campaign_id is not None:
        if not can_manage(user_id, str(from_campaign_id)):
            raise PolicyError('Кампания недоступна', 404)
        current = effective(str(from_campaign_id))
        row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (str(from_campaign_id),))
        config = current['config'] if current else legacy_config(row)
    config = normalize_config(config if config is not None else default_config(), user_id)
    name = _name(name)
    pid, now = secrets.token_hex(10), db.now()
    with _transaction():
        db.exe('INSERT INTO rule_presets(id,owner_id,name,visibility,created_at,updated_at,draft_config) VALUES (?,?,?,?,?,?,?)',
               (pid, int(user_id), name, visibility, now, now, db.jdump(config)))
        _insert_version(pid, config, user_id)
        db.audit(user_id, 'rule_preset_created', {'id': pid})
    return detail(user_id, pid)


def save_draft(user_id: int, preset_id: str, name, config, revision: int) -> dict:
    row = _preset(user_id, preset_id, edit=True)
    config = normalize_config(config, row['owner_id'])
    name = _name(name)
    with _transaction():
        current = _preset(user_id, preset_id, edit=True)
        if type(revision) is not int or revision != current['draft_revision']:
            raise PolicyError('Черновик уже изменён. Обновите данные', 409, code='revision_conflict')
        db.exe('UPDATE rule_presets SET draft_name=?,draft_config=?,draft_revision=draft_revision+1,updated_at=? WHERE id=?',
               (name, db.jdump(config), db.now(), preset_id))
    return detail(user_id, preset_id)


def save_version(user_id: int, preset_id: str, name, config, revision: int) -> dict:
    row = _preset(user_id, preset_id, edit=True)
    config = normalize_config(config, row['owner_id'])
    name = _name(name)
    with _transaction():
        current = _preset(user_id, preset_id, edit=True)
        if type(revision) is not int or revision != current['draft_revision']:
            raise PolicyError('Черновик уже изменён. Обновите данные', 409, code='revision_conflict')
        db.exe('UPDATE rule_presets SET name=?,draft_name=?,draft_config=?,draft_revision=draft_revision+1,updated_at=? WHERE id=?',
               (name, name, db.jdump(config), db.now(), preset_id))
        vid = _insert_version(preset_id, config, user_id)
        db.audit(user_id, 'rule_preset_version_saved', {'preset_id': preset_id, 'version_id': vid})
    return detail(user_id, preset_id)


def archive(user_id: int, preset_id: str, archived: bool) -> dict:
    _preset(user_id, preset_id, edit=True)
    if type(archived) is not bool:
        raise PolicyError('archived должен быть переключателем', field='archived')
    db.exe('UPDATE rule_presets SET archived_at=?,updated_at=? WHERE id=?', (db.now() if archived else None, db.now(), preset_id))
    db.audit(user_id, 'rule_preset_archived', {'preset_id': preset_id, 'archived': archived})
    return detail(user_id, preset_id)


def _compatible(config: dict, row: dict) -> tuple[list[str], list[str]]:
    context, wanted = campaign_context(row), config['context']
    errors, warnings = [], []
    if not context.get('known'):
        errors.append('Нет актуального контекста кампании Keitaro')
    if wanted['geos'] and (not context.get('geos') or not set(context['geos']).issubset(wanted['geos'])):
        errors.append('ГЕО кампании не совпадает с пресетом')
    if context.get('currency') and wanted['currency'] != context['currency']:
        errors.append('Валюта кампании не совпадает с пресетом')
    elif not context.get('currency'):
        warnings.append('Валюта кабинета ещё не подтверждена: денежные действия требуют свежей сверки')
    if context.get('result_model') and wanted['result_model'] != context['result_model']:
        errors.append('Модель результата не совпадает с кампанией')
    elif not context.get('result_model'):
        warnings.append('Модель результата не указана в Keitaro: используется явный выбор в пресете')
    if wanted['budget_mode'] != 'any':
        if context.get('budget_mode') in (None, 'any'):
            warnings.append('Режим бюджета пока не подтверждён; перед ростом требуется свежая проверка')
        elif context['budget_mode'] != wanted['budget_mode']:
            errors.append('Режим бюджета кампании не совпадает с пресетом')
    return errors, warnings


def _snapshot_actions(config: dict, campaign_id: str, *, mode='auto', cycle_handling='preserve') -> list[dict]:
    """Read-only estimate, explicitly marked as cached and never used as execution authorization."""
    from . import policy
    actions = []
    for state in db.q('SELECT * FROM fb_adsets WHERE campaign_id=? AND deleted_at IS NULL', (campaign_id,)):
        snap = db.one("SELECT * FROM fb_journal WHERE adset_id=? AND event='check' ORDER BY id DESC LIMIT 1", (state['adset_id'],))
        if not snap:
            continue
        if any(snap.get(key) is None for key in ('spend', 'leads', 'sales', 'revenue')):
            continue  # Missing evidence is not a zero and cannot predict a monetary decision.
        cfg = policy.config_to_rules(config)
        if state.get('stage') in (rules.WAIT_PROFIT, rules.WAIT_APPROVE, rules.WAIT_COPIES):
            frozen = db.jload(state.get('rule_cycle_config'), {})
            if not frozen:
                previous = effective(campaign_id)
                frozen = previous['config'] if previous else legacy_config(db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (campaign_id,)))
            cfg.update(frozen.get('thresholds', {}))
        view = rules.AdsetView(adset_id=state['adset_id'], campaign_id=campaign_id,
                              status=snap.get('status') or 'UNKNOWN', ad_status=state.get('last_ad_status') or 'UNKNOWN',
                              spend=float(snap.get('spend') or 0), leads=int(snap.get('leads') or 0),
                              sales=int(snap.get('sales') or 0), revenue=float(snap.get('revenue') or 0),
                              stage=state.get('stage') or 'new', ad_paused_at=state.get('ad_paused_at') or '')
        decision = rules.decide(view, cfg)
        action = None
        if (cfg['profit_hold_enabled'] and config['rule_modes']['roi_hold'] != 'off' and
                view.stage not in (rules.WAIT_PROFIT, rules.WAIT_APPROVE, rules.WAIT_COPIES) and
                not view.parent_blocked and view.leads >= cfg['profit_hold_min_leads'] and
                view.spend > 0 and view.revenue <= view.spend and view.ad_running):
            action = {'adset_id': state['adset_id'], 'action': 'stop_ad', 'rule_key': 'roi_hold', 'reason': 'ROI ≤ 0 после порога результатов', 'snapshot_at': snap['ts']}
        elif decision:
            action = {'adset_id': state['adset_id'], 'action': decision.action, 'rule_key': policy.key_for(decision),
                      'reason': decision.reason, 'snapshot_at': snap['ts']}
        if action:
            action_mode = mode if mode != 'auto' else config['rule_modes'][action['rule_key']]
            if cycle_handling == 'confirm' and view.stage in (rules.WAIT_PROFIT, rules.WAIT_APPROVE, rules.WAIT_COPIES) and action_mode == 'auto':
                action_mode = 'confirm'
            action.update(mode=action_mode, will_execute=action_mode == 'auto')
            actions.append(action)
    return actions


def preview_assignment(user_id: int, version_id: str, campaign_ids: list, mode='auto', cycle_handling='preserve') -> dict:
    _require_write(user_id)
    version, preset = version_for(user_id, version_id, assign=True)
    if not isinstance(mode, str) or mode not in {'auto', 'observe', 'paused'} or not isinstance(cycle_handling, str) or cycle_handling not in {'preserve', 'confirm'}:
        raise PolicyError('Неизвестный режим назначения')
    if not isinstance(campaign_ids, list) or not campaign_ids or len(campaign_ids) > 500 or any(not isinstance(v, str) or not v for v in campaign_ids):
        raise PolicyError('Выберите от 1 до 500 кампаний', field='campaign_ids')
    ids = list(dict.fromkeys(campaign_ids))
    errors, warnings, targets, holds, changes, guards = [], [], [], [], [], []
    for cid in ids:
        if not can_manage(user_id, cid):
            errors.append({'campaign_id': cid, 'message': 'Кампания недоступна'})
            continue
        row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (cid,))
        owner = _campaign_owner(row)
        try:
            normalize_config(version['config'], owner, legacy=version['legacy'] and row.get('rule_version_id') == version['id'])
        except PolicyError as error:
            errors.append({'campaign_id': cid, 'message': str(error), 'field': error.field})
        incompatible, uncertain = _compatible(version['config'], row)
        errors.extend({'campaign_id': cid, 'message': e} for e in incompatible)
        warnings.extend({'campaign_id': cid, 'message': e} for e in uncertain)
        current = effective(cid)
        targets.append({'campaign_id': cid, 'name': row.get('name'), 'revision': int(row.get('rule_revision') or 0),
                        'current': current, 'actions': _snapshot_actions(version['config'], cid, mode=mode, cycle_handling=cycle_handling)})
        before = current['config'] if current else legacy_config(row)
        for section in version['config']:
            for key, value in version['config'][section].items():
                if before.get(section, {}).get(key) != value:
                    changes.append({'campaign_id': cid, 'field': section + '.' + key, 'before': before.get(section, {}).get(key), 'after': value})
        for s in db.q("SELECT adset_id,stage,ad_paused_at,profit_hold_started_at,profit_hold_until FROM fb_adsets "
                      "WHERE campaign_id=? AND stage IN ('wait_profit','wait_approve','wait_copies')", (cid,)):
            holds.append({**s, 'campaign_id': cid, 'handling': cycle_handling})
        guards.append({'campaign_id': cid, 'revision': int(row.get('rule_revision') or 0),
                       'owner_id': owner, 'account': row['account'], 'ad_account': row['ad_account'],
                       'context_hash': _hash(campaign_context(row)), 'limits_hash': _hash(get_limits(owner))})
    if not db.setting_bool('fb_autopilot'):
        warnings.append({'message': 'Общий автопилот выключен: назначение не включает его'})
    if not db.setting_bool('write_enabled'):
        warnings.append({'message': 'Только чтение: применение заблокировано'})
    result = {'id': secrets.token_hex(12), 'expires_at': time.time() + PREVIEW_TTL, 'targets': targets,
              'changes': changes, 'active_holds': holds, 'warnings': warnings, 'errors': errors, 'can_apply': not errors,
              'version_id': version_id, 'mode': mode, 'cycle_handling': cycle_handling,
              'statistics_source': 'latest_journal', 'statistics_note': 'Оценка по сохранённым снимкам; исполнение требует свежих данных'}
    payload = {**result, 'guards': guards, 'campaign_ids': ids}
    db.exe('INSERT INTO rule_assignment_previews(id,user_id,version_id,payload,expires_at,created_at) VALUES (?,?,?,?,?,?)',
           (result['id'], int(user_id), version_id, db.jdump(payload), result['expires_at'], db.now()))
    return result


def apply_assignment(user_id: int, preview_id: str, idempotency_key: str) -> dict:
    _require_write(user_id)
    if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 120:
        raise PolicyError('Нужен ключ повторного запроса', field='idempotency_key')
    with _transaction():
        done = db.one('SELECT * FROM rule_assignment_requests WHERE user_id=? AND idempotency_key=?', (int(user_id), idempotency_key))
        if done:
            if done['preview_id'] != preview_id:
                raise PolicyError('Ключ уже использован для другого назначения', 409)
            return db.jload(done['result'], {})
        if not db.setting_bool('write_enabled'):
            raise PolicyError('Сейчас включён режим только чтения', 403)
        row = db.one('SELECT * FROM rule_assignment_previews WHERE id=? AND user_id=?', (preview_id, int(user_id)))
        if not row:
            raise PolicyError('Предпросмотр не найден', 404)
        if row['expires_at'] <= time.time():
            raise PolicyError('Предпросмотр устарел: проверьте назначение ещё раз', 409, code='preview_expired')
        payload = db.jload(row['payload'], {})
        if row['applied_at']:
            raise PolicyError('Это назначение уже применено', 409)
        if not payload.get('can_apply'):
            raise PolicyError('Сначала устраните ошибки предпросмотра', 409)
        version, _ = version_for(user_id, row['version_id'], assign=True)
        for guard in payload['guards']:
            cid = guard['campaign_id']
            campaign = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (cid,))
            if not campaign or not can_manage(user_id, cid):
                raise PolicyError('Доступ к одной из кампаний изменился', 409)
            if int(campaign.get('rule_revision') or 0) != guard['revision'] or _campaign_owner(campaign) != guard['owner_id'] or campaign['account'] != guard['account'] or campaign['ad_account'] != guard['ad_account']:
                raise PolicyError('Кампания уже изменена: повторите предпросмотр', 409, code='assignment_conflict')
            if _hash(campaign_context(campaign)) != guard['context_hash'] or _hash(get_limits(guard['owner_id'])) != guard['limits_hash']:
                raise PolicyError('Контекст или лимиты изменились: повторите предпросмотр', 409)
            normalize_config(version['config'], guard['owner_id'], legacy=version['legacy'] and campaign.get('rule_version_id') == version['id'])
            if _compatible(version['config'], campaign)[0]:
                raise PolicyError('Контекст больше не совместим', 409)
        for guard in payload['guards']:
            cid = guard['campaign_id']
            # Preserve original cycle terms before changing its future policy; timestamps are never touched.
            previous = effective(cid)
            snapshot = previous['config'] if previous else legacy_config(db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (cid,)))
            db.exe("UPDATE fb_adsets SET rule_cycle_config=COALESCE(rule_cycle_config,?),rule_cycle_version_id=COALESCE(rule_cycle_version_id,?),"
                   "rule_cycle_mode=COALESCE(rule_cycle_mode,?) WHERE campaign_id=? AND stage IN ('wait_profit','wait_approve','wait_copies')",
                   (db.jdump(snapshot), (previous or {}).get('version_id'), (previous or {}).get('mode', 'auto'), cid))
            db.exe('UPDATE fb_campaigns SET rule_version_id=?,rule_mode=?,rule_cycle_handling=?,rule_revision=rule_revision+1,'
                   'rule_assigned_by=?,rule_assigned_at=?,updated_at=? WHERE campaign_id=?',
                   (version['id'], payload['mode'], payload['cycle_handling'], int(user_id), db.now(), db.now(), cid))
            # An already sent request must be reconciled by its worker, not described as cancelled here.
            db.exe("UPDATE fb_proposals SET status='cancelled',error=? WHERE campaign_id=? AND status IN ('pending','approved') AND executed_at IS NULL",
                   ('Назначена новая версия правил; требуется свежая проверка', cid))
        result = {'applied': len(payload['guards']), 'version_id': version['id'], 'mode': payload['mode']}
        db.exe('UPDATE rule_assignment_previews SET applied_at=?,result=? WHERE id=?', (db.now(), db.jdump(result), preview_id))
        db.exe('INSERT INTO rule_assignment_requests(user_id,idempotency_key,preview_id,result,created_at) VALUES (?,?,?,?,?)',
               (int(user_id), idempotency_key, preview_id, db.jdump(result), db.now()))
        db.audit(user_id, 'rule_assignments_applied', {**result, 'campaign_ids': payload['campaign_ids']})
        return result


def legacy_config(row: dict) -> dict:
    cfg = {**rules.DEFAULTS, **(db.jload(db.get_setting('fb_rules'), {}) or {})}
    overrides = db.jload(db.get_setting('fb_rules_overrides'), {}) or {}
    cfg.update(overrides.get(str(row.get('keitaro_campaign_id') or ''), {}) or {})
    config = default_config()
    config['thresholds'].update({k: cfg[k] for k in THRESHOLDS})
    config['thresholds']['profit_hold_enabled'] = bool(cfg.get('profit_hold_enabled') is True and
        str(cfg.get('profit_hold_account')) == str(row.get('account')) and
        str(cfg.get('profit_hold_ad_account')) == str(row.get('ad_account')))
    actions = set(cfg.get('auto_actions') or [])
    mapping = {'stop_no_results': 'stop_adset', 'stop_cpl': 'stop_adset', 'day_stop': 'stop_adset',
               'no_approve': 'stop_ad', 'resume': 'start_adset', 'copies_failed': 'stop_ad',
               'roi_hold': 'stop_ad', 'roi_resume': 'start_ad'}
    for key, action in mapping.items():
        config['rule_modes'][key] = 'auto' if action in actions else 'confirm'
    config['rule_modes']['roi_expired'] = 'auto' if config['thresholds']['profit_hold_enabled'] else 'confirm'
    config['schedule'].update({'timezone': 'Europe/Moscow', 'check_minutes': int(db.get_setting('fb_check_every_min') or 30)})
    config['scaling'].update({'enabled': bool(cfg.get('auto_duplication')), 'min_results': 1, 'min_roi': 0,
                             'copies_per_run': max(1, int(row.get('copies_per_day') or 1)),
                             'copy_budget': cfg['budget_min']})
    config['rule_modes']['copy'] = 'auto' if config['scaling']['enabled'] else 'off'
    context = campaign_context(row)
    if context.get('geos'):
        config['context']['geos'] = context['geos']
    if context.get('currency'):
        config['context']['currency'] = context['currency']
    return config


def import_legacy() -> dict:
    """Explicit once-per-campaign import. Never called by db.conn or automatically by HTTP."""
    count, presets = 0, []
    with _transaction():
        for row in db.q('SELECT * FROM fb_campaigns WHERE rule_version_id IS NULL AND managed=1 AND deleted_at IS NULL'):
            owner = _campaign_owner(row)
            if not owner:
                continue
            config = normalize_config(legacy_config(row), owner, legacy=True)
            key = f'owner:{owner}:' + _hash(config)
            existing = db.one('SELECT * FROM rule_presets WHERE legacy_key=?', (key,))
            if existing:
                version = db.one('SELECT id FROM rule_preset_versions WHERE preset_id=? ORDER BY number LIMIT 1', (existing['id'],))['id']
            else:
                pid = secrets.token_hex(10)
                name = ('Текущие правила · ' + ', '.join(config['context']['geos']) +
                        (f" · KT {row.get('keitaro_campaign_id')}" if config['thresholds']['profit_hold_enabled'] else ''))[:120]
                db.exe('INSERT INTO rule_presets(id,owner_id,name,created_at,updated_at,draft_config,legacy_key) VALUES (?,?,?,?,?,?,?)',
                       (pid, owner, name, db.now(), db.now(), db.jdump(config), key))
                version = _insert_version(pid, config, owner, legacy=True)
                presets.append(pid)
            db.exe('UPDATE fb_campaigns SET rule_version_id=?,rule_revision=rule_revision+1,rule_assigned_by=?,rule_assigned_at=? '
                   'WHERE campaign_id=? AND rule_version_id IS NULL', (version, owner, db.now(), row['campaign_id']))
            frozen = legacy_config(row)
            db.exe("UPDATE fb_adsets SET rule_cycle_config=COALESCE(rule_cycle_config,?),"
                   "rule_cycle_version_id=COALESCE(rule_cycle_version_id,?),rule_cycle_mode=COALESCE(rule_cycle_mode,'auto') "
                   "WHERE campaign_id=? AND stage IN ('wait_profit','wait_approve','wait_copies')",
                   (db.jdump(frozen), version, row['campaign_id']))
            count += 1
        if count:
            db.audit(None, 'rule_legacy_imported', {'campaigns': count, 'presets': presets})
    return {'imported': count, 'presets': presets}


def set_default(user_id: int, version_id: str, keitaro_campaign_id=None, context=None) -> dict:
    _require_write(user_id)
    version, _ = version_for(user_id, version_id, assign=True)
    normalize_config(version['config'], user_id)
    context = {} if context is None else context
    _object(context, default_config()['context'], 'context')
    if keitaro_campaign_id is not None:
        if isinstance(keitaro_campaign_id, bool) or not str(keitaro_campaign_id).isdigit():
            raise PolicyError('Неверный ID Keitaro', field='keitaro_campaign_id')
        keitaro_campaign_id = int(keitaro_campaign_id)
        kt = db.one('SELECT group_id FROM rule_campaign_context WHERE keitaro_campaign_id=?', (int(keitaro_campaign_id),))
        if not kt or not access.scope_for(user_id).allows_group(kt['group_id']):
            raise PolicyError('Кампания Keitaro недоступна', 403)
        errors, _ = _compatible(version['config'], {'campaign_id': '', 'keitaro_campaign_id': keitaro_campaign_id})
        if errors:
            raise PolicyError('; '.join(errors), field='keitaro_campaign_id')
    if context:
        # Normalize a partial context, retaining only explicitly selected match keys.
        validated = normalize_config({'context': context}, user_id)['context']
        context = {key: validated[key] for key in context}
    key = _hash({'kt': keitaro_campaign_id, 'context': context})
    db.exe('INSERT INTO rule_preset_defaults(id,user_id,keitaro_campaign_id,context,context_hash,version_id,created_at) '
           'VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id,context_hash) DO UPDATE SET version_id=excluded.version_id,created_at=excluded.created_at',
           (secrets.token_hex(10), int(user_id), keitaro_campaign_id, db.jdump(context), key, version_id, db.now()))
    return {'version_id': version_id, 'keitaro_campaign_id': keitaro_campaign_id, 'context': context}


def select_default(user_id: int, keitaro_campaign_id: int, context: dict | None = None,
                   *, include_incompatible: bool = False) -> dict | None:
    context = context or {}
    scope = access.scope_for(user_id)
    kt = db.one('SELECT group_id FROM rule_campaign_context WHERE keitaro_campaign_id=?', (keitaro_campaign_id,))
    if not scope.can_write or not kt or not scope.allows_group(kt['group_id']):
        return None
    rows = db.q('SELECT * FROM rule_preset_defaults WHERE user_id=? ORDER BY created_at DESC,id', (int(user_id),))
    candidates = []
    for row in rows:
        if row['keitaro_campaign_id'] is not None and int(row['keitaro_campaign_id']) != int(keitaro_campaign_id):
            continue
        wanted = db.jload(row['context'], {})
        if any(context.get(k) != v for k, v in wanted.items()):
            continue
        try:
            version, preset = version_for(user_id, row['version_id'], assign=True)
            if not include_incompatible:
                normalize_config(version['config'], user_id)
                if _compatible(version['config'], {'campaign_id': '', 'keitaro_campaign_id': keitaro_campaign_id})[0]:
                    continue
        except PolicyError:
            continue
        score = (row['keitaro_campaign_id'] == int(keitaro_campaign_id), len(wanted))
        candidates.append((score, {**version, 'name': version.get('name') or preset['name'],
                                   'owner_id': int(user_id), 'version_id': version['id']}))
    if not candidates:
        return None
    best = max(score for score, _ in candidates)
    matched = {version['id']: version for score, version in candidates if score == best}
    return next(iter(matched.values())) if len(matched) == 1 else None


def remove_default(user_id: int, default_id: str) -> dict:
    _require_write(user_id)
    row = db.one('SELECT * FROM rule_preset_defaults WHERE id=? AND user_id=?', (default_id, int(user_id)))
    if not row:
        raise PolicyError('Выбор по умолчанию не найден', 404)
    db.exe('DELETE FROM rule_preset_defaults WHERE id=? AND user_id=?', (default_id, int(user_id)))
    db.audit(user_id, 'rule_default_removed', {'id': default_id})
    return {'ok': True}


def capabilities(user_id: int) -> dict:
    scope = access.scope_for(user_id)
    def fields(source):
        return {k: {'type': v[0], 'min': v[1], 'max': v[2]} for k, v in source.items()}
    return {'can_edit': scope.can_write, 'can_manage_shared': scope.all, 'can_edit_limits': scope.all,
            'limits': get_limits(user_id), 'limit_fields': fields(LIMIT_FIELDS), 'default_config': default_config(),
            'threshold_fields': fields(THRESHOLDS), 'scaling_fields': fields(SCALING_FIELDS),
            'rule_catalog': [{'key': k, 'label': label, 'modes': sorted(MODES)} for k, label in RULE_CATALOG.items()],
            'assignment_modes': ['auto', 'observe', 'paused'], 'preview_ttl_seconds': PREVIEW_TTL,
            'supported_currencies': ['USD'], 'unsupported': ['automatic_budget_increase', 'custom_formulas']}

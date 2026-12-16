"""Behavioral regressions from the independent rule preset runtime review."""
from datetime import datetime, timedelta, timezone

import pytest

from app import autopilot as A, db, policy, rules as R
from tests.conftest import OWNER
from tests.test_autopilot import ap, run, CAMP, ACC, AD
from tests.test_policy_runtime import assigned


def test_confirm_proposal_survives_regular_check(ap, monkeypatch):
    b = assigned(monkeypatch)
    b['config']['rule_modes']['stop_no_results'] = 'confirm'
    ap.fb.add('a', 's', spend=1)
    result = run(A.check(send=False))
    assert len(result['proposals']) == 1
    proposal = db.one('SELECT * FROM fb_proposals WHERE id=?', (result['proposals'][0],))
    assert proposal['status'] == 'pending'


def test_real_yes_executes_confirmed_stop(ap, monkeypatch):
    b = assigned(monkeypatch)
    b['config']['rule_modes']['stop_no_results'] = 'confirm'
    ap.fb.add('a', 's', spend=1)
    v = run(A.collect())[0]
    p = run(A.propose(v, R.Decision('stop_adset', '8', 'review'), send=False))
    run(A.answer(p['id'], 'yes', OWNER['id']))
    assert ('status', ACC, ('s',), 'stop') in ap.fb.calls
    assert db.one('SELECT status FROM fb_proposals WHERE id=?', (p['id'],))['status'] == 'done'


def copy_setup(monkeypatch, *, max_active=100, max_budget=1000):
    b = assigned(monkeypatch)
    b['config']['scaling'].update(enabled=True, max_copies_24h=100,
        max_active_adsets=max_active, max_total_budget=max_budget, copies_per_run=1,
        copy_budget=10, cooldown_hours=24)
    b['config']['rule_modes']['copy'] = 'auto'
    monkeypatch.setattr(policy, 'owner_limits', lambda uid: dict(
        allow_copy=True, max_copies_per_run=10, max_copies_24h=100,
        max_copy_budget=10, max_active_adsets=max_active, max_total_budget=max_budget,
        min_cooldown_hours=24))
    return b


def source(s):
    return R.AdsetView(s, campaign_id=CAMP, account=ACC, ad_account=AD,
        leads=15, sales=1, spend=5, revenue=20, daily_budget=10)


def test_unresolved_external_copy_reserves_active_capacity(ap, monkeypatch):
    copy_setup(monkeypatch, max_active=1)
    rid = policy.reserve_copy(source('s1'), 1)
    policy.finish_copy(rid, [])
    with pytest.raises(ValueError):
        policy.reserve_copy(source('s2'), 1)


def test_unknown_copy_budget_stays_reserved_after_24h(ap, monkeypatch):
    copy_setup(monkeypatch, max_budget=10)
    rid = policy.reserve_copy(source('s1'), 1)
    policy.finish_copy(rid, [])
    db.exe('UPDATE policy_copy_reservations SET created_at=? WHERE id=?',
        ((policy._utc() - timedelta(hours=25)).isoformat(), rid))
    with pytest.raises(ValueError):
        policy.reserve_copy(source('s2'), 1)


def test_confirmed_copy_counts_until_real_budget_observed(ap, monkeypatch):
    copy_setup(monkeypatch, max_budget=10)
    rid = policy.reserve_copy(source('s1'), 1)
    policy.finish_copy(rid, ['new-set'])
    with pytest.raises(ValueError):
        policy.reserve_copy(source('s2'), 1)


def test_cycle_confirm_is_rechecked_at_execution_boundary(ap, monkeypatch):
    b = assigned(monkeypatch)
    b['cycle_handling'] = 'confirm'
    v = source('s')
    v.stage = R.WAIT_APPROVE
    db.exe('INSERT INTO fb_adsets(adset_id,campaign_id,stage) VALUES (?,?,?)',
        ('s', CAMP, R.WAIT_APPROVE))
    proposal = dict(action='start_ad', rule='13', rule_key='resume',
        policy_version_id='v1', policy_revision=1, reply='автоматически')
    assert policy.execution_error(proposal, v)


def test_disabled_noapprove_does_not_adopt_manual_pause_or_start_timer(ap, monkeypatch):
    b = assigned(monkeypatch)
    b['config']['rule_modes']['no_approve'] = 'off'
    ap.fb.add('a', 's', spend=13, ad_status='PAUSED')
    ap.tracker['a'] = {'conversions': 13, 'sales': 0, 'revenue': 0}
    run(A.check(send=False))
    state = db.one("SELECT stage,ad_paused_at,rule_cycle_config FROM fb_adsets WHERE adset_id='s'")
    assert state['stage'] not in (R.WAIT_APPROVE, R.WAIT_PROFIT)
    assert state['ad_paused_at'] is None
    assert state['rule_cycle_config'] is None


def test_prepared_copy_rechecks_tightened_owner_budget_before_start(ap, monkeypatch):
    b = copy_setup(monkeypatch)
    ap.fb.add('a', 's', spend=0, adset_status='PAUSED')
    run(A.collect())
    db.exe("UPDATE fb_adsets SET is_copy=1,launch_at=?,policy_daily_budget=10 WHERE adset_id='s'",
        (A._iso(A._now_msk() - timedelta(minutes=10)),))
    monkeypatch.setattr(policy, 'owner_limits', lambda uid: dict(allow_copy=True,
        max_copies_per_run=10, max_copies_24h=100, max_copy_budget=5,
        max_active_adsets=100, max_total_budget=5, min_cooldown_hours=24, revision=2))
    run(A._start_scheduled_copies({CAMP}))
    assert not [c for c in ap.fb.calls if c[0] == 'status' and c[-1] == 'start']


def test_legacy_empty_campaign_cleanup_keeps_original_automatic_mode(ap, monkeypatch):
    assigned(monkeypatch, legacy=True)
    c = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (CAMP,))
    async def empty():
        return [{**c, 'adsets': ['gone-set']}]
    async def parent(_, **__):
        return ''
    async def gone(*_):
        return True
    monkeypatch.setattr(A, 'empty_campaigns', empty)
    monkeypatch.setattr(A, '_parent_block_reason', parent)
    monkeypatch.setattr(A, '_campaign_gone', gone)
    assert len(run(A.delete_empty_campaigns())) == 1
    assert ('delete', ACC, (CAMP,)) in ap.fb.calls


def test_null_schedule_and_cross_zone_rollover(ap, monkeypatch):
    b = assigned(monkeypatch)
    now = datetime(2026, 10, 30, 20, 5, tzinfo=timezone.utc)  # 31 Oct 00:05 Samara
    assert policy.job_due(CAMP, 'midnight', now)
    policy.mark_job(CAMP, 'midnight', now)
    assert not policy.job_due(CAMP, 'midnight', now)
    assert policy.job_due(CAMP, 'midnight', now + timedelta(days=1))
    b['config']['schedule']['midnight'] = None
    assert not policy.job_due(CAMP, 'midnight', now + timedelta(days=1))


def test_start_rechecks_policy_after_async_parent_read(ap, monkeypatch):
    b = assigned(monkeypatch)
    ap.fb.add('a', 's', spend=0, adset_status='PAUSED')
    v = run(A.collect())[0]
    proposal = dict(action='start_adset', rule='8/9', rule_key='resume',
        campaign_id=CAMP, adset_id='s', ad_id='a', account=ACC,
        policy_version_id='v1', policy_revision=1, reply='автоматически')
    async def changed_parent(_):
        b['mode'] = 'paused'
        b['assignment_revision'] += 1
        return ''
    monkeypatch.setattr(A, '_parent_block_reason', changed_parent)
    run(A.execute(proposal, v))
    assert not [c for c in ap.fb.calls if c[0] == 'status' and c[-1] == 'start']


def test_copy_rechecks_policy_after_async_console_read(ap, monkeypatch):
    from app import bridge
    b = copy_setup(monkeypatch)
    ap.fb.add('a', 's', spend=1)
    v = run(A.collect())[0]
    async def changing_live(account, ad_account):
        value = await ap.fb.live(account, ad_account)
        b['mode'] = 'paused'
        b['assignment_revision'] += 1
        return value
    monkeypatch.setattr(bridge, 'live', changing_live)
    monkeypatch.setattr(A, 'COPY_WAIT_SECONDS', 0)
    run(A._copy_one(v, 1, A._iso(A._now_msk()), 'review', False))
    assert not [c for c in ap.fb.calls if c[0] == 'copy']


def test_real_legacy_import_preserves_engine_settings_and_hold_deadline(ap):
    from app import rule_presets as P
    db.set_setting('fb_rules', db.jdump(dict(auto_duplication=True, auto_delete_no_leads=True,
        auto_actions=['stop_adset', 'stop_ad', 'start_ad', 'start_adset', 'stop_campaign'], max_cpl=2)))
    db.set_setting('fb_rules_overrides', db.jdump({'125': dict(profit_hold_enabled=True,
        profit_hold_min_leads=13, profit_hold_hours=72, profit_hold_account=ACC,
        profit_hold_ad_account=AD, max_cpl=3)}))
    ap.fb.add('a', 's', spend=13, ad_status='PAUSED')
    v = run(A.collect())[0]
    before = A.cfg_for(v)
    started = '2026-10-30T05:57:32+00:00'
    deadline = '2026-11-02T05:57:32+00:00'
    db.exe('UPDATE fb_adsets SET stage=?,profit_hold_started_at=?,profit_hold_until=? WHERE adset_id=?',
        (R.WAIT_PROFIT, started, deadline, 's'))
    v.stage = R.WAIT_PROFIT
    assert P.import_legacy()['imported'] == 1
    assert A.cfg_for(v) == before
    state = db.one("SELECT * FROM fb_adsets WHERE adset_id='s'")
    assert (state['profit_hold_started_at'], state['profit_hold_until']) == (started, deadline)
    assert db.jload(state['rule_cycle_config'], {})['thresholds']['profit_hold_hours'] == 72
    assert P.import_legacy()['imported'] == 0
    assert db.one("SELECT profit_hold_until FROM fb_adsets WHERE adset_id='s'")['profit_hold_until'] == deadline


def install_budget_bridge(ap, monkeypatch):
    from app import bridge
    budgets = {}
    async def budget(account, ad_account, ids, action, param, **kw):
        ap.fb.calls.append(('budget', account, tuple(ids), action, param))
        for sid in ids:
            budgets[sid] = param
        return {'ok': True, 'dry_run': False}
    async def live(account, ad_account):
        value = await ap.fb.live(account, ad_account)
        for sid, row in value['adsets'].items():
            row['budget'] = budgets.get(sid, 50)
            row['daily_budget'] = row['budget']
        return value
    monkeypatch.setattr(bridge, 'set_budget', budget)
    monkeypatch.setattr(bridge, 'live', live)
    return budgets


def test_confirmed_copy_keeps_exact_count_sets_budget_and_can_launch(ap, monkeypatch):
    b = copy_setup(monkeypatch)
    b['config']['scaling']['copies_per_run'] = 2
    b['config']['rule_modes']['copy'] = 'confirm'
    budgets = install_budget_bridge(ap, monkeypatch)
    ap.fb.add('a', 's', spend=5)
    ap.tracker['a'] = {'conversions': 15, 'sales': 1, 'sale_revenue': 30}
    v = run(A.collect())[0]
    v.dup_enabled = True
    plan = policy.copy_candidates([v], A.cfg_for)
    assert plan['confirm'] == [v] and not plan['chosen']
    run(A._make_copies(plan, 'review', 'review', notify=False))
    assert not [c for c in ap.fb.calls if c[0] == 'copy']
    p = db.one("SELECT * FROM fb_proposals WHERE action='copy_adset'")
    assert p['status'] == 'pending'
    assert db.jload(p['stats'], {})['copy_count'] == 2
    run(A.answer(p['id'], 'yes', OWNER['id']))
    assert [c for c in ap.fb.calls if c[0] == 'copy'] == [('copy', ACC, 's', 2)]
    copies = db.q('SELECT * FROM fb_adsets WHERE is_copy=1')
    assert len(copies) == 2
    assert all(budgets.get(c['adset_id']) == 10 and c['policy_daily_budget'] == 10 for c in copies)
    assert all(c['launch_at'] and c['stage'] == R.NEW for c in copies)
    assert db.one('SELECT status FROM fb_proposals WHERE id=?', (p['id'],))['status'] == 'done'
    db.exe('UPDATE fb_adsets SET launch_at=? WHERE is_copy=1',
        (A._iso(A._now_msk() - timedelta(minutes=10)),))
    started = run(A._start_scheduled_copies({CAMP}))
    assert len(started) == 2


def test_copy_does_not_touch_concurrent_foreign_campaign_objects(ap, monkeypatch):
    from app import bridge
    copy_setup(monkeypatch)
    budgets = install_budget_bridge(ap, monkeypatch)
    ap.fb.add('a', 's', spend=5)
    ap.tracker['a'] = {'conversions': 15, 'sales': 1, 'sale_revenue': 30}
    v = run(A.collect())[0]
    async def simultaneous_copy(account, adset_id, count=1, caller=''):
        value = await ap.fb.copy_adset(account, adset_id, count, caller)
        ap.fb.add('foreign-ad', 'foreign-set', campaign_id='foreign-campaign', ad_status='PAUSED')
        return value
    monkeypatch.setattr(bridge, 'copy_adset', simultaneous_copy)
    ids, _ = run(A._copy_one(v, 1, A._iso(A._now_msk()), 'review', False))
    assert ids == ['copyset1']
    assert not db.one("SELECT * FROM fb_adsets WHERE adset_id='foreign-set'")
    assert 'foreign-set' not in budgets
    assert not [c for c in ap.fb.calls if c[0] in ('status', 'budget')
                and any(i in ('foreign-set', 'foreign-ad') for i in c[2])]


def test_verified_pause_keeps_policy_terms_from_submitted_action(ap):
    from app import profit_hold as PH, rule_presets as P
    ap.fb.add('a', 's', spend=13)
    run(A.collect())
    old_cfg = P.default_config()
    old_cfg['thresholds'].update(profit_hold_enabled=True, profit_hold_hours=72)
    old = P.create(OWNER['id'], 'Old 72 hours', old_cfg)['preset']['latest_version']
    new_cfg = P.default_config()
    new_cfg['thresholds'].update(profit_hold_enabled=True, profit_hold_hours=48)
    new = P.create(OWNER['id'], 'New 48 hours', new_cfg)['preset']['latest_version']
    # The old stop request reached Meta, then an assignment changed while status verification was pending.
    db.exe('UPDATE fb_campaigns SET rule_version_id=?,rule_revision=2 WHERE campaign_id=?',
        (new['id'], CAMP))
    submitted = dict(action='stop_ad', rule=PH.RULE, stage=R.WAIT_PROFIT,
        campaign_id=CAMP, adset_id='s', policy_version_id=old['id'], policy_revision=1)
    A._done(submitted)
    state = db.one("SELECT * FROM fb_adsets WHERE adset_id='s'")
    frozen = db.jload(state['rule_cycle_config'], {})
    assert frozen['thresholds']['profit_hold_hours'] == 72
    assert state['rule_cycle_version_id'] == old['id']
    assert PH.parse(state['profit_hold_until']) - PH.parse(state['profit_hold_started_at']) == timedelta(hours=72)

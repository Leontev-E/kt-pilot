import copy
from datetime import datetime, timezone

import pytest

from app import db, autopilot as A, rules as R
from tests.test_autopilot import ap, run, CAMP, ACC, AD


def assigned(monkeypatch, *, mode='auto', legacy=False, config=None):
    from app import policy, rule_presets as P
    binding = dict(version_id='v1', preset_id='p1', name='Test', number=1,
                   assignment_revision=1, owner_id=1, cycle_handling='preserve',
                   legacy=legacy, mode=mode, config=config or P.default_config())
    monkeypatch.setattr(policy, 'binding', lambda cid: binding)
    monkeypatch.setattr(policy, 'context_error', lambda cid, b: '')
    monkeypatch.setattr(policy, 'authorized', lambda cid, b: True)
    return binding


def test_adapter_and_frozen_cycle(ap, monkeypatch):
    from app import policy
    b = assigned(monkeypatch)
    b['config']['thresholds'].update(max_cpl=4, profit_hold_enabled=True, profit_hold_hours=48)
    v = R.AdsetView('s', account=ACC, ad_account=AD, campaign_id=CAMP)
    assert A.cfg_for(v)['max_cpl'] == 4
    old = copy.deepcopy(b['config'])
    old['thresholds']['profit_hold_hours'] = 72
    db.exe('INSERT INTO fb_adsets(adset_id,campaign_id,stage,rule_cycle_config) VALUES (?,?,?,?)',
           ('s', CAMP, R.WAIT_PROFIT, db.jdump(old)))
    v.stage = R.WAIT_PROFIT
    c = A.cfg_for(v)
    assert c['profit_hold_hours'] == 72
    assert c['profit_hold_account'] == ACC and c['profit_hold_ad_account'] == AD


@pytest.mark.parametrize('mode', ['observe', 'paused'])
def test_observe_and_paused_no_writes_or_holds(ap, monkeypatch, mode):
    b = assigned(monkeypatch, mode=mode)
    b['config']['thresholds']['profit_hold_enabled'] = True
    ap.fb.add('a', 's', spend=20)
    ap.tracker['a'] = {'conversions': 15, 'sales': 0, 'revenue': 0}
    run(A.check(send=False))
    assert not [c for c in ap.fb.calls if c[0] in ('status', 'delete', 'copy')]
    assert not db.q('SELECT * FROM fb_proposals')
    assert db.one("SELECT stage,profit_hold_started_at FROM fb_adsets WHERE adset_id='s'")['profit_hold_started_at'] is None


@pytest.mark.parametrize('mode', ['off', 'notify', 'confirm'])
def test_rule_modes_cover_stop(ap, monkeypatch, mode):
    b = assigned(monkeypatch)
    b['config']['rule_modes']['stop_no_results'] = mode
    ap.fb.add('a', 's', spend=1)
    run(A.check(send=False))
    assert not [c for c in ap.fb.calls if c[0] == 'status']
    assert bool(db.q('SELECT * FROM fb_proposals')) == (mode == 'confirm')


def test_stale_execution_blocked(ap, monkeypatch):
    from app import policy
    b = assigned(monkeypatch)
    ap.fb.add('a', 's', spend=1)
    v = run(A.collect())[0]
    p = run(A.propose(v, R.Decision('stop_adset', '8', 'test'), send=False))
    b['assignment_revision'] += 1
    result = run(A.execute(p, v))
    assert result['blocked']
    assert not [c for c in ap.fb.calls if c[0] == 'status']


def test_scheduler_uses_samara_once_without_affecting_legacy(ap, monkeypatch):
    from app import policy
    b = assigned(monkeypatch)
    b['config']['scaling']['enabled'] = True
    b['config']['rule_modes']['copy'] = 'auto'
    now = datetime(2026, 10, 30, 10, 0, tzinfo=timezone.utc)
    assert policy.job_due(CAMP, 'copies', now)
    policy.mark_job(CAMP, 'copies', now)
    assert not policy.job_due(CAMP, 'copies', now)
    assert not policy.job_due(CAMP, 'midnight', now)


def test_copy_capacity_survives_version_change(ap, monkeypatch):
    from app import policy
    b = assigned(monkeypatch)
    b['config']['scaling'].update(enabled=True, max_copies_24h=2, max_active_adsets=10,
                                max_total_budget=100, cooldown_hours=24)
    b['config']['rule_modes']['copy'] = 'auto'
    monkeypatch.setattr(policy, 'owner_limits', lambda uid: dict(allow_copy=True, max_copies_per_run=2,
        max_copies_24h=2, max_copy_budget=10, max_active_adsets=10,max_total_budget=100,min_cooldown_hours=24))
    v = R.AdsetView('s', campaign_id=CAMP, account=ACC, ad_account=AD, leads=15, sales=1, spend=5,revenue=20,daily_budget=10)
    reservation = policy.reserve_copy(v, 1)
    assert reservation
    b['version_id'] = 'v2'
    with pytest.raises(ValueError):
        policy.reserve_copy(v, 1)


def test_legacy_import_keeps_raw_scoped_flags_on_other_cabinet(ap):
    from app import cabinets,profit_hold,rule_presets as P
    from tests.conftest import OWNER
    cabinets.claim(OWNER['id'],ACC,AD)
    db.set_setting('fb_rules_overrides',db.jdump({'125':dict(profit_hold_enabled=True,
        profit_hold_account='different-account',profit_hold_ad_account='different-cabinet')}))
    v=R.AdsetView('',campaign_id=CAMP,account=ACC,ad_account=AD)
    before=A.cfg_for(v)
    assert before['profit_hold_enabled'] and not profit_hold.enabled(v,before)
    P.import_legacy()
    after=A.cfg_for(v)
    assert before==after
    assert not profit_hold.enabled(v,after)


def test_stale_action_cannot_touch_campaign_removed_from_autopilot(ap,monkeypatch):
    assigned(monkeypatch)
    ap.fb.add('a','s',spend=1)
    v=run(A.collect())[0]
    p=run(A.propose(v,R.Decision('stop_adset','8','test'),send=False))
    A.manage(CAMP,ACC,AD,managed=False)
    result=run(A.execute(p,v))
    assert result['blocked']
    assert not [c for c in ap.fb.calls if c[0]=='status']

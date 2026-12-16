"""The owner's scoped 13-lead / 72-hour ROI policy, including actual bridge actions."""
from datetime import datetime, timedelta, timezone

from app import autopilot as A, bridge, db, keitaro
from app import rules as R
from tests.test_autopilot import ap, run, ACC, AD, CAMP


def policy(**extra):
    settings = {'profit_hold_enabled': True, 'profit_hold_min_leads': 13, 'profit_hold_hours': 72,
                'profit_hold_account': ACC, 'profit_hold_ad_account': AD, **extra}
    db.set_setting('fb_rules_overrides', db.jdump({'125': settings}))


def add_losing(ap, leads=30, sales=1, revenue=23.0, spend=39.0):
    ap.fb.add('ad1', 'as1', spend=spend, leads_fb=leads)
    ap.tracker['ad1'] = {'clicks': 100, 'conversions': leads, 'sales': sales, 'sale_revenue': revenue}


def test_an_old_approve_does_not_let_a_mature_adset_keep_losing(ap):
    policy()
    add_losing(ap)
    run(A.check(send=False))
    state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', ('as1',))
    assert state['stage'] == 'wait_profit'
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'
    assert ap.fb.ads['ad1']['adset_status'] == 'ACTIVE'
    started = datetime.fromisoformat(state['profit_hold_started_at'])
    until = datetime.fromisoformat(state['profit_hold_until'])
    assert until - started == timedelta(hours=72)
    assert started.utcoffset() == timedelta(0)


def test_an_unapproved_mature_adset_uses_the_same_72_hour_hold(ap):
    policy()
    add_losing(ap, leads=13, sales=0, revenue=0, spend=15)
    run(A.check(send=False))
    assert db.one('SELECT stage FROM fb_adsets WHERE adset_id=?', ('as1',))['stage'] == 'wait_profit'


def test_a_new_test_below_thirteen_leads_is_not_stopped_for_its_roi(ap):
    policy()
    add_losing(ap, leads=12, revenue=10, spend=15)
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'ACTIVE'
    assert not any(c[0] == 'status' for c in ap.fb.calls)


def test_the_policy_cannot_affect_another_cabinet_even_with_the_same_tracker_campaign(ap):
    policy(profit_hold_ad_account='another-cabinet')
    add_losing(ap)
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'ACTIVE'
    assert db.one('SELECT stage FROM fb_adsets WHERE adset_id=?', ('as1',))['stage'] != 'wait_profit'


def start_hold(ap, monkeypatch):
    clock = [datetime(2026, 10, 30, 12, 0, 0)]  # Moscow, deliberately not UTC midnight.
    monkeypatch.setattr(A, '_now_msk', lambda: clock[0])
    policy()
    add_losing(ap)
    run(A.check(send=False))
    return clock


def test_a_late_profit_needs_two_fresh_checks_ten_minutes_apart(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    ap.tracker['ad1']['sale_revenue'] = 46.0
    ap.tracker['ad1']['sales'] = 2
    clock[0] += timedelta(minutes=1)
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'
    assert db.one('SELECT profit_positive_since FROM fb_adsets WHERE adset_id=?', ('as1',))['profit_positive_since']
    clock[0] += timedelta(minutes=9, seconds=59)
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'
    clock[0] += timedelta(seconds=1)
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'ACTIVE'
    state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', ('as1',))
    assert state['stage'] == R.HOOKED and state['profit_hold_until'] is None


def test_72_hours_end_to_the_second_and_an_old_approve_does_not_cancel_deletion(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72, seconds=-1)
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted
    clock[0] += timedelta(seconds=1)
    run(A.check(send=False))
    assert 'as1' in ap.fb.deleted
    assert db.one('SELECT stage FROM fb_adsets WHERE adset_id=?', ('as1',))['stage'] == R.DELETED
    run(A.check(send=False))
    assert len([c for c in ap.fb.calls if c[0] == 'delete']) == 1


def test_a_profit_arriving_at_the_deadline_blocks_deletion_immediately(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    ap.tracker['ad1']['sale_revenue'] = 46
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'
    clock[0] += timedelta(minutes=10)
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'ACTIVE'


def test_break_even_does_not_resume_and_expires(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    ap.tracker['ad1']['sale_revenue'] = 39
    clock[0] += timedelta(hours=72)
    run(A.check(send=False))
    assert 'as1' in ap.fb.deleted


def test_rechecks_and_an_accidental_ad_restart_do_not_reset_the_deadline(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    before = db.one('SELECT profit_hold_until FROM fb_adsets WHERE adset_id=?', ('as1',))['profit_hold_until']
    clock[0] += timedelta(hours=2)
    ap.fb.ads['ad1']['status'] = 'ACTIVE'
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'
    assert db.one('SELECT profit_hold_until FROM fb_adsets WHERE adset_id=?', ('as1',))['profit_hold_until'] == before


def test_midnight_cannot_restart_a_profit_hold_even_if_the_ad_switch_was_changed(ap, monkeypatch):
    start_hold(ap, monkeypatch)
    ap.fb.ads['ad1']['adset_status'] = 'PAUSED'
    ap.fb.ads['ad1']['status'] = 'ACTIVE'
    ap.fb.calls.clear()
    run(A.midnight())
    assert not [c for c in ap.fb.calls if c[0] == 'status' and c[-1] == 'start']


def test_a_hold_cannot_be_used_as_a_copy_source_even_if_the_ad_switch_was_changed(ap, monkeypatch):
    start_hold(ap, monkeypatch)
    ap.fb.ads['ad1']['status'] = 'ACTIVE'
    db.exe('UPDATE fb_campaigns SET dup_enabled=1 WHERE campaign_id=?', (CAMP,))
    ap.fb.calls.clear()
    run(A.copies())
    assert not [c for c in ap.fb.calls if c[0] == 'copy']


def test_prepared_copies_from_a_held_source_remain_paused_at_midnight(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    ap.fb.add('copyad', 'copyset', adset_status='PAUSED')
    run(A.collect())
    db.exe('UPDATE fb_adsets SET is_copy=1,copy_source_id=?,bundle=?,launch_at=? WHERE adset_id=?',
           ('as1', 'as1', A._iso(clock[0] - timedelta(seconds=1)), 'copyset'))
    ap.fb.calls.clear()
    run(A.midnight())
    assert ap.fb.ads['copyad']['adset_status'] == 'PAUSED'
    assert not [c for c in ap.fb.calls if c[0] == 'status' and c[-1] == 'start']


def test_a_manual_miniapp_start_cannot_bypass_the_hold(ap, monkeypatch):
    start_hold(ap, monkeypatch)
    from app.profit_hold import start_block_reason
    assert start_block_reason(ACC, ['as1'])
    assert start_block_reason(ACC, ['ad1'])
    assert not start_block_reason('someone-else', ['as1'])


def test_a_linked_tracker_failure_cannot_delete_or_resume_an_expired_hold(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    original = keitaro.call
    async def fail(method, path, body=None, **kw):
        if path == '/conversions/log':
            raise keitaro.KeitaroError('linked tracker unavailable')
        return await original(method, path, body, **kw)
    monkeypatch.setattr(keitaro, 'call', fail)
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted and ap.fb.ads['ad1']['status'] == 'PAUSED'
    assert db.one("SELECT error FROM fb_journal WHERE event='profit_hold_error' ORDER BY id DESC LIMIT 1")


def test_accepted_but_unexecuted_deletion_is_not_marked_deleted(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    ap.fb.ignore_writes = True
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted
    assert db.one('SELECT stage FROM fb_adsets WHERE adset_id=?', ('as1',))['stage'] == 'wait_profit'
    assert db.one("SELECT status FROM fb_proposals WHERE action='delete_adset' ORDER BY rowid DESC LIMIT 1")['status'] == 'failed'


def test_a_preexisting_continuous_ad_pause_keeps_its_original_start(ap, monkeypatch):
    clock = [datetime(2026, 10, 30, 12, 0)]
    monkeypatch.setattr(A, '_now_msk', lambda: clock[0])
    policy()
    add_losing(ap)
    run(A.collect())
    ap.fb.ads['ad1']['status'] = 'PAUSED'
    original_pause = clock[0] - timedelta(hours=47)
    db.exe('UPDATE fb_adsets SET stage=?,ad_paused_at=? WHERE adset_id=?',
           (R.WAIT_APPROVE, A._iso(original_pause), 'as1'))
    run(A.check(send=False))
    state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', ('as1',))
    assert state['stage'] == 'wait_profit'
    expected = original_pause.replace(tzinfo=A.sem.tz()).astimezone(timezone.utc) + timedelta(hours=72)
    assert datetime.fromisoformat(state['profit_hold_until']) == expected


def test_a_profit_on_the_final_predelete_refresh_cancels_the_write(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    original = A._tracker
    strict_calls = []
    async def late(*args, **kwargs):
        if kwargs.get('strict'):
            strict_calls.append(1)
            if len(strict_calls) == 2:
                ap.tracker['ad1']['sale_revenue'] = 46
        return await original(*args, **kwargs)
    monkeypatch.setattr(A, '_tracker', late)
    run(A.check(send=False))
    assert len(strict_calls) == 2 and 'as1' not in ap.fb.deleted


def test_a_partial_tracker_report_cannot_delete_the_adset(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    original = keitaro.report
    async def partial(*args, **kwargs):
        result = await original(*args, **kwargs)
        return {**result, 'total': len(result['rows']) + 1}
    monkeypatch.setattr(keitaro, 'report', partial)
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted


def test_missing_console_status_cannot_delete_the_adset(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    ap.fb.live_missing = True
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted


def test_restarting_the_module_keeps_the_same_deadline(ap, monkeypatch):
    import importlib
    from app import profit_hold
    clock = start_hold(ap, monkeypatch)
    before = db.one('SELECT profit_hold_until FROM fb_adsets WHERE adset_id=?', ('as1',))['profit_hold_until']
    importlib.reload(profit_hold)
    clock[0] += timedelta(hours=4)
    run(A.check(send=False))
    assert db.one('SELECT profit_hold_until FROM fb_adsets WHERE adset_id=?', ('as1',))['profit_hold_until'] == before


def test_a_lost_delete_response_is_reconciled_without_a_second_delete(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    original = bridge.delete_objects
    async def lost(*args, **kwargs):
        await original(*args, **kwargs)
        raise bridge.BridgeError('response lost after delete')
    monkeypatch.setattr(bridge, 'delete_objects', lost)
    run(A.check(send=False))
    assert 'as1' in ap.fb.deleted
    clock[0] += timedelta(minutes=15)
    run(A.check(send=False))
    assert db.one('SELECT stage FROM fb_adsets WHERE adset_id=?', ('as1',))['stage'] == R.DELETED
    assert len([c for c in ap.fb.calls if c[0] == 'delete']) == 1


def test_an_unrelated_archived_adset_does_not_block_a_current_adset(ap, monkeypatch):
    policy()
    add_losing(ap)
    ap.fb.add('oldad', 'oldset')
    ap.fb.deleted.add('oldset')
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'


def test_a_profitable_copy_of_an_old_deleted_source_is_unchanged_outside_the_policy(ap):
    ap.fb.add('oldad', 'oldset')
    ap.fb.add('copyad', 'copyset', spend=10, leads_fb=12)
    ap.tracker['copyad'] = {'conversions': 12, 'sales': 1, 'sale_revenue': 23}
    run(A.collect())
    db.exe('UPDATE fb_adsets SET stage=? WHERE adset_id=?', (R.DELETED, 'oldset'))
    db.exe('UPDATE fb_adsets SET is_copy=1,bundle=? WHERE adset_id=?', ('oldset', 'copyset'))
    from app.profit_hold import start_block_reason
    assert not start_block_reason(ACC, ['copyset'])


def test_an_ordinary_proposal_cannot_resume_the_roi_hold(ap, monkeypatch):
    start_hold(ap, monkeypatch)
    v = run(A.collect())[0]
    result = run(A.execute({'action':'start_ad', 'account':ACC, 'adset_id':'as1', 'ad_id':'ad1',
                            'campaign_id':CAMP, 'rule':'13'}, v))
    assert not result['ok'] and result.get('blocked')
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'


def test_an_already_running_profitable_copy_is_evaluated_independently_of_its_held_source(ap, monkeypatch):
    start_hold(ap, monkeypatch)
    ap.fb.add('copyad', 'copyset', spend=10, leads_fb=12)
    ap.tracker['copyad'] = {'conversions':12, 'sales':1, 'sale_revenue':23}
    run(A.collect())
    db.exe('UPDATE fb_adsets SET is_copy=1,bundle=?,copy_source_id=?,launch_at=NULL WHERE adset_id=?',
           ('as1', 'as1', 'copyset'))
    from app.profit_hold import start_block_reason
    assert not start_block_reason(ACC, ['copyset'])


def test_a_hold_missing_from_statistics_is_reported_and_not_silently_abandoned(ap, monkeypatch):
    start_hold(ap, monkeypatch)
    del ap.fb.ads['ad1']
    run(A.check(send=False))
    assert db.one("SELECT error FROM fb_journal WHERE event='profit_hold_error' AND adset_id='as1'")


def test_dry_run_does_not_begin_a_real_hold(ap):
    policy()
    add_losing(ap)
    ap.fb.dry_run = True
    run(A.check(send=False))
    state = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', ('as1',))
    assert state['stage'] != 'wait_profit' and state['profit_hold_started_at'] is None
    assert ap.fb.ads['ad1']['status'] == 'ACTIVE'


def test_losing_roi_between_positive_checks_resets_the_resume_confirmation(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    ap.tracker['ad1']['sale_revenue'] = 46
    run(A.check(send=False))
    clock[0] += timedelta(minutes=5)
    ap.tracker['ad1']['sale_revenue'] = 23
    run(A.check(send=False))
    assert db.one('SELECT profit_positive_since FROM fb_adsets WHERE adset_id=?', ('as1',))['profit_positive_since'] is None
    clock[0] += timedelta(minutes=10)
    ap.tracker['ad1']['sale_revenue'] = 46
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'


def test_small_positive_roi_is_not_rounded_into_an_automatic_deletion(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    clock[0] += timedelta(hours=72)
    ap.tracker['ad1']['sale_revenue'] = 39.01
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted
    clock[0] += timedelta(minutes=10)
    run(A.check(send=False))
    assert ap.fb.ads['ad1']['status'] == 'ACTIVE'


def test_midnight_waits_for_an_inflight_loss_check_before_starting_an_adset(ap, monkeypatch):
    import asyncio
    policy()
    add_losing(ap)
    ap.fb.ads['ad1']['adset_status'] = 'PAUSED'
    original = bridge.stats
    monkeypatch.setattr(A, '_lock', asyncio.Lock())
    async def concurrent():
        entered, release = asyncio.Event(), asyncio.Event()
        first = [True]
        async def gated(*args, **kwargs):
            result = await original(*args, **kwargs)
            if first[0]:
                first[0] = False
                entered.set()
                await release.wait()
            return result
        monkeypatch.setattr(bridge, 'stats', gated)
        check = asyncio.create_task(A.check(send=False))
        await entered.wait()
        midnight = asyncio.create_task(A.midnight())
        try:
            await asyncio.wait_for(asyncio.shield(midnight), timeout=0.03)
        except asyncio.TimeoutError:
            pass
        finally:
            release.set()
        await asyncio.gather(check, midnight)
    run(concurrent())
    assert not [c for c in ap.fb.calls if c[0] == 'status' and c[-1] == 'start']

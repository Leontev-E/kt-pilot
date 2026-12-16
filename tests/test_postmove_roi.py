"""A broken Meta login must retain the durable ROI hold until a complete fresh read succeeds."""
from datetime import timedelta

from app import autopilot as A, bridge, db, rules as R
from tests.test_autopilot import ap, run
from tests.test_profit_hold import start_hold


def test_meta_authentication_error_preserves_an_expired_hold_and_forbids_writes(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    original = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', ('as1',))
    clock[0] += timedelta(hours=73)
    ap.fb.calls.clear()

    async def denied(*args, **kwargs):
        raise bridge.BridgeError('Meta не подтверждает пользователя аккаунта FBTool #19034351. '
                                 'Подтвердите пользователя и обновите вход в Meta в FBTool')

    monkeypatch.setattr(bridge, 'live', denied)
    run(A.check(send=False))
    saved = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', ('as1',))
    assert saved['stage'] == R.WAIT_PROFIT
    assert saved['profit_hold_started_at'] == original['profit_hold_started_at']
    assert saved['profit_hold_until'] == original['profit_hold_until']
    assert saved['profit_positive_since'] is None
    assert ap.fb.ads['ad1']['status'] == 'PAUSED'
    assert not [c for c in ap.fb.calls if c[0] in ('status', 'delete', 'copy')]
    error = db.one("SELECT error FROM fb_journal WHERE event='profit_hold_error' ORDER BY id DESC LIMIT 1")
    assert '19034351' in error['error'] and 'Meta' in error['error']


def test_repaired_meta_access_uses_the_original_deadline_and_fresh_proof(ap, monkeypatch):
    clock = start_hold(ap, monkeypatch)
    original_until = db.one('SELECT profit_hold_until FROM fb_adsets WHERE adset_id=?', ('as1',))['profit_hold_until']
    original_live = bridge.live
    clock[0] += timedelta(hours=73)

    async def denied(*args, **kwargs):
        raise bridge.BridgeError('Meta требует повторный вход для аккаунта FBTool #19034351')

    monkeypatch.setattr(bridge, 'live', denied)
    run(A.check(send=False))
    assert 'as1' not in ap.fb.deleted
    monkeypatch.setattr(bridge, 'live', original_live)
    ap.fb.calls.clear()
    run(A.check(send=False))
    saved = db.one('SELECT * FROM fb_adsets WHERE adset_id=?', ('as1',))
    assert saved['stage'] == R.DELETED
    assert saved['profit_hold_until'] == original_until
    assert len([c for c in ap.fb.calls if c[0] == 'delete']) == 1

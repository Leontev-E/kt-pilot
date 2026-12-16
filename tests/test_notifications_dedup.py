import asyncio
from datetime import datetime, timedelta

import pytest

from app import access, autopilot, config, db, fbtool, notifications, scheduler, telegram, tg_format
from app import semantics as sem


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, 'db_path', str(tmp_path / 'pilot.db'))
    db.reset()
    yield
    db.reset()


def store_ad(status, *, ad_id='ad', account='profile', ads=None):
    if ads is None:
        ads = [{'id': ad_id, 'name': 'test & sample', 'effective_status': status}]
    fbtool._store_stats(account, {'data': [{'account_id': 'cabinet', 'ads': {'data': ads}}]})


def test_fb_transition_recipient_retry_restart_retention_and_recovery(isolated, monkeypatch):
    time = ['2026-11-01T00:00:00Z']
    monkeypatch.setattr(db, 'now', lambda: time[0])
    monkeypatch.setattr(notifications, 'targets', lambda _: {101, 102})
    attempted = []

    async def send(uid, text, **kwargs):
        attempted.append(uid)
        if attempted == [101, 102]:
            raise telegram.TelegramError('token=should-not-be-stored')
        return {'message_id': len(attempted)}

    monkeypatch.setattr(telegram, 'send', send)
    store_ad('ACTIVE')
    store_ad('DISAPPROVED')
    asyncio.run(scheduler.fb_ad_alerts())
    assert attempted == [101, 102]
    failure = db.one("SELECT error FROM notification_deliveries WHERE status='failed'")
    assert failure['error'] == 'TelegramError'
    assert 'should-not-be-stored' not in db.one('SELECT group_concat(error) AS e FROM notification_deliveries')['e']

    db.reset()
    time[0] = '2026-11-02T00:00:00Z'
    asyncio.run(scheduler.fb_ad_alerts())
    assert attempted == [101, 102, 102]

    time[0] = '2026-12-05T00:00:00Z'
    notifications.prune_deliveries()
    assert not db.q('SELECT * FROM notification_deliveries')
    assert db.one("SELECT state FROM alert_incidents WHERE incident_key='fb_ad:ad:DISAPPROVED'")['state'] == 'open'
    assert db.q('SELECT * FROM alert_incident_recipients')
    store_ad('DISAPPROVED')
    asyncio.run(scheduler.fb_ad_alerts())
    assert attempted == [101, 102, 102]

    store_ad('ACTIVE')
    store_ad('DISAPPROVED')
    asyncio.run(scheduler.fb_ad_alerts())
    assert attempted[-2:] == [101, 102] and len(attempted) == 5


def test_fb_disappearance_waits_48h_and_failed_fetch_cannot_resolve(isolated, monkeypatch):
    time = ['2026-11-01T00:00:00Z']
    monkeypatch.setattr(db, 'now', lambda: time[0])
    monkeypatch.setattr(notifications, 'targets', lambda _: {101})
    sent = []

    async def send(uid, text, **kwargs):
        sent.append(uid)
        return {'message_id': len(sent)}

    monkeypatch.setattr(telegram, 'send', send)
    store_ad('ACTIVE')
    store_ad('WITH_ISSUES')
    asyncio.run(scheduler.fb_ad_alerts())
    assert sent == [101]

    time[0] = '2026-11-02T00:00:00Z'
    store_ad(None, ads=[])
    assert notifications.incident('fb_ad:ad:WITH_ISSUES')['state'] == 'open'
    # No _store_stats call happens for a skipped or failed profile response.
    time[0] = '2026-11-04T00:00:00Z'
    assert notifications.incident('fb_ad:ad:WITH_ISSUES')['state'] == 'open'
    store_ad(None, ads=[])
    assert notifications.incident('fb_ad:ad:WITH_ISSUES')['state'] == 'resolved'

    store_ad('WITH_ISSUES')
    asyncio.run(scheduler.fb_ad_alerts())
    assert sent == [101, 101]


def test_keitaro_incident_date_rollover_cooldown_resolution_and_reopen(isolated, monkeypatch):
    time = ['2026-11-01T00:00:00Z']
    monkeypatch.setattr(db, 'now', lambda: time[0])

    async def targets(*args):
        return {101}

    monkeypatch.setattr(notifications, 'keitaro_targets', targets)
    sent = []

    async def send(uid, text, **kwargs):
        sent.append(text)
        return {'message_id': len(sent)}

    async def render(*args):
        pass

    monkeypatch.setattr(telegram, 'send', send)
    monkeypatch.setattr(scheduler.bot, 'render', render)
    problem = dict(key='cr_drop:5:2026-11-01', kind='cr_drop', severity='warn', title='A', text='CR 0%', campaign_id=5)
    asyncio.run(scheduler._owned_alerts([problem]))
    time[0] = '2026-11-02T13:00:00Z'
    asyncio.run(scheduler._owned_alerts([{**problem, 'key': 'cr_drop:5:2026-11-02'}]))
    assert len(sent) == 1

    time[0] = '2026-11-03T13:00:01Z'
    asyncio.run(scheduler._owned_alerts([problem]))
    assert len(sent) == 2
    asyncio.run(scheduler._owned_alerts([]))
    assert db.one("SELECT state FROM alert_incidents WHERE incident_key='keitaro:cr_drop:5'")['state'] == 'resolved'
    asyncio.run(scheduler._owned_alerts([problem]))
    assert len(sent) == 3
    assert sum('Внимание' in text for text in sent) == 3


def test_fb_account_rapid_flaps_are_debounced_and_latest_state_wins(isolated, monkeypatch):
    time = ['2026-11-01T00:00:00Z']
    monkeypatch.setattr(db, 'now', lambda: time[0])
    monkeypatch.setattr(notifications, 'targets', lambda _: {101})
    sent = []

    async def send(uid, text, **kwargs):
        sent.append(text)
        return {'message_id': len(sent)}

    monkeypatch.setattr(telegram, 'send', send)

    def transition(old, new):
        db.exe("""INSERT INTO fb_accounts(id,name,status) VALUES ('profile','Profile',?)
                  ON CONFLICT(id) DO UPDATE SET status=excluded.status""", (new,))
        asyncio.run(scheduler.fb_account_alerts([{'id': 'profile', 'name': 'Profile', 'from': old, 'to': new}]))

    transition('1', '2')
    assert len(sent) == 1 and 'Недоступен' in sent[0]
    time[0] = '2026-11-01T01:00:00Z'
    transition('2', '1')
    time[0] = '2026-11-01T05:00:00Z'
    transition('1', '2')
    assert len(sent) == 1
    time[0] = '2026-11-01T06:00:01Z'
    asyncio.run(scheduler.fb_account_alerts([]))
    assert len(sent) == 2 and 'Недоступен' in sent[-1] and 'Восстановлено' not in sent[-1]


def test_fb_account_failed_recipient_retries_without_waiting_out_debounce(isolated, monkeypatch):
    time = ['2026-11-01T00:00:00Z']
    monkeypatch.setattr(db, 'now', lambda: time[0])
    monkeypatch.setattr(notifications, 'targets', lambda _: {101, 102})
    attempts = []

    async def send(uid, text, **kwargs):
        attempts.append(uid)
        if uid == 102 and attempts.count(102) == 1:
            raise telegram.TelegramError('timeout')
        return {'message_id': len(attempts)}

    monkeypatch.setattr(telegram, 'send', send)
    change = {'id': 'profile', 'name': 'Profile', 'from': '1', 'to': '2'}
    db.exe("INSERT INTO fb_accounts(id,name,status) VALUES ('profile','Profile','2')")
    asyncio.run(scheduler.fb_account_alerts([change]))
    assert attempts == [101, 102]
    time[0] = '2026-11-01T00:01:00Z'
    asyncio.run(scheduler.fb_account_alerts([]))
    assert attempts == [101, 102, 102]


def test_autopilot_digest_empty_preference_error_grouping_and_24h_dedup(isolated, monkeypatch):
    now = datetime(2026, 11, 28, 12)
    monkeypatch.setattr(autopilot, '_now_msk', lambda: now)
    monkeypatch.setattr(notifications, 'targets', lambda _: {101})
    access.touch_user({'id': 101, 'first_name': 'Recipient'})
    db.exe("INSERT INTO fb_adsets(adset_id, stage) VALUES ('a', 'new')")
    autopilot.journal('check', adset_id='a', spend=0.01)
    since = now - timedelta(hours=6)
    assert not autopilot.digest_text(since, now, user_id=101)

    notifications.update_preferences(101, {'notify_autopilot_empty': True})
    assert 'Действий не было' in autopilot.digest_text(since, now, user_id=101)
    notifications.update_preferences(101, {'notify_autopilot_empty': False})
    for _ in range(3):
        autopilot.journal('job_error', executed='копирование', error='HTTP 502')
        autopilot.journal('live_unavailable', adset_id='a', error='timeout')
    signatures = []
    text = autopilot.digest_text(since, now, user_id=101, error_keys=signatures)
    assert text.count('(×3)') == 2 and len(signatures) == 2
    assert autopilot.digest_text(since, now, user_id=101)
    for key in signatures:
        notifications.record('autopilot_error', key, 101, 'sent')
    assert not autopilot.digest_text(since, now, user_id=101)


def test_autopilot_error_receipts_follow_successful_telegram_delivery(isolated, monkeypatch):
    now = datetime(2026, 11, 28, 12, 12)
    monkeypatch.setattr(autopilot, '_now_msk', lambda: now)
    monkeypatch.setattr(notifications, 'administrators', lambda: {101})
    monkeypatch.setattr(notifications, 'targets', lambda _: {101})
    autopilot.journal('job_error', executed='copies', error='timeout')
    fail = [True]

    async def send(uid, text, **kwargs):
        if fail[0]:
            raise telegram.TelegramError('timeout')
        return {'message_id': 1}

    monkeypatch.setattr(telegram, 'send', send)
    assert not asyncio.run(autopilot.digest_if_due(now))
    assert not db.q("SELECT * FROM notification_deliveries WHERE kind='autopilot_error'")
    fail[0] = False
    assert asyncio.run(autopilot.digest_if_due(now + timedelta(minutes=1)))
    assert len(db.q("SELECT * FROM notification_deliveries WHERE kind='autopilot_error' AND status='sent'")) == 1


def test_morning_digest_retries_only_failed_recipient(isolated, monkeypatch):
    for uid in (101, 102):
        access.touch_user({'id': uid, 'first_name': str(uid)})
        access.set_role(uid, 'owner', [], 101)
    monkeypatch.setattr(config.settings, 'group_mode', False)
    attempts = []

    async def summary(*args):
        return 'Утренняя сводка'

    async def problems(*args):
        return []

    async def send(uid, text, **kwargs):
        attempts.append(uid)
        if uid == 102 and attempts.count(102) == 1:
            raise telegram.TelegramError('timeout')
        return {'message_id': len(attempts)}

    monkeypatch.setattr(scheduler.digest, 'summary_text', summary)
    monkeypatch.setattr(scheduler.analytics, 'find_problems', problems)
    monkeypatch.setattr(telegram, 'send', send)
    now = datetime(2026, 11, 28, 10, 5, tzinfo=sem.tz())
    assert not asyncio.run(scheduler.morning_digest(now))
    assert attempts == [101, 102]
    assert db.get_setting('last_digest_day') != '2026-11-28'
    assert asyncio.run(scheduler.morning_digest(now + timedelta(minutes=1)))
    assert attempts == [101, 102, 102]
    assert db.get_setting('last_digest_day') == '2026-11-28'


def test_deletion_report_is_delivered_once_per_recipient(isolated, monkeypatch):
    monkeypatch.setattr(notifications, 'partition', lambda **sections: {101: sections})
    sent = []

    async def send(uid, text, **kwargs):
        sent.append(text)
        return {'message_id': len(sent)}

    monkeypatch.setattr(telegram, 'send', send)
    done = [{'adset_id': 'a', 'name': 'Ad set', 'dry_run': False}]
    asyncio.run(autopilot._report_deletions(done, [], []))
    asyncio.run(autopilot._report_deletions(done, [], []))
    assert len(sent) == 1


def test_telegram_format_is_escaped_balanced_localized_and_redacted():
    assert tg_format.esc('<meta & "x">') == '&lt;meta &amp; &quot;x&quot;&gt;'
    text = '<b><i>' + 'a&amp;' * 100 + '</i></b><blockquote expandable>details</blockquote>'
    clipped = tg_format.safe_clip_html(text, 90)
    assert len(clipped) <= 90 and clipped.count('<b>') == clipped.count('</b>') == 1
    assert clipped.count('<i>') == clipped.count('</i>') == 1
    assert not clipped.endswith('&am…')
    assert '\u2014' not in tg_format.safe_clip_html('<b>\u2014</b>' + 'x' * 200, 40)
    assert tg_format.fmt_time_samara('2026-11-28T21:00:00Z', True) == '01:00 Самара (00:00 МСК)'
    assert tg_format.fmt_time_samara('2026-11-29 00:00:00') == '01:00 Самара'
    error = tg_format.human_error('OAuthException 190/464 <code> \u2014 access_token=secret')
    assert 'доступ' in error and '<blockquote expandable>' in error and '&lt;code&gt;' in error
    assert '\u2014' not in error and '=secret' not in error
    assert telegram.sanitize('<blockquote expandable>safe</blockquote>') == '<blockquote expandable>safe</blockquote>'

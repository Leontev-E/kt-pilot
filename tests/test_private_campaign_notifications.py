"""Campaign notices must stay in the owning cabinet's private chat."""
import asyncio
from datetime import timedelta

import pytest

from app import access, autopilot, bot, cabinets, db, keitaro, launches, scheduler, telegram
from app import rules as R
from tests.conftest import OWNER
from tests.test_autopilot import ACC, AD, CAMP, ap, asking, run

OTHER = {'id': 100000099, 'first_name': 'Other owner'}
AD2, CAMP2 = '1772018067436013', '52513951043638'


@pytest.fixture
def owned(ap):
    access.touch_user(OTHER)
    access.set_role(OTHER['id'], 'owner', [], OWNER['id'])
    cabinets.claim(OWNER['id'], ACC, AD)
    cabinets.claim(OTHER['id'], ACC, AD2)
    # The creator is an administrator; cabinet ownership is the actual recipient.
    autopilot.manage(CAMP2, ACC, AD2, 'beta_private', 143, OWNER['id'])
    db.exe("UPDATE fb_campaigns SET name='alpha_private' WHERE campaign_id=?", (CAMP,))
    ap.fb.add('ad1', 'as1', spend=.75, campaign_id=CAMP)
    ap.fb.add('ad2', 'as2', spend=.85, campaign_id=CAMP2)
    ap.fb.ads['ad2']['ad_account_id'] = AD2
    return ap


def sent(ap):
    return [c for c in ap.env.tg.calls if c.get('method') == 'sendMessage']


def test_automatic_stops_are_private_to_each_cabinet_owner(owned):
    run(autopilot.check())
    messages = sent(owned)
    assert {m['chat_id'] for m in messages} == {OWNER['id'], OTHER['id']}
    assert len(messages) == 2
    first = next(m['text'] for m in messages if m['chat_id'] == OWNER['id'])
    second = next(m['text'] for m in messages if m['chat_id'] == OTHER['id'])
    assert 'alpha_private' in first and 'beta_private' not in first
    assert 'beta_private' in second and 'alpha_private' not in second


def test_proposals_keep_buttons_in_the_campaign_owners_dm(owned):
    db.set_setting('fb_rules', db.jdump({'auto_actions': []}))
    result = run(autopilot.check())
    assert len(result['proposals']) == 2
    targets = {p['campaign_id']: p['chat_id'] for p in db.q('SELECT * FROM fb_proposals')}
    assert targets == {CAMP: OWNER['id'], CAMP2: OTHER['id']}
    assert all(m.get('reply_markup') for m in sent(owned))


def test_failed_private_delivery_never_falls_back_to_group_or_another_owner(owned, monkeypatch):
    attempts = []

    async def failed(chat, *args, **kwargs):
        attempts.append(chat)
        raise telegram.TelegramError('Forbidden: user blocked bot')

    monkeypatch.setattr(telegram, 'send', failed)
    owned.fb.ads.pop('ad1')
    run(autopilot.check())
    assert attempts == [OTHER['id']]


def test_batch_launch_report_is_split_by_cabinet_owner(owned):
    batch = {'account': ACC, 'created_by': OWNER['id'], 'campaign_name': 'same offer',
             'keitaro_campaign_id': 125, 'jobs': [
                 {'ad_account': AD, 'creative': 'alpha_creative.jpg', 'status': 'done', 'campaign_ids': [CAMP]},
                 {'ad_account': AD2, 'creative': 'beta_creative.jpg', 'status': 'done', 'campaign_ids': [CAMP2]}]}
    run(launches._report(batch))
    messages = sent(owned)
    assert {m['chat_id'] for m in messages} == {OWNER['id'], OTHER['id']}
    for m in messages:
        own, other = ('alpha_creative', 'beta_creative') if m['chat_id'] == OWNER['id'] else ('beta_creative', 'alpha_creative')
        assert own in m['text'] and other not in m['text']


def test_midnight_report_is_split_before_formatting(owned):
    first = R.AdsetView(adset_id='as1', campaign_id=CAMP, name='alpha_private')
    second = R.AdsetView(adset_id='as2', campaign_id=CAMP2, name='beta_private')
    run(autopilot._report_midnight([(first, False), (second, False)], [], [], []))
    messages = sent(owned)
    assert {m['chat_id'] for m in messages} == {OWNER['id'], OTHER['id']}
    assert all(('beta_private' not in m['text']) if m['chat_id'] == OWNER['id'] else ('alpha_private' not in m['text'])
               for m in messages)


def test_copies_report_is_split_before_formatting(owned):
    views = run(autopilot.collect())
    plan = {'only_tests': False, 'skipped': []}
    run(autopilot._report_copies([(v, 1, ['copy-' + v.adset_id], False, '') for v in views], plan))
    messages = sent(owned)
    assert {m['chat_id'] for m in messages} == {OWNER['id'], OTHER['id']}
    assert all(('beta_private' not in m['text']) if m['chat_id'] == OWNER['id'] else ('alpha_private' not in m['text'])
               for m in messages)


def digest_at(owned):
    db.set_setting('fb_notify_mode', 'digest')
    run(autopilot.check())
    now = autopilot._now_msk()
    at = now.replace(hour=now.hour - now.hour % 6, minute=12) + timedelta(hours=6)
    db.set_setting('fb_digest_last_at', autopilot._iso(now - timedelta(hours=1)))
    return at


def test_digest_contains_only_the_recipients_campaigns(owned):
    at = digest_at(owned)
    assert run(autopilot.digest_if_due(at))
    messages = sent(owned)
    assert len(messages) == 2 and {m['chat_id'] for m in messages} == {OWNER['id'], OTHER['id']}
    for m in messages:
        own, other = ('alpha_private', 'beta_private') if m['chat_id'] == OWNER['id'] else ('beta_private', 'alpha_private')
        assert own in m['text'] and other not in m['text']


def test_digest_retries_only_the_owner_whose_delivery_failed(owned, monkeypatch):
    at = digest_at(owned)
    original = telegram.send
    attempts = []
    down = [True]

    async def sometimes(chat, *args, **kwargs):
        attempts.append(chat)
        if chat == OTHER['id'] and down[0]:
            raise telegram.TelegramError('temporarily unavailable')
        return await original(chat, *args, **kwargs)

    monkeypatch.setattr(telegram, 'send', sometimes)
    assert not run(autopilot.digest_if_due(at))
    down[0] = False
    assert run(autopilot.digest_if_due(at + timedelta(minutes=1)))
    assert attempts.count(OWNER['id']) == 1 and attempts.count(OTHER['id']) == 2
    assert db.group_chat_id() not in attempts


def test_scheduled_reports_are_delivered_to_their_author_even_if_saved_for_group(owned, monkeypatch):
    async def report(*args):
        return 'private scheduled report'

    monkeypatch.setattr(scheduler.digest, 'report_text', report)
    run(scheduler.send_scheduled({'id': 'r1', 'user_id': OTHER['id'], 'title': 'Report', 'spec': db.jdump({'where': 'group'})}))
    assert [m['chat_id'] for m in sent(owned)] == [OTHER['id']]


def test_account_alerts_are_private_to_the_account_cabinet_owner(owned):
    run(scheduler.fb_account_alerts([{'id': ACC, 'name': 'only this account', 'from': '1', 'to': '2'}]))
    # Two owners have cabinets in this FBTool account; both have legitimate account-level context.
    assert {m['chat_id'] for m in sent(owned)} == {OWNER['id'], OTHER['id']}


def test_generic_team_notifications_use_private_admin_chats(owned):
    run(bot.notify_team('service notification'))
    assert {m['chat_id'] for m in sent(owned)} == {OWNER['id'], OTHER['id']}


def test_tracker_alerts_are_private_and_campaign_scoped(owned, monkeypatch):
    async def problems(scope):
        return [{'key': 'private-a', 'campaign_id': 125, 'severity': 'bad', 'kind': 'test',
                 'title': 'alpha_private', 'text': 'alpha only'},
                {'key': 'private-b', 'campaign_id': 143, 'severity': 'bad', 'kind': 'test',
                 'title': 'beta_private', 'text': 'beta only'}]

    monkeypatch.setattr(scheduler.analytics, 'find_problems', problems)
    run(scheduler.run_alerts())
    messages = sent(owned)
    assert {m['chat_id'] for m in messages} == {OWNER['id'], OTHER['id']}
    assert all(('beta_private' not in m['text']) if m['chat_id'] == OWNER['id'] else ('alpha_private' not in m['text'])
               for m in messages)


def test_morning_digest_is_private_and_filtered_to_owned_tracker_campaigns(owned, monkeypatch):
    scopes = {}

    async def summary(scope, *args):
        scopes[scope.user_id] = scope.report_filters()
        return 'personal morning digest'

    async def campaigns():
        return {125: {'id': 125, 'group_id': 4}, 143: {'id': 143, 'group_id': 5}}

    async def problems(scope):
        return []

    monkeypatch.setattr(scheduler.digest, 'summary_text', summary)
    monkeypatch.setattr(keitaro, 'campaign_map', campaigns)
    monkeypatch.setattr(scheduler.analytics, 'find_problems', problems)
    run(scheduler.send_digest())
    assert {m['chat_id'] for m in sent(owned)} == {OWNER['id'], OTHER['id']}
    assert {'name': 'campaign_id', 'operator': 'IN_LIST', 'expression': [125]} in scopes[OWNER['id']]
    assert {'name': 'campaign_id', 'operator': 'IN_LIST', 'expression': [143]} in scopes[OTHER['id']]


def test_deletion_reports_do_not_combine_different_owners(owned):
    for row in owned.fb.ads.values():
        row['adset_status'] = 'PAUSED'
        row['adset_name'] = 'alpha_private' if row['campaign_id'] == CAMP else 'beta_private'
    run(autopilot.collect())
    db.exe("UPDATE fb_adsets SET stage=?,delete_approved_at='2026-10-21T00:00:00'", (R.TO_DELETE,))
    run(autopilot.deletions())
    messages = sent(owned)
    assert {m['chat_id'] for m in messages} == {OWNER['id'], OTHER['id']}
    assert all(('beta_private' not in m['text']) if m['chat_id'] == OWNER['id'] else ('alpha_private' not in m['text'])
               for m in messages)


def test_private_action_is_not_announced_to_group(owned, monkeypatch):
    async def describe(action):
        return {'title': 'alpha_private', 'lines': ['only my campaign']}

    monkeypatch.setattr(bot.actions, 'describe', describe)
    run(bot._announce({'campaign_id': 125, 'created_by': OWNER['id']}, OWNER['id'], OWNER['id'], 1))
    assert all(m['chat_id'] == OWNER['id'] for m in sent(owned))


def test_facebook_ad_status_notice_is_private_to_the_campaign_owner(owned):
    db.exe('INSERT INTO fb_ads(ad_id,account_id,ad_account_id,campaign_id,name,effective_status,prev_effective_status) '
           'VALUES (?,?,?,?,?,?,?)', ('ad-status', ACC, AD2, CAMP2, 'beta_private', 'DISAPPROVED', 'ACTIVE'))
    run(scheduler.fb_ad_alerts())
    assert [m['chat_id'] for m in sent(owned)] == [OTHER['id']]


def test_cabinet_owner_can_answer_their_own_proposal_as_buyer(owned):
    access.set_role(OTHER['id'], 'buyer', [5], OWNER['id'])
    db.set_setting('fb_rules', db.jdump({'auto_actions': []}))
    run(autopilot.check())
    p = db.one('SELECT id FROM fb_proposals WHERE campaign_id=?', (CAMP2,))
    assert 'подождать' in run(autopilot.answer(p['id'], 'hold', OTHER['id']))


def test_unrelated_buyer_cannot_answer_someone_elses_proposal(owned):
    third = {'id': 5001, 'first_name': 'Unrelated'}
    access.touch_user(third)
    access.set_role(third['id'], 'buyer', [5], OWNER['id'])
    db.set_setting('fb_rules', db.jdump({'auto_actions': []}))
    run(autopilot.check())
    p = db.one('SELECT id FROM fb_proposals WHERE campaign_id=?', (CAMP2,))
    with pytest.raises(autopilot.AutopilotError):
        run(autopilot.answer(p['id'], 'hold', third['id']))


def test_legacy_unassigned_record_does_not_broaden_a_known_tracker_owner(owned):
    from app import notifications
    db.exe('INSERT INTO fb_campaigns(campaign_id,account,ad_account,keitaro_campaign_id,managed) '
           'VALUES (?,?,?,?,0)', ('orphan', 'missing-account', 'missing-cabinet', 143))
    assert run(notifications.keitaro_targets(143)) == {OTHER['id']}


@pytest.mark.parametrize('group,allowed', [(5, True), (4, False)])
def test_lead_approval_remains_limited_to_their_tracker_group(owned, monkeypatch, group, allowed):
    lead = {'id': 9001, 'first_name': 'Lead'}
    access.touch_user(lead)
    access.set_role(lead['id'], 'lead', [group], OWNER['id'])
    db.set_setting('fb_rules', db.jdump({'auto_actions': []}))
    run(autopilot.check())
    proposal = db.one('SELECT id FROM fb_proposals WHERE campaign_id=?', (CAMP2,))

    async def campaign(cid):
        return {'id': cid, 'group_id': 5}

    monkeypatch.setattr(keitaro, 'campaign', campaign)
    if allowed:
        assert 'подождать' in run(autopilot.answer(proposal['id'], 'hold', lead['id']))
    else:
        with pytest.raises(autopilot.AutopilotError):
            run(autopilot.answer(proposal['id'], 'hold', lead['id']))

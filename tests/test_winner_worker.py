"""Paid launch integration regressions: real DB/policies, entirely fake network."""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from app import access, agent, autopilot, bridge, cabinets, db, keitaro, meta_graph, rule_presets
from app import winner_launches as W
from app.tools import Ctx
from tests.conftest import BUYER, OWNER, BUYER2, run
from tests.fakes import tool_call


NOW = datetime(2026, 11, 3, 8, tzinfo=timezone.utc)
ACCOUNT, CABINET = '19039100', '2077249349832731'
LINK = 'https://tracker.example/selected-offer'
COMMAND = 'Разбери КТ 135 и запусти 4 кампании сегодня в 16:00 по Самаре'


class MetaSandbox:
    """Stateful HTTP substitute; never calls Meta or FBTool."""

    def __init__(self, plan):
        self.plan = plan
        self.objects = {}
        self.requests = []
        self.posts = []
        self.counter = 100000
        self.before = None
        self.after = None
        self.proof_override = None

    def provider(self, request):
        if request.url.path.endswith('/get-accounts'):
            rows = [{'id': ACCOUNT, 'access_token': 'test-only-token', 'cookie': 'c_user=test-only',
                     'user_agent': 'test-agent', 'proxy': '42'}]
        elif request.url.path.endswith('/get-proxy'):
            rows = [{'id': '42', 'proxy': 'proxy.invalid:8080:user:password'}]
        else:
            raise AssertionError('Unexpected provider operation')
        return httpx.Response(200, json={'data': rows, 'requestsLeft': 10000})

    def proof(self, ad_id):
        ad = copy.deepcopy(self.objects[ad_id])
        aset = copy.deepcopy(self.objects[ad['adset_id']])
        campaign = copy.deepcopy(self.objects[aset['campaign_id']])
        creative = copy.deepcopy(self.objects[ad['creative']['creative_id']])
        source = next(j['source']['creative'] for j in self.plan['jobs']
                      if j['source']['creative']['effective_object_story_id'] == creative['object_story_id'])
        creative.update({k: copy.deepcopy(v) for k, v in source.items() if k != 'id'})
        # The new creative's URL parameters must come from its actual POST.
        creative['url_tags'] = self.objects[creative['id']]['url_tags']
        if aset.get('start_time'):
            aset['start_time'] = datetime.fromtimestamp(int(aset['start_time']), timezone.utc).isoformat()
        ad.update(account_id=CABINET, adset=aset, campaign=campaign, creative=creative,
                  effective_status='ACTIVE' if campaign['status'] == 'ACTIVE' else 'CAMPAIGN_PAUSED')
        if self.proof_override:
            self.proof_override(ad)
        return ad

    async def handler(self, request):
        await asyncio.sleep(0)  # Concurrent workers must compete for the real DB lease.
        path = request.url.path.removeprefix('/v24.0/')
        params = {}
        if request.method == 'POST':
            for key, values in parse_qs(request.content.decode()).items():
                value = values[0]
                try:
                    value = json.loads(value) if value.startswith(('{', '[')) else value
                except ValueError:
                    pass
                params[key] = value
        operation = {'method': request.method, 'path': path, 'params': params}
        self.requests.append(operation)
        if self.before:
            self.before(operation)
        if request.method == 'GET':
            if path == 'act_' + CABINET:
                data = {'id': CABINET, 'account_status': 1, 'currency': 'USD'}
            elif path.endswith('/insights'):
                data = {'data': [{'ad_id': '900001', 'spend': '10'}]}
            elif path in {j['source']['adset']['id'] for j in self.plan['jobs']}:
                data = {'id': path, 'created_time': '2026-10-01T00:00:00+00:00'}
            elif path in self.objects and self.objects[path]['kind'] == 'ads':
                data = self.proof(path)
            else:
                raise AssertionError('Unexpected Meta read: ' + path)
        else:
            self.posts.append(operation)
            if path.startswith('act_'):
                self.counter += 1
                oid = str(self.counter)
                self.objects[oid] = {'id': oid, 'kind': path.rsplit('/', 1)[-1], **copy.deepcopy(params)}
                data = {'id': oid}
            else:
                self.objects[path].update(params)
                data = {'success': True}
        if self.after:
            self.after(operation)
        return httpx.Response(200, json=data)

    def created(self, kind):
        return [o for o in self.objects.values() if o['kind'] == kind]


@pytest.fixture
def worker(env, monkeypatch):
    for user in (OWNER, BUYER, BUYER2):
        access.touch_user(user)
    access.set_role(BUYER['id'], 'buyer', [4], OWNER['id'])
    access.set_role(BUYER2['id'], 'buyer', [4], OWNER['id'])
    cabinets.claim(BUYER['id'], ACCOUNT, CABINET)
    db.set_setting('fb_autopilot', '1')
    async def bridge_state():
        return copy.deepcopy(bridge_control['state'])
    async def bridge_call(method, path, **kwargs):
        assert method == 'GET' and path == '/granted'
        return {'fence': bridge_control['fence']}
    bridge_control = {'state': {'ok': True, 'dry_run': False}, 'fence': [ACCOUNT]}
    monkeypatch.setattr(bridge, 'state', bridge_state)
    monkeypatch.setattr(bridge, 'call', bridge_call)
    campaign = {'id': 135, 'name': 'UZ // Selected [TEAM_A]', 'group_id': 4, 'state': 'active',
                'domain': 'https://tracker.example', 'alias': 'selected-offer'}

    async def get_campaign(kid):
        assert int(kid) == 135
        return copy.deepcopy(campaign)

    monkeypatch.setattr(keitaro, 'campaign', get_campaign)
    monkeypatch.setattr(W, '_now', lambda: NOW)
    monkeypatch.setattr(W, 'start', lambda jid: None)
    config = rule_presets.default_config()
    config['context']['geos'] = ['UZ']
    config['thresholds']['profit_hold_enabled'] = True
    created = rule_presets.create(BUYER['id'], 'Buyer safety rules', config)
    version = created['preset']['latest_version']['id']
    pinned = rule_presets.validate_launch(BUYER['id'], version, campaign, ACCOUNT, CABINET)
    jobs = []
    for n in range(1, 5):
        filename = f'profitable-creative-{n}.jpg'
        story = {'page_id': '123456789', 'link_data': {'link': LINK, 'image_hash': 'image-' + str(n)}}
        source = {'id': str(910000 + n), 'account_id': CABINET,
                  'campaign': {'id': str(920000 + n), 'objective': 'OUTCOME_LEADS', 'status': 'ACTIVE'},
                  'adset': {'id': str(930000 + n), 'daily_budget': '1200', 'bid_strategy': 'COST_CAP',
                            'bid_amount': '300', 'promoted_object': {'pixel_id': '123456', 'custom_event_type': 'LEAD'},
                            'targeting': {'geo_locations': {'countries': ['UZ']}, 'age_min': 38, 'age_max': 65,
                                          'publisher_platforms': ['facebook'], 'facebook_positions': ['feed']}},
                  'creative': {'id': str(940000 + n), 'effective_object_story_id': '123456789_' + str(950000 + n),
                               'image_hash': 'image-' + str(n), 'object_story_spec': story}}
        tags = (f'external_id={{{{adset.id}}}}&creative_id={filename}&ad_campaign_id={{{{campaign.id}}}}'
                f'&source=FB&acc={{{{campaign.name}}}}&placement={{{{placement}}}}&buyer=and'
                f'&adset={{{{adset.name}}}}_{{{{ad.name}}}}&ad={{{{ad.id}}}}&ev=Lead&pxl=123456'
                f'&site={{{{site_source_name}}}}&ktl=winner-marker-{n}')
        jobs.append({'n': n, 'source': source, 'media_key': 'image:image-' + str(n), 'filename': filename,
                     'profit': 50 - n, 'leads': 20 + n, 'sales': 3, 'budget': 12, 'pixel': '123456',
                     'url_tags': tags, 'marker': 'winner-marker-' + str(n)})
    plan = {'account': ACCOUNT, 'ad_account': CABINET, 'cabinet_owner': BUYER['id'], 'link': LINK,
            'guarded': False, 'campaign_name': campaign['name'], 'rule_policy': pinned,
            'due_utc': '2026-11-03T12:00:00+00:00', 'due_samara': '2026-11-03T16:00:00+04:00',
            'budget_total': 48, 'meta_account': {'name': 'Buyer cabinet'}, 'jobs': jobs}
    graph = MetaSandbox(plan)
    monkeypatch.setattr(meta_graph, 'transport', httpx.MockTransport(graph.handler))
    monkeypatch.setattr(meta_graph, 'provider_transport', httpx.MockTransport(graph.provider))

    async def prepare(row):
        return copy.deepcopy(plan)

    monkeypatch.setattr(W, 'prepare', prepare)

    def context(text=COMMAND, *, surface='app', user=BUYER):
        conv = agent.new_conv(surface, None, user['id'])
        mid = agent.add_message(conv, 'user', text)
        return Ctx(scope=access.scope_for(user['id']), user=user, surface=surface, conv_id=conv,
                   request_id=mid, request_text=text)

    async def submitted(text=COMMAND):
        ctx = context(text)
        job = await W.submit(ctx, {})
        return ctx, job['id']

    return SimpleNamespace(env=env, monkeypatch=monkeypatch, graph=graph, plan=plan, campaign=campaign,
                           version=version, context=context, submitted=submitted, bridge=bridge_control)


def test_four_campaigns_have_exact_utc_budget_tracking_and_autopilot_before_activation(worker):
    def check_safety(op):
        if op['params'].get('status') != 'ACTIVE':
            return
        obj = worker.graph.objects[op['path']]
        if obj['kind'] == 'campaigns':
            cid = obj['id']
        elif obj['kind'] == 'adsets':
            cid = obj['campaign_id']
        else:
            cid = worker.graph.objects[obj['adset_id']]['campaign_id']
        row = db.one('SELECT * FROM fb_campaigns WHERE campaign_id=?', (cid,))
        assert row['managed'] == 1 and row['rule_version_id'] == worker.version
        assert row['dup_enabled'] == 0 and row['created_by'] == BUYER['id']
        assert rule_presets.effective(cid)['config']['rule_modes']['stop_cpl'] == 'auto'
    worker.graph.before = check_safety

    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        public = W.public(BUYER['id'], jid)
        assert public['status'] == 'scheduled' and len(public['campaigns']) == 4, public['error']
        assert public['due_samara'] == '2026-11-03T16:00:00+04:00'
    run(check())
    assert len(worker.graph.created('campaigns')) == len(worker.graph.created('ads')) == 4
    assert all(c['status'] == 'ACTIVE' for c in worker.graph.created('campaigns'))
    assert all(s['daily_budget'] == '1200' and int(s['start_time']) == int(datetime(2026, 11, 3, 12, tzinfo=timezone.utc).timestamp())
               for s in worker.graph.created('adsets'))
    for index, creative in enumerate(worker.graph.created('adcreatives')):
        assert parse_qs(creative['url_tags']) == parse_qs(worker.plan['jobs'][index]['url_tags'])
        assert worker.graph.plan['jobs'][index]['source']['creative']['object_story_spec']['link_data']['link'] == LINK


def test_message_forgery_and_model_selected_campaign_count_are_denied(worker):
    async def check():
        ctx = worker.context()
        ctx.request_text = COMMAND.replace('135', '999')
        with pytest.raises(W.WinnerError, match='исходное поручение'):
            await W.submit(ctx, {})
        ctx = worker.context()
        for args in ({'campaign_id': 999}, {'count': 5}):
            with pytest.raises(W.WinnerError):
                await W.submit(ctx, args)
        ctx = worker.context(surface='group')
        with pytest.raises(W.WinnerError, match='личном'):
            await W.submit(ctx, {})
    run(check())
    assert db.q('SELECT * FROM ai_winner_jobs') == []
    assert worker.graph.posts == []


def test_concurrent_same_request_and_worker_create_exactly_one_wave(worker):
    async def check():
        ctx = worker.context()
        jobs = await asyncio.gather(W.submit(ctx, {}), W.submit(ctx, {}))
        assert jobs[0]['id'] == jobs[1]['id']
        jid = jobs[0]['id']
        await asyncio.gather(W.process(jid), W.process(jid))
        await W.process(jid)  # Completed waves are not re-enabled or duplicated.
        result = W.public(BUYER['id'], jid)
        assert result['status'] == 'scheduled', result['error']
    run(check())
    assert len(db.q('SELECT * FROM ai_winner_jobs')) == 1
    assert len(worker.graph.created('campaigns')) == 4
    assert len(worker.graph.posts) == 28  # Four creations and three activations per campaign.


@pytest.mark.parametrize('revoke', ['role', 'cabinet', 'message', 'write_switch', 'link'])
def test_revoked_authority_is_checked_after_analysis_before_any_paid_write(worker, revoke):
    async def check():
        ctx, jid = await worker.submitted()
        row = W._get(jid)
        row['state']['plan'] = copy.deepcopy(worker.plan)
        W._save(row, 'preparing')
        if revoke == 'role':
            access.set_role(BUYER['id'], 'viewer', [4], OWNER['id'])
        elif revoke == 'cabinet':
            db.exe('UPDATE fb_cabinets SET user_id=? WHERE ad_account=?', (BUYER2['id'], CABINET))
        elif revoke == 'message':
            db.exe('UPDATE messages SET content=? WHERE id=?', ('Only analyze, never launch', ctx.request_id))
        elif revoke == 'write_switch':
            db.set_setting('write_enabled', '0')
        else:
            worker.campaign['alias'] = 'different-offer'
        await W.process(jid)
        assert W._get(jid)['status'] == 'failed'
    run(check())
    assert worker.graph.posts == []


def test_unknown_write_receipt_stays_pending_and_is_never_replayed(worker):
    def lose_response(op):
        if op['method'] == 'POST' and op['path'].endswith('/campaigns'):
            raise httpx.ReadTimeout('Meta committed, response lost')
    worker.graph.after = lose_response

    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'needs_attention'
        receipts = db.q('SELECT * FROM ai_winner_receipts WHERE job_id=?', (jid,))
        assert len(receipts) == 1 and receipts[0]['status'] == 'pending'
        worker.graph.after = None
        # Even recovery after a crash/manual queue correction must not send this creation twice.
        db.exe("UPDATE ai_winner_jobs SET status='queued' WHERE id=?", (jid,))
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'needs_attention'
    run(check())
    assert len(worker.graph.created('campaigns')) == 1
    assert len(worker.graph.posts) == 1


def test_partial_failure_keeps_created_ids_and_never_blindly_resubmits(worker):
    def fail_read_after_activation(op):
        if op['method'] == 'GET' and worker.graph.created('campaigns') and worker.graph.created('campaigns')[0]['status'] == 'ACTIVE':
            raise httpx.ConnectError('Cannot read final proof')
    worker.graph.before = fail_read_after_activation

    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        result = W.public(BUYER['id'], jid)
        assert result['status'] == 'partial' and result['campaigns'][0]['campaign_id']
        assert result['campaigns'][0]['ad_id']
        count = len(worker.graph.posts)
        await W.process(jid)
        assert len(worker.graph.posts) == count
    run(check())
    assert len(worker.graph.created('campaigns')) == 1
    assert worker.graph.created('campaigns')[0]['status'] == 'ACTIVE'


def test_lease_loss_fences_new_paid_writes(worker):
    def steal_lease(op):
        if op['method'] == 'GET' and op['path'] == 'act_' + CABINET:
            db.exe("UPDATE ai_winner_jobs SET lease='different-worker' WHERE status='preparing'")
    worker.graph.before = steal_lease

    async def check():
        _, jid = await worker.submitted()
        with pytest.raises(W.WinnerError, match='другому обработчику'):
            await W.process(jid)
        assert W._get(jid)['lease'] == 'different-worker'
    run(check())
    assert worker.graph.posts == []


def test_cancel_stops_unsent_remainder_without_creating_extra_campaigns(worker):
    def request_cancel(op):
        if op['method'] == 'POST' and op['path'] in worker.graph.objects:
            obj = worker.graph.objects[op['path']]
            if obj['kind'] == 'campaigns' and op['params'].get('status') == 'ACTIVE':
                db.exe('UPDATE ai_winner_jobs SET cancel_requested=1')
    worker.graph.after = request_cancel

    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        state = W.public(BUYER['id'], jid)
        assert state['status'] == 'cancelled'
        assert len([r for r in state['campaigns'] if r['campaign_id']]) == 1
    run(check())
    assert len(worker.graph.created('campaigns')) == 1


def test_future_roi_guard_keeps_parent_paused_until_fresh_profitable_source(worker):
    worker.plan['guarded'] = True

    async def tracker(*args, **kwargs):
        assert kwargs['strict'] is True
        return {'900001': {'conversions': 14, 'sales': 2, 'sale_revenue': 30}}
    worker.monkeypatch.setattr(autopilot, '_tracker', tracker)

    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'scheduled'
        assert all(c['status'] == 'PAUSED' for c in worker.graph.created('campaigns'))
        assert all(s['status'] == 'ACTIVE' for s in worker.graph.created('adsets'))
        assert all(a['status'] == 'ACTIVE' for a in worker.graph.created('ads'))
        assert all(s['copy_source_id'] and s['launch_at'] for s in db.q('SELECT * FROM fb_adsets'))
        worker.monkeypatch.setattr(W, '_now', lambda: datetime(2026, 11, 3, 12, 1, tzinfo=timezone.utc))
        await W.process(jid)
        assert all(c['status'] == 'ACTIVE' for c in worker.graph.created('campaigns'))
        assert all(s['launch_at'] is None for s in db.q('SELECT * FROM fb_adsets'))
    run(check())
    assert len(worker.graph.created('campaigns')) == 4


def test_future_source_with_no_positive_roi_never_activates_parent(worker):
    worker.plan['guarded'] = True

    async def tracker(*args, **kwargs):
        return {'900001': {'conversions': 14, 'sales': 0, 'sale_revenue': 0}}
    worker.monkeypatch.setattr(autopilot, '_tracker', tracker)

    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        worker.monkeypatch.setattr(W, '_now', lambda: datetime(2026, 11, 3, 12, 1, tzinfo=timezone.utc))
        await W.process(jid)
        result = W.public(BUYER['id'], jid)
        assert result['status'] == 'partial' and 'ROI' in result['error']
    run(check())
    assert all(c['status'] == 'PAUSED' for c in worker.graph.created('campaigns'))
    assert len(worker.graph.created('campaigns')) == 4


def test_source_hold_never_activates_guarded_parents(worker):
    worker.plan['guarded'] = True

    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        source = worker.plan['jobs'][0]['source']
        autopilot.manage(source['campaign']['id'], ACCOUNT, CABINET, 'Historical source', 135, BUYER['id'])
        db.exe('INSERT INTO fb_adsets(adset_id,campaign_id,account,stage) VALUES (?,?,?,?)',
               (source['adset']['id'], source['campaign']['id'], ACCOUNT, 'wait_profit'))
        worker.monkeypatch.setattr(W, '_now', lambda: datetime(2026, 11, 3, 12, 1, tzinfo=timezone.utc))
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'partial'
        assert all(c['status'] == 'PAUSED' for c in worker.graph.created('campaigns'))
    run(check())


@pytest.mark.parametrize('state,fence', [({'ok': True, 'dry_run': True}, [ACCOUNT]),
                                        ({'ok': True}, [ACCOUNT]), ({'ok': False, 'dry_run': False}, [ACCOUNT]),
                                        ({'ok': True, 'dry_run': False}, [])])
def test_bridge_readiness_and_registered_fence_are_required_before_any_write(worker, state, fence):
    worker.bridge.update(state=state, fence=fence)
    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        result = W.public(BUYER['id'], jid)
        assert result['status'] == 'failed' and result['error']
    run(check())
    assert worker.graph.posts == []


@pytest.mark.parametrize('mutation', ['budget', 'tracking', 'target', 'pixel', 'time', 'offer', 'account'])
def test_failed_live_proof_prevents_activation_of_created_objects(worker, mutation):
    def corrupt(proof):
        if mutation == 'budget':
            proof['adset']['daily_budget'] = '9900'
        elif mutation == 'tracking':
            proof['creative']['url_tags'] = 'buyer=foreign'
        elif mutation == 'target':
            proof['adset']['targeting']['geo_locations']['countries'] = ['US']
        elif mutation == 'pixel':
            proof['adset']['promoted_object']['pixel_id'] = '999999'
        elif mutation == 'time':
            proof['adset']['start_time'] = '2026-11-03T13:00:00+00:00'
        elif mutation == 'offer':
            proof['creative']['object_story_spec']['link_data']['link'] = 'https://tracker.example/wrong-offer'
        else:
            proof['account_id'] = 'different-cabinet'
    worker.graph.proof_override = corrupt
    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'partial'
    run(check())
    assert len(worker.graph.created('campaigns')) == 1
    assert not [op for op in worker.graph.posts if op['params'].get('status') == 'ACTIVE']
    assert all(obj.get('status', 'PAUSED') == 'PAUSED' for obj in worker.graph.objects.values())


def test_loss_of_cabinet_between_creations_stops_before_next_paid_request(worker):
    def revoke(op):
        if op['method'] == 'POST' and op['path'].endswith('/campaigns'):
            db.exe('UPDATE fb_cabinets SET user_id=? WHERE ad_account=?', (BUYER2['id'], CABINET))
    worker.graph.after = revoke
    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'partial'
    run(check())
    assert len(worker.graph.posts) == 1
    assert worker.graph.created('campaigns')[0]['status'] == 'PAUSED'


def test_owner_limit_changes_prevent_reuse_of_accepted_policy(worker):
    async def check():
        _, jid = await worker.submitted()
        rule_presets.update_limits(OWNER['id'], BUYER['id'], {'min_check_minutes': 60})
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'failed'
    run(check())
    assert worker.graph.posts == []


def test_late_roi_release_never_catches_up_by_enabling_old_schedule(worker):
    worker.plan['guarded'] = True
    async def check():
        _, jid = await worker.submitted()
        await W.process(jid)
        worker.monkeypatch.setattr(W, '_now', lambda: datetime(2026, 11, 3, 12, 16, tzinfo=timezone.utc))
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'partial'
    run(check())
    assert all(c['status'] == 'PAUSED' for c in worker.graph.created('campaigns'))


def test_model_supplied_budget_account_and_schedule_do_not_grant_authority(worker):
    async def check():
        ctx = worker.context()
        job = await W.submit(ctx, {'budget': 999, 'ad_account': '987654321', 'due_utc': None,
                                   'account': '99999999', 'user_id': OWNER['id'], 'rule_version_id': 'invented'})
        row = W._get(job['id'])
        assert row['user_id'] == BUYER['id']
        assert row['state']['intent']['budget'] is None and row['state']['intent']['ad_account'] is None
        assert row['state']['intent']['due_utc'] == '2026-11-03T12:00:00+00:00'
        assert 'rule_version_id' not in row['state']
    run(check())
    assert worker.graph.posts == []

def test_abo_creation_explicitly_disables_meta_adset_budget_sharing(worker):
    async def check():
        _,jid=await worker.submitted()
        await W.process(jid)
        assert W.public(BUYER['id'],jid)['status']=='scheduled'
    run(check())
    assert all(c.get('is_adset_budget_sharing_enabled')=='false' for c in worker.graph.created('campaigns'))

def test_deleted_source_from_unresolved_roi_hold_cannot_be_restarted(worker):
    source=worker.plan['jobs'][0]['source']
    db.exe('INSERT INTO fb_adsets(adset_id,campaign_id,stage,profit_hold_started_at) VALUES (?,?,?,?)',
           (source['adset']['id'],source['campaign']['id'],'deleted','2026-10-30T08:00:00+00:00'))
    async def check():
        _,jid=await worker.submitted()
        await W.process(jid)
        assert W.public(BUYER['id'],jid)['status']=='failed'
    run(check())
    assert worker.graph.posts==[]


@pytest.mark.parametrize('answer,allowed', [('12', True), ('не 12', False), ('покажи пример 12', False)])
def test_clarification_is_bound_to_same_conversation_and_positive_current_reply(worker, answer, allowed):
    async def needs_budget(row):
        if row['state']['intent'].get('budget') is None:
            raise W.NeedInput('Укажите бюджет каждой кампании', ['Бюджет'])
        plan = copy.deepcopy(worker.plan)
        assert row['state']['intent']['budget'] == 12
        return plan
    worker.monkeypatch.setattr(W, 'prepare', needs_budget)

    async def check():
        ctx, jid = await worker.submitted()
        await W.process(jid)
        assert W.public(BUYER['id'], jid)['status'] == 'needs_input'
        current = Ctx(scope=ctx.scope, user=BUYER, surface='app', conv_id=ctx.conv_id,
                      request_id=agent.add_message(ctx.conv_id, 'user', answer), request_text=answer)
        if allowed:
            resumed = await W.submit(current, {'job_id': jid, 'budget': 999})
            assert resumed['id'] == jid and resumed['status'] == 'queued'
            await W.process(jid)
            assert W.public(BUYER['id'], jid)['status'] == 'scheduled'
            assert len(db.q('SELECT * FROM ai_winner_jobs')) == 1
        else:
            with pytest.raises(W.WinnerError):
                await W.submit(current, {'job_id': jid, 'budget': 12})
            assert W.public(BUYER['id'], jid)['status'] == 'needs_input'
    run(check())
    assert len(worker.graph.created('campaigns')) == (4 if allowed else 0)


@pytest.mark.parametrize('text,allowed', [(COMMAND, True), ('Покажи пример: ' + COMMAND, False),
                                         ('Не запускай рекламу. ' + COMMAND, False)])
def test_real_agent_route_binds_current_message_and_attaches_saved_job(worker, text, allowed):
    worker.env.ai.script = [lambda _: tool_call('launch_winners', {'campaign_id': 135, 'count': 4}),
                            lambda _: {'content': 'Поручение обработано.'}]
    answer = run(agent.ask(access.scope_for(BUYER['id']), BUYER, text, surface='app'))
    assert not answer.error
    jobs = db.q('SELECT * FROM ai_winner_jobs')
    if allowed:
        assert len(jobs) == 1 and answer.winner_jobs == [jobs[0]['id']]
        row = jobs[0]
        message = db.one('SELECT * FROM messages WHERE id=?', (row['request_id'],))
        assert message['content'] == text and message['role'] == 'user'
        assistant = db.one("SELECT meta FROM messages WHERE conv_id=? AND role='assistant'", (answer.conv_id,))
        assert db.jload(assistant['meta'])['winner_jobs'] == answer.winner_jobs
    else:
        assert not jobs and answer.winner_jobs == []
        tool_result = worker.env.ai.requests[1]['messages'][-1]
        assert 'error' in json.loads(tool_result['content'])
    assert worker.graph.posts == []  # Submission stores authority; the durable worker performs the writes.

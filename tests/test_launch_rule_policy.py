import asyncio
import pytest

from app import access, autopilot, db, launches, rule_presets as P
from tests.conftest import OWNER, BUYER
from tests.test_launch_api_guards import launch_env, headers, spec, preview, ACC, OWNER_AD


def version(user=OWNER):
    return P.create(user['id'], 'Launch policy', P.default_config())['preset']['latest_version']['id']


def test_invalid_policy_is_rejected_before_pixel_creation(launch_env):
    client, calls, _ = launch_env
    response = client.post('/api/fb/launch', headers=headers(), json={**spec(), 'rule_version_id': 'missing'})
    assert response.status_code in (403, 404, 422)
    assert not any(call[0] in ('pixel', 'launch') for call in calls)


def test_launch_policy_is_pinned_outside_fbtool_spec(launch_env):
    client, calls, _ = launch_env
    vid = version()
    body = {**spec(), 'rule_version_id': vid}
    plan = preview(client, body)
    assert plan['rule_policy']['version_id'] == vid
    assert 'rule_version_id' not in plan['spec']
    response = client.post('/api/fb/launch', headers=headers(), json={**body, 'preview': False, 'plan_id': plan['plan_id']})
    assert response.status_code == 200, response.json()
    job = next(call for call in calls if call[0] == 'launch')[1][3][0]
    assert job['rule_version_id'] == vid
    assert job['rule_policy']['version_id'] == vid
    assert 'rule_policy' not in job['spec']


def test_archived_policy_invalidates_unsent_plan(launch_env):
    client, calls, _ = launch_env
    vid = version()
    plan = preview(client, {**spec(), 'rule_version_id': vid})
    row = db.one('SELECT preset_id FROM rule_preset_versions WHERE id=?', (vid,))
    P.archive(OWNER['id'], row['preset_id'], True)
    r = client.post('/api/fb/launch', headers=headers(), json={**spec(), 'rule_version_id': vid,
                                                            'preview':False,'plan_id':plan['plan_id']})
    assert r.status_code == 409
    assert not any(call[0] == 'launch' for call in calls)


def test_explicit_null_survives_saved_jobs(launch_env):
    client, calls, _ = launch_env
    body = {**spec(), 'rule_version_id': None}
    plan = preview(client, body)
    assert plan['rule_version_id'] is None
    r = client.post('/api/fb/launch', headers=headers(), json={**body, 'preview':False,'plan_id':plan['plan_id']})
    assert r.status_code == 200
    job = next(call for call in calls if call[0] == 'launch')[1][3][0]
    assert 'rule_version_id' in job and job['rule_version_id'] is None


def test_correlated_campaign_receives_exact_version_or_disabled_autopilot(launch_env):
    client, calls, _ = launch_env
    vid = version()
    plan = preview(client, {**spec(), 'rule_version_id': vid})
    batch = {'account': ACC, 'keitaro_campaign_id': 2, 'created_by': OWNER['id'], 'campaign_name': 'UZ test'}
    job = {'ad_account': OWNER_AD, 'creative':'test.jpg', 'upload_id':'upload1',
           'rule_version_id':vid,'rule_policy':plan['rule_policy']}
    lid = autopilot.record_launch('upload1', ACC, [OWNER_AD], 2, {OWNER_AD:[]}, OWNER['id'],False)
    launches._take(batch, job, lid, ['created'], {'created':{'name':'test'}})
    assert P.effective('created')['version_id'] == vid
    nulljob = {**job, 'upload_id':'upload2', 'rule_version_id':None, 'rule_policy':None}
    lid = autopilot.record_launch('upload2', ACC, [OWNER_AD], 2, {OWNER_AD:[]}, OWNER['id'],False)
    launches._take(batch, nulljob, lid, ['disabled'], {'disabled':{'name':'test'}})
    assert db.one("SELECT managed FROM fb_campaigns WHERE campaign_id='disabled'")['managed'] == 0


def test_worker_checks_policy_again_even_for_owner(launch_env):
    _, _, _ = launch_env
    batch = {'account':ACC,'keitaro_campaign_id':2,'created_by':OWNER['id'],'campaign_name':'UZ // Test'}
    job = {'ad_account':OWNER_AD,'spec':{'preset':'preset-uz'},'rule_version_id':'missing',
           'rule_policy':{'version_id':'missing','config_hash':'fake'}}
    with pytest.raises(launches.LaunchError):
        asyncio.run(launches._authorize_upload(batch,job))


def test_accepted_worker_retains_archived_version_but_checks_new_limits(launch_env):
    client, _, _ = launch_env
    vid = version()
    plan = preview(client, {**spec(), 'rule_version_id':vid})
    row = db.one('SELECT preset_id FROM rule_preset_versions WHERE id=?', (vid,))
    P.archive(OWNER['id'], row['preset_id'], True)
    batch = {'account':ACC,'keitaro_campaign_id':2,'created_by':OWNER['id'],'campaign_name':'UZ // Test'}
    job = {'ad_account':OWNER_AD,'spec':{'preset':'preset-uz'},'rule_version_id':vid,'rule_policy':plan['rule_policy']}
    asyncio.run(launches._authorize_upload(batch,job))
    P.update_limits(OWNER['id'],OWNER['id'],{'min_check_minutes':60})
    with pytest.raises(launches.LaunchError):
        asyncio.run(launches._authorize_upload(batch,job))


def test_saved_default_is_returned_and_selected_only_when_field_absent(launch_env):
    client, _, _ = launch_env
    vid = version()
    plan = preview(client, {**spec(), 'rule_version_id':vid})
    assert plan['rule_version_id'] == vid
    assert db.one('SELECT * FROM rule_campaign_context WHERE keitaro_campaign_id=2') is None
    saved = client.post('/api/fb/rule-defaults', headers=headers(), json={'version_id': vid, 'keitaro_campaign_id': 2})
    assert saved.status_code == 200, saved.text
    assert saved.json()['version_id'] == vid
    result = client.get('/api/fb/campaign/2', headers=headers()).json()
    assert result['rule_default']['version_id'] == vid
    auto = preview(client, spec())
    assert auto['rule_version_id'] == vid
    explicit_null = preview(client, {**spec(), 'rule_version_id':None})
    assert explicit_null['rule_version_id'] is None


def test_revoked_or_tampered_policy_cannot_manage_correlated_campaign(launch_env):
    client, _, _ = launch_env
    vid = version()
    plan = preview(client, {**spec(), 'rule_version_id':vid})
    batch = {'account':ACC,'keitaro_campaign_id':2,'created_by':OWNER['id'],'campaign_name':'UZ test'}
    job = {'ad_account':OWNER_AD,'creative':'test.jpg','upload_id':'bad','rule_version_id':vid,
           'rule_policy':{**plan['rule_policy'], 'config_hash':'tampered'}}
    lid = autopilot.record_launch('bad',ACC,[OWNER_AD],2,{OWNER_AD:[]},OWNER['id'],False)
    launches._take(batch,job,lid,['blocked'],{'blocked':{'name':'bad'}})
    assert db.one("SELECT managed FROM fb_campaigns WHERE campaign_id='blocked'")['managed'] == 0
    assert P.effective('blocked') is None

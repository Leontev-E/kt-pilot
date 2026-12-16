"""Launch choices must be usable without authorizing or changing advertising."""
from app import bridge, db, rule_presets as P
from tests.conftest import BUYER, OWNER
from tests.test_launch_api_guards import ACC, BUYER_AD, OWNER_AD, headers, launch_env, spec


def policy(name='Rules', **kwargs):
    return P.create(OWNER['id'], name, P.default_config(), **kwargs)['preset']


def test_rule_choices_explain_legacy_delete_permission_before_upload(launch_env):
    client, calls, _ = launch_env
    saved = policy()
    vid = saved['latest_version']['id']
    P.record_context({'id':2,'group_id':4,'name':'UZ // Test','state':'active'})
    P.set_default(OWNER['id'], vid, 2)
    legacy = saved['latest_version']['config']
    legacy['rule_modes']['roi_expired'] = 'auto'
    db.exe('UPDATE rule_preset_versions SET config=?,legacy=1 WHERE id=?', (db.jdump(legacy), vid))
    before = P.get_limits(OWNER['id'])
    response = client.get('/api/fb/launch-rule-options', headers=headers(), params={
        'campaign_id': 2, 'account': ACC, 'ad_accounts': OWNER_AD})
    assert response.status_code == 200, response.text
    item = response.json()['presets'][0]
    assert item['launch_eligible'] is False
    assert any('автоматическое удаление' in error for error in item['launch_errors'])
    alternative = item['launch_alternative']
    assert alternative['config']['rule_modes']['roi_expired'] == 'confirm'
    assert alternative['config']['thresholds'] == legacy['thresholds']
    assert alternative['changes']
    assert db.jload(db.one('SELECT config FROM rule_preset_versions WHERE id=?', (vid,))['config'], {}) == legacy
    assert response.json()['rule_default']['version_id'] == vid
    assert response.json()['rule_default']['launch_eligible'] is False
    assert response.json()['rule_default']['launch_alternative'] == alternative
    assert not calls
    assert P.get_limits(OWNER['id']) == before


def test_revoked_default_must_block_launch_instead_of_disappearing(launch_env):
    client, calls, _ = launch_env
    P.record_context({'id':2,'group_id':4,'name':'UZ // Test','state':'active'})
    saved = policy()
    P.set_default(OWNER['id'], saved['latest_version']['id'], 2)
    P.update_limits(OWNER['id'], OWNER['id'], {'min_check_minutes': 60})
    response = client.post('/api/fb/launch', headers=headers(), json=spec())
    assert response.status_code == 422
    assert not calls


def test_compatible_copy_respects_all_selected_cabinet_limits(launch_env):
    client, calls, _ = launch_env
    P.update_limits(OWNER['id'], OWNER['id'], {'allow_auto_delete': True})
    cfg = P.default_config()
    cfg['rule_modes']['roi_expired'] = 'auto'
    saved = P.create(OWNER['id'], 'Shared', cfg, visibility='shared')['preset']
    P.update_limits(OWNER['id'], BUYER['id'], {'allow_delete':False, 'min_check_minutes':60})
    response = client.get('/api/fb/launch-rule-options', headers=headers(), params={
        'campaign_id':2, 'account':ACC, 'ad_accounts':OWNER_AD + ',' + BUYER_AD})
    item = next(p for p in response.json()['presets'] if p['id'] == saved['id'])
    alt = item['launch_alternative']['config']
    assert alt['rule_modes']['roi_expired'] == 'notify'
    assert alt['schedule']['check_minutes'] == 60
    assert alt['thresholds'] == cfg['thresholds']
    P.normalize_config(alt, OWNER['id'])
    P.normalize_config(alt, BUYER['id'])
    assert not calls


def test_legacy_scaling_copy_is_explicit_and_geo_mismatch_is_not_rewritten(launch_env):
    client, calls, _ = launch_env
    saved = policy()
    vid = saved['latest_version']['id']
    legacy = saved['latest_version']['config']
    legacy['scaling']['enabled'] = True
    db.exe('UPDATE rule_preset_versions SET config=?,legacy=1 WHERE id=?', (db.jdump(legacy), vid))
    params = {'campaign_id':2, 'account':ACC, 'ad_accounts':OWNER_AD}
    result = client.get('/api/fb/launch-rule-options', headers=headers(), params=params).json()['presets'][0]
    assert not result['launch_eligible']
    assert result['launch_alternative']['config']['scaling']['enabled'] is False
    assert result['launch_alternative']['config']['thresholds'] == legacy['thresholds']
    legacy['context']['geos'] = ['US']
    db.exe('UPDATE rule_preset_versions SET config=? WHERE id=?', (db.jdump(legacy), vid))
    result = client.get('/api/fb/launch-rule-options', headers=headers(), params=params).json()['presets'][0]
    assert not result['launch_eligible']
    assert result['launch_alternative'] is None
    assert not calls


def test_rule_choices_check_every_cabinet_owners_limits(launch_env):
    client, calls, _ = launch_env
    P.update_limits(OWNER['id'], OWNER['id'], {'allow_auto_delete': True})
    cfg = P.default_config()
    cfg['rule_modes']['roi_expired'] = 'auto'
    saved = P.create(OWNER['id'], 'Shared', cfg, visibility='shared')['preset']
    response = client.get('/api/fb/launch-rule-options', headers=headers(), params={
        'campaign_id': 2, 'account': ACC, 'ad_accounts': OWNER_AD + ',' + BUYER_AD})
    assert response.status_code == 200
    item = next(p for p in response.json()['presets'] if p['id'] == saved['id'])
    assert item['launch_eligible'] is False
    assert not calls


def test_rule_choices_reject_foreign_cabinet_before_reading_library(launch_env):
    client, calls, _ = launch_env
    response = client.get('/api/fb/launch-rule-options', headers=headers(BUYER), params={
        'campaign_id': 2, 'account': ACC, 'ad_accounts': OWNER_AD})
    assert response.status_code == 403
    assert not calls


def test_page_listing_validates_cabinet_before_calling_bridge(launch_env, monkeypatch):
    client, calls, _ = launch_env
    async def pages(*args):
        calls.append(('pages', args))
        return {'by_ad_account': {}}
    monkeypatch.setattr(bridge, 'pages', pages, raising=False)
    response = client.get('/api/fb/pages', headers=headers(BUYER), params={
        'account': ACC, 'ad_accounts': OWNER_AD, 'preset': '123'})
    assert response.status_code == 403
    assert not calls


def test_page_listing_exposes_only_common_selected_cabinet_pages(launch_env, monkeypatch):
    client, calls, _ = launch_env
    async def pages(*args):
        return {'by_ad_account': {
            OWNER_AD: [{'id':'11','name':'Common'},{'id':'12','name':'Owner only'}, {'id':'new','name':'Create'}],
            BUYER_AD: [{'id':'11','name':'Common'}, {'id':'13','name':'Buyer only'}],
            'foreign': [{'id':'99','name':'Hidden'}]}}
    monkeypatch.setattr(bridge, 'pages', pages, raising=False)
    response = client.get('/api/fb/pages', headers=headers(), params={
        'account': ACC, 'ad_accounts': OWNER_AD + ',' + BUYER_AD, 'preset': '123'})
    assert response.status_code == 200, response.text
    assert response.json()['pages'] == [{'id':'11','name':'Common'}]
    assert set(response.json()['by_ad_account']) == {OWNER_AD, BUYER_AD}
    assert not calls


def test_unknown_page_is_rejected_before_pixel_creation(launch_env, monkeypatch):
    client, calls, _ = launch_env
    async def pages(*args):
        return {'by_ad_account': {OWNER_AD: [{'id':'11','name':'Common'}]}}
    monkeypatch.setattr(bridge, 'pages', pages, raising=False)
    response = client.post('/api/fb/launch', headers=headers(), json={**spec(), 'page':'99'})
    assert response.status_code == 409, response.text
    assert 'Фан-страница' in response.text
    assert not calls

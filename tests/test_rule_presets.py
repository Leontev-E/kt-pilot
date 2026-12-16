import copy
import pytest

from app import access, cabinets, db
from tests.conftest import OWNER, BUYER, BUYER2


@pytest.fixture
def library(env):
    from app import rule_presets as P
    for user in (OWNER, BUYER, BUYER2):
        access.touch_user(user)
    access.set_role(BUYER['id'], 'buyer', [4], OWNER['id'])
    access.set_role(BUYER2['id'], 'buyer', [4], OWNER['id'])
    cabinets.claim(BUYER['id'], 'acc', 'cab')
    cabinets.claim(BUYER2['id'], 'acc', 'other')
    for cid, cab in [('mine', 'cab'), ('foreign', 'other')]:
        db.exe('INSERT INTO fb_campaigns(campaign_id,account,ad_account,keitaro_campaign_id,name) VALUES (?,?,?,?,?)',
               (cid, 'acc', cab, 125, 'UZ test'))
    P.refresh_context([{'id': 125, 'name': 'UZ // Test', 'group_id': 4, 'state': 'active'}])
    return P


def test_strict_config_and_owner_limits(library):
    P = library
    config = P.default_config()
    config['thresholds']['max_cpl'] = '1,75'
    assert P.normalize_config(config, BUYER['id'])['thresholds']['max_cpl'] == 1.75
    for change in ({'legacy': True}, {'unexpected': 1}):
        with pytest.raises(P.PolicyError):
            P.normalize_config({**config, **change}, BUYER['id'])
    invalid = copy.deepcopy(config)
    invalid['thresholds']['leads_without_approve'] = True
    with pytest.raises(P.PolicyError):
        P.normalize_config(invalid, BUYER['id'])
    invalid = copy.deepcopy(config)
    invalid['rule_modes']['roi_expired'] = 'auto'
    with pytest.raises(P.PolicyError):
        P.normalize_config(invalid, BUYER['id'])
    invalid = copy.deepcopy(config)
    invalid['scaling']['enabled'] = True
    invalid['rule_modes']['copy'] = 'auto'
    with pytest.raises(P.PolicyError):
        P.normalize_config(invalid, BUYER['id'])


def test_private_profiles_cabinet_and_group_scope(library):
    P = library
    preset = P.create(BUYER['id'], 'My policy', P.default_config())
    assert P.can_manage(BUYER['id'], 'mine')
    assert not P.can_manage(BUYER['id'], 'foreign')
    with pytest.raises(P.PolicyError):
        P.detail(BUYER2['id'], preset['preset']['id'])
    P.refresh_context([{'id': 125, 'name': 'UZ // Test', 'group_id': 9}])
    assert not P.can_manage(BUYER['id'], 'mine')


def test_assignment_pinned_atomic_idempotent_and_holds_preserved(library):
    P = library
    detail = P.create(BUYER['id'], 'My policy', P.default_config())
    pid = detail['preset']['id']
    version = detail['preset']['latest_version']['id']
    db.exe("INSERT INTO fb_adsets(adset_id,campaign_id,stage,profit_hold_started_at,profit_hold_until) "
           "VALUES ('held','mine','wait_profit','2026-10-30T06:00:00Z','2026-11-02T06:00:00Z')")
    preview = P.preview_assignment(BUYER['id'], version, ['mine'], 'auto', 'preserve')
    assert preview['can_apply'] and len(preview['active_holds']) == 1
    applied = P.apply_assignment(BUYER['id'], preview['id'], 'same-key')
    assert applied['applied'] == 1
    assert P.apply_assignment(BUYER['id'], preview['id'], 'same-key') == applied
    assert P.effective('mine')['version_id'] == version
    cfg = P.default_config()
    cfg['thresholds']['max_cpl'] = 2
    P.save_version(BUYER['id'], pid, 'My policy', cfg, detail['draft']['revision'])
    assert P.effective('mine')['version_id'] == version
    row = db.one("SELECT * FROM fb_adsets WHERE adset_id='held'")
    assert row['profit_hold_until'] == '2026-11-02T06:00:00Z'


def test_stale_preview_and_atomic_no_partial_assignment(library):
    P = library
    d = P.create(BUYER['id'], 'Mine', P.default_config())
    version = d['preset']['latest_version']['id']
    preview = P.preview_assignment(BUYER['id'], version, ['mine'], 'auto', 'preserve')
    db.exe("UPDATE fb_campaigns SET rule_revision=rule_revision+1 WHERE campaign_id='mine'")
    with pytest.raises(P.PolicyError):
        P.apply_assignment(BUYER['id'], preview['id'], 'key')
    assert P.effective('mine') is None
    preview = P.preview_assignment(BUYER['id'], version, ['mine', 'foreign'], 'auto', 'preserve')
    assert not preview['can_apply']
    with pytest.raises(P.PolicyError):
        P.apply_assignment(BUYER['id'], preview['id'], 'key-two')
    assert P.effective('mine') is None


def test_legacy_import_explicit_idempotent_preserves_scope(library):
    P = library
    assert not db.q('SELECT * FROM rule_presets')
    db.set_setting('fb_rules_overrides', db.jdump({'125': {'max_cpl': 2.25, 'profit_hold_enabled': True,
                   'profit_hold_account': 'acc', 'profit_hold_ad_account': 'cab'}}))
    result = P.import_legacy()
    assert result['imported'] == 2
    assert P.import_legacy()['imported'] == 0
    mine, other = P.effective('mine'), P.effective('foreign')
    assert mine['config']['thresholds']['max_cpl'] == 2.25
    assert mine['config']['thresholds']['profit_hold_enabled'] is True
    assert other['config']['thresholds']['profit_hold_enabled'] is False
    assert mine['legacy'] is True
    assert mine['owner_id'] == BUYER['id']


def test_owner_limit_change_invalidates_preview(library):
    P = library
    d = P.create(BUYER['id'], 'Mine', P.default_config())
    p = P.preview_assignment(BUYER['id'], d['preset']['latest_version']['id'], ['mine'], 'auto', 'preserve')
    P.update_limits(OWNER['id'], BUYER['id'], {'min_check_minutes': 60})
    with pytest.raises(P.PolicyError):
        P.apply_assignment(BUYER['id'], p['id'], 'key')


def test_legacy_cannot_grant_automatic_operations_on_another_target(library):
    P = library
    P.import_legacy()
    old = P.effective('mine')
    db.exe("INSERT INTO fb_campaigns(campaign_id,account,ad_account,keitaro_campaign_id) VALUES ('new','acc','cab',125)")
    preview = P.preview_assignment(BUYER['id'], old['version_id'], ['new'])
    assert not preview['can_apply']
    with pytest.raises(P.PolicyError):
        P.set_default(BUYER['id'], old['version_id'], 125)


def test_limits_and_config_reject_containers_nonfinite_and_bool_numbers(library):
    P = library
    for field, value in [('currency', []), ('vertical', {}), ('result_model', True), ('budget_mode', [])]:
        with pytest.raises(P.PolicyError):
            P.normalize_config({'context': {field: value}}, BUYER['id'])
    for value in ['NaN', 'Infinity', True, [], {}]:
        with pytest.raises(P.PolicyError):
            P.normalize_config({'thresholds': {'max_cpl': value}}, BUYER['id'])


def test_current_preset_name_is_version_pinned(library):
    P = library
    d = P.create(BUYER['id'], 'Before', P.default_config())
    version = d['preset']['latest_version']['id']
    p = P.preview_assignment(BUYER['id'], version, ['mine'])
    P.apply_assignment(BUYER['id'], p['id'], 'one')
    P.save_version(BUYER['id'], d['preset']['id'], 'After', P.default_config(), d['draft']['revision'])
    assert P.effective('mine')['name'] == 'Before'


def test_shared_profile_draft_hidden_and_usage_scoped(library):
    P = library
    d = P.create(OWNER['id'], 'Team', P.default_config(), visibility='shared')
    assert P.detail(BUYER['id'], d['preset']['id'])['draft'] is None
    assert not P.detail(BUYER['id'], d['preset']['id'])['preset']['can_edit']


def test_expired_preview_and_changed_cabinet_are_rejected(library):
    P = library
    d = P.create(BUYER['id'], 'Mine', P.default_config())
    p = P.preview_assignment(BUYER['id'], d['preset']['latest_version']['id'], ['mine'])
    db.exe('UPDATE rule_assignment_previews SET expires_at=0 WHERE id=?', (p['id'],))
    with pytest.raises(P.PolicyError):
        P.apply_assignment(BUYER['id'], p['id'], 'expired')
    p = P.preview_assignment(BUYER['id'], d['preset']['latest_version']['id'], ['mine'])
    db.exe("UPDATE fb_cabinets SET user_id=? WHERE ad_account='cab'", (BUYER2['id'],))
    with pytest.raises(P.PolicyError):
        P.apply_assignment(BUYER['id'], p['id'], 'transferred')


def test_unknown_model_context_is_not_guessed(library):
    P = library
    context = P.campaign_context(db.one("SELECT * FROM fb_campaigns WHERE campaign_id='mine'"))
    assert context['result_model'] is None
    assert context['vertical'] is None


def test_purchase_and_delayed_profiles_require_supported_rules(library):
    P = library
    for model in ['purchase', 'delayed_revenue']:
        with pytest.raises(P.PolicyError):
            P.normalize_config({'context': {'result_model': model}}, BUYER['id'])


def test_import_groups_identical_owner_config_without_touching_holds(library):
    P = library
    db.exe("INSERT INTO fb_campaigns(campaign_id,account,ad_account,keitaro_campaign_id,name) VALUES ('twin','acc','cab',125,'Another')")
    P.import_legacy()
    assert P.effective('mine')['preset_id'] == P.effective('twin')['preset_id']


def test_unknown_budget_mode_allows_explicit_abo_with_warning(library):
    P = library
    cfg = P.default_config()
    cfg['context']['budget_mode'] = 'ABO'
    d = P.create(BUYER['id'], 'ABO', cfg)
    preview = P.preview_assignment(BUYER['id'], d['preset']['latest_version']['id'], ['mine'])
    assert preview['can_apply']
    assert any('бюджет' in item['message'].lower() for item in preview['warnings'])


def test_defaults_check_group_context_and_ambiguous_matches(library):
    P = library
    one = P.create(BUYER['id'], 'One', P.default_config())['preset']['latest_version']['id']
    two = P.create(BUYER['id'], 'Two', P.default_config())['preset']['latest_version']['id']
    P.set_default(BUYER['id'], one, context={'geos': ['UZ']})
    P.set_default(BUYER['id'], two, context={'currency': 'USD'})
    assert P.select_default(BUYER['id'], 125, {'geos':['UZ'],'currency':'USD'}) is None
    P.set_default(BUYER['id'], one, 125)
    assert P.select_default(BUYER['id'], 125, {'geos':['UZ'],'currency':'USD'})['version_id'] == one
    access.set_role(BUYER['id'], 'buyer', [9], OWNER['id'])
    assert P.select_default(BUYER['id'], 125, {'geos':['UZ'],'currency':'USD'}) is None


def test_default_rejects_incompatible_geo_and_context_type(library):
    P = library
    cfg = P.default_config()
    cfg['context']['geos'] = ['US']
    vid = P.create(BUYER['id'], 'US', cfg)['preset']['latest_version']['id']
    with pytest.raises(P.PolicyError):
        P.set_default(BUYER['id'], vid, 125)
    with pytest.raises(P.PolicyError):
        P.set_default(BUYER['id'], vid, context=[])


def test_preview_modes_and_disabled_roi_match_execution_contract(library):
    P = library
    cfg = P.default_config()
    cfg['thresholds']['profit_hold_enabled'] = True
    cfg['rule_modes']['roi_hold'] = 'off'
    d = P.create(BUYER['id'], 'Rules', cfg)
    db.exe("INSERT INTO fb_adsets(adset_id,campaign_id,last_ad_status) VALUES ('test','mine','ACTIVE')")
    db.exe("INSERT INTO fb_journal(ts,event,campaign_id,adset_id,status,spend,leads,sales,revenue) "
           "VALUES (?,'check','mine','test','ACTIVE',30,14,1,10)", (db.now(),))
    p = P.preview_assignment(BUYER['id'],d['preset']['latest_version']['id'],['mine'],mode='paused')
    action = p['targets'][0]['actions'][0]
    assert action['action'] == 'stop_adset'
    assert action['mode'] == 'paused' and action['will_execute'] is False


def test_preview_keeps_existing_wait_terms_and_unknown_data_unknown(library):
    P = library
    cfg = P.default_config()
    cfg['thresholds']['wait_days_no_approve'] = 1
    d = P.create(BUYER['id'], 'New', cfg)
    old = P.default_config()
    old['thresholds']['wait_days_no_approve'] = 365
    db.exe("INSERT INTO fb_adsets(adset_id,campaign_id,stage,last_ad_status,ad_paused_at,rule_cycle_config) "
           "VALUES ('held','mine','wait_approve','PAUSED','2026-10-01T00:00:00',?)", (db.jdump(old),))
    db.exe("INSERT INTO fb_journal(ts,event,campaign_id,adset_id,status,spend,leads,sales,revenue) "
           "VALUES (?,'check','mine','held','ACTIVE',10,14,0,0)", (db.now(),))
    assert P._snapshot_actions(d['preset']['latest_version']['config'],'mine') == []
    db.exe("UPDATE fb_adsets SET stage='new',last_ad_status='ACTIVE' WHERE adset_id='held'")
    db.exe("UPDATE fb_journal SET spend=100,revenue=NULL WHERE adset_id='held'")
    assert P._snapshot_actions(d['preset']['latest_version']['config'],'mine') == []

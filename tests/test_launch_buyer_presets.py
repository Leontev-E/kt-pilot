"""Regressions from TEAM_A Sam's Club inheriting an BUYER3 preset and shortened tags."""
import asyncio
import pytest
from urllib.parse import parse_qs,urlsplit

from app import db,launch_api,launcher,launches
from tests.test_launcher import FULL
from tests.test_launch_api_guards import launch_env,preview,spec,headers

PRESETS=[{'id':'239992','name':"US // Sam's Club Revshare [BUYER3]",'geo':'25-54 US','objective':'OUTCOME_LEADS'},
         {'id':'240427','name':"US // Sam's Club Revshare [TEAM_A]",'geo':'25-54 US','objective':'OUTCOME_LEADS'}]
PREP={'campaign':{'id':155,'name':"US // Sam's Club Revshare [TEAM_A]"},'geo':{'codes':['US']},'offers':[{'id':580}]}


def test_buyer_marker_breaks_same_product_same_geo_tie():
    assert launch_api.pick_preset(PRESETS,['US'],PREP['campaign']['name'])=='240427'


def test_old_launch_and_shared_offer_memory_cannot_cross_buyers(env):
    db.set_setting(launch_api.PRESET_BY_OFFER,db.jdump({'580':'239992'}))
    db.exe('INSERT INTO fb_batches(id,account,keitaro_campaign_id,jobs,status,created_at) VALUES (?,?,?,?,?,?)',
           ('old','19034351',155,db.jdump([{'status':'done','spec':{'preset':'239992'}}]),'done','2026-10-27'))
    assert launch_api.choose_preset(PRESETS,PREP)[0]=='240427'


def test_a_different_buyers_only_preset_is_not_a_fallback(env):
    assert launch_api.choose_preset(PRESETS[:1],PREP)==('','')


def test_wrong_geo_in_history_is_not_reused(env):
    db.set_setting(launch_api.PRESET_BY_OFFER,db.jdump({'580':'wrong'}))
    presets=[{'id':'wrong','name':"PL // Sam's Club Revshare [TEAM_A]",'geo':'25-54 PL','objective':'OUTCOME_LEADS'},PRESETS[1]]
    assert launch_api.choose_preset(presets,PREP)[0]=='240427'


def test_full_campaign_parameters_survive_default_build_and_correlation():
    built=launcher.build_url_params(FULL,buyer_tag='and',pixel='3916359135336749')
    assert built['dropped']==[]
    spec=launches.correlated_spec({'link':'https://tracker.example.test/CVsRCjRz','url_tags':built['query']})
    params=parse_qs(spec['url_tags'])
    assert {'ad','pxl','external_id','creative_id','ad_campaign_id','source','acc','placement','buyer','adset','ev','site','ktl'}<=set(params)
    assert spec['link']=='https://tracker.example.test/CVsRCjRz'
    assert params['pxl']==['3916359135336749']
    assert launches.correlated_spec(spec)==spec


def test_legacy_marker_moves_to_tags_without_changing_other_url_parts():
    spec=launches.correlated_spec({'link':'https://tracker.test/a?source=FB&ktl=abcdef123456#offer','url_tags':'ad={{ad.id}}'})
    assert spec['link']=='https://tracker.test/a?source=FB#offer'
    assert parse_qs(spec['url_tags'])['ktl']==['abcdef123456']


def test_explicit_foreign_preset_is_blocked_before_pixel_write(launch_env,monkeypatch):
    from app import bridge
    client,calls,_=launch_env
    async def wrong():return [{'id':'preset-uz','name':'UZ // Test [BUYER3]','geo':'25-65 UZ','objective':'OUTCOME_LEADS'}]
    monkeypatch.setattr(bridge,'presets',wrong)
    r=client.post('/api/fb/launch',headers=headers(),json=spec())
    assert r.status_code==409
    assert not calls


def test_preset_changed_after_preview_cannot_be_queued(launch_env,monkeypatch):
    from app import bridge
    client,calls,_=launch_env;plan=preview(client)
    async def wrong():return [{'id':'preset-uz','name':'UZ // Test [BUYER3]','geo':'25-65 UZ','objective':'OUTCOME_LEADS'}]
    monkeypatch.setattr(bridge,'presets',wrong)
    r=client.post('/api/fb/launch',headers=headers(),json={**spec(),'preview':False,'plan_id':plan['plan_id']})
    assert r.status_code==409 and not any(c[0]=='launch' for c in calls)


def test_queued_worker_checks_preset_buyer_again(env,monkeypatch):
    from app import access,bridge,cabinets
    from tests.conftest import OWNER
    access.touch_user(OWNER);cabinets.claim(OWNER['id'],'19034351','1656730132308493');db.set_setting('write_enabled','1')
    async def presets():return PRESETS
    monkeypatch.setattr(bridge,'presets',presets)
    b={'created_by':OWNER['id'],'account':'19034351','keitaro_campaign_id':155,'campaign_name':PREP['campaign']['name']}
    j={'ad_account':'1656730132308493','spec':{'preset':'239992'}}
    with pytest.raises(launches.LaunchError):asyncio.run(launches._authorize_upload(b,j))

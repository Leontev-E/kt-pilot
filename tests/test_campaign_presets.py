"""TEAM_A's SmartWatch must not inherit the historical CloudVPN template."""
import asyncio

import pytest
from fastapi import HTTPException

from app import bridge, db, launch_api as A
from tests.test_launch_api_guards import launch_env, headers, spec

PRESETS = [
    {'id':'238770','name':'US // CloudVPN старый','geo':'38-65 US','objective':'OUTCOME_LEADS'},
    {'id':'240366','name':'US // CloudVPN PILOT','geo':'38-65 US','objective':'OUTCOME_LEADS'},
    {'id':'240558','name':'US // SmartWatch [TEAM_A] Pilot','geo':'35-65 US','objective':'OUTCOME_LEADS'},
]
WATCH = {'campaign':{'id':160,'name':'US // SmartWatch [TEAM_A] Pilot'},'geo':{'codes':['US']},
         'offers':[{'id':564,'name':'US SmartWatch demo','country':['United States']},
                   {'id':242,'name':'Fallback (не открывать)','country':''}]}


def old_launch(kid, preset):
    db.exe('INSERT INTO fb_batches(id,account,keitaro_campaign_id,jobs,status,created_at) VALUES (?,?,?,?,?,?)',
           ('old','19034351',kid,db.jdump([{'status':'done','spec':{'preset':preset}}]),'done','2026-10-30'))


def test_exact_smartwatch_name_wins_over_a_contaminated_launch_and_offer_history(env):
    old_launch(160,'238770')
    db.set_setting(A.PRESET_BY_OFFER,db.jdump({'TEAM_A:US:564':'238770','TEAM_A:US:242':'238770'}))
    assert A.choose_preset(PRESETS,WATCH)[0] == '240558'


def test_cloudvpn_pilot_does_not_reuse_the_other_named_variant(env):
    prepared = {**WATCH,'campaign':{'id':152,'name':'US // CloudVPN PILOT'},'offers':[{'id':581}]}
    old_launch(152,'238770')
    assert A.choose_preset(PRESETS,prepared)[0] == '240366'


def test_an_exact_campaign_template_excludes_other_products_and_variants(env):
    assert [p['id'] for p in A.eligible_presets(PRESETS,WATCH)] == ['240558']


def test_pilot_is_not_a_product_match_and_geo_alone_is_not_enough():
    assert A.pick_preset(PRESETS[:2],['US'],WATCH['campaign']['name']) == ''


def test_technical_offers_are_not_saved_as_a_product_template_binding(env):
    A.remember_offer_preset(WATCH['offers'],'240558',WATCH)
    memory = db.jload(db.get_setting(A.PRESET_BY_OFFER),{})
    assert memory['TEAM_A:US:564'] == '240558'
    assert 'TEAM_A:US:242' not in memory


def test_wrong_product_is_rejected_before_pixel_or_queue_mutation(launch_env,monkeypatch):
    client,calls,env=launch_env
    next(c for c in env.kt.campaigns if c['id']==2)['name']=WATCH['campaign']['name']
    async def presets():return PRESETS
    monkeypatch.setattr(bridge,'presets',presets)
    response=client.post('/api/fb/launch',headers=headers(),json={**spec(),'preset':'238770'})
    assert response.status_code==409
    assert not calls


def test_a_queued_job_cannot_reuse_a_foreign_product_template(env,monkeypatch):
    from app import access,cabinets,launches
    from tests.conftest import OWNER
    access.touch_user(OWNER)
    cabinets.claim(OWNER['id'],'19034351','2077249349832731')
    async def presets():return PRESETS
    monkeypatch.setattr(bridge,'presets',presets)
    batch={'created_by':OWNER['id'],'account':'19034351','keitaro_campaign_id':160,
           'campaign_name':WATCH['campaign']['name']}
    job={'ad_account':'2077249349832731','spec':{'preset':'238770'}}
    with pytest.raises(launches.LaunchError):
        asyncio.run(launches._authorize_upload(batch,job))


def test_a_unique_product_in_real_offers_can_identify_a_generic_campaign_name(env):
    prepared={**WATCH,'campaign':{'id':161,'name':'US // Гаджет [TEAM_A]'}}
    assert A.choose_preset(PRESETS,prepared)[0]=='240558'

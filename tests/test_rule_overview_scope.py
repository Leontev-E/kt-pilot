import asyncio
from types import SimpleNamespace

from app import access, cabinets, db, launch_api, rule_presets as P
from tests.conftest import BUYER, OWNER, BUYER2


def test_autopilot_overview_does_not_leak_foreign_private_policy(env,monkeypatch):
    for user in (BUYER,OWNER,BUYER2):
        access.touch_user(user)
    access.set_role(BUYER['id'],'buyer',[4],OWNER['id'])
    cabinets.claim(BUYER['id'],'acc','mine')
    cabinets.claim(BUYER2['id'],'acc','other')
    for cid,cab in [('mine','mine'),('foreign','other')]:
        db.exe('INSERT INTO fb_campaigns(campaign_id,account,ad_account,keitaro_campaign_id) VALUES (?,?,?,?)',(cid,'acc',cab,125))
    P.refresh_context([{'id':125,'name':'UZ test','group_id':4}])
    monkeypatch.setattr(launch_api.autopilot,'overview',lambda:dict(
        campaigns=[dict(campaign_id='mine'),dict(campaign_id='foreign',rule_policy={'config':'private'})],
        adsets=[dict(campaign_id='foreign')],proposals=[],journal=[dict(campaign_id='foreign')],checks=[],issues=[]))
    who=SimpleNamespace(user={'tg_id':BUYER['id']},scope=access.scope_for(BUYER['id']))
    result=asyncio.run(launch_api.autopilot_view(who))
    assert [row['campaign_id'] for row in result['campaigns']]==['mine']
    assert not result['journal'] and not result['adsets']

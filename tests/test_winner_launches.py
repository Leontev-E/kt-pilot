import copy
from datetime import datetime,timezone
import pytest
from app import winner_launches as W

NOW=datetime(2026,11,3,10,tzinfo=timezone.utc)

def test_current_direct_command_binds_campaign_count_and_samara_midnight():
    x=W.parse_intent('Разбери мою компанию в кейтаро 135, найди самые прибыльные крео и запусти их сегодня в полночь. Сделай 4 компании',NOW)
    assert x['campaign_id']==135 and x['count']==4
    assert x['due_utc']=='2026-11-03T20:00:00+00:00'
    assert x['timezone']=='Europe/Samara'

def test_explicit_moscow_time_and_budget():
    x=W.parse_intent('Запусти 4 кампании для КТ 135 сегодня в 16:00 МСК, бюджет каждой кампании 12 долларов',NOW)
    assert x['due_utc']=='2026-11-03T13:00:00+00:00' and x['budget']==12

@pytest.mark.parametrize('text',[
    'Покажи пример: запусти 4 кампании для КТ 135 сегодня в полночь',
    'Как запустить 4 кампании для КТ 135 сегодня в полночь?',
    'Разбери КТ135 и найди лучшие креативы',
    'Не запускай рекламу. Запусти 4 кампании для КТ 135 в полночь',
    'Запусти 99 кампаний для КТ135 сегодня в полночь',
    'Запусти 4 кампании для КТ135 сегодня в 05:00 по Самаре',
])
def test_ambiguous_or_non_action_text_never_authorizes_writes(text):
    with pytest.raises(W.WinnerError):W.parse_intent(text,NOW)

def test_missing_time_is_reported_and_never_defaults_to_now():
    with pytest.raises(W.WinnerError,match='время'):W.parse_intent('Запусти 4 кампании для КТ135',NOW)

def test_group_ranking_includes_losing_copies_and_distinct_assets():
    ads=[{'ad_id':'1','spend':'10'},{'ad_id':'2','spend':'30'},{'ad_id':'3','spend':'5'}]
    metas={'1':{'creative':{'image_hash':'A'}},'2':{'creative':{'image_hash':'A'}},'3':{'creative':{'video_id':'B'}}}
    tracker={'1':{'conversions':10,'sales':2,'sale_revenue':30},'3':{'conversions':4,'sales':1,'sale_revenue':23}}
    ranked=W.group_creatives(ads,metas,tracker)
    assert ranked[0]['media_key']=='video:B' and ranked[0]['profit']==18
    assert ranked[1]['media_key']=='image:A' and ranked[1]['profit']==-10
    assert ranked[1]['spend']==40

def test_unknown_media_with_spend_fails_closed():
    with pytest.raises(W.WinnerError,match='медиа'):
        W.group_creatives([{'ad_id':'1','spend':'10'}],{'1':{'creative':{}}},{})

def test_non_finite_metrics_fail_instead_of_manufacturing_profit():
    with pytest.raises(W.WinnerError):
        W.group_creatives([{'ad_id':'1','spend':'nan'}],{'1':{'creative':{'image_hash':'A'}}},{})

def test_zero_income_approve_does_not_become_a_winner():
    rows=W.group_creatives([{'ad_id':'1','spend':'2'}],{'1':{'creative':{'image_hash':'A'}}},{'1':{'sales':1,'sale_revenue':0}})
    assert rows[0]['profit']==-2

def test_winner_recovery_failure_does_not_postpone_autopilot_checks(env,monkeypatch):
    import asyncio
    from app import autopilot,scheduler
    called=[];sleeps=[]
    async def sleep(_):
        sleeps.append(1)
        if len(sleeps)>1:raise asyncio.CancelledError()
    async def tick():called.append('checked')
    def recover():raise ValueError('Malformed saved winner job')
    monkeypatch.setattr(scheduler.asyncio,'sleep',sleep)
    monkeypatch.setattr(W,'recover',recover)
    monkeypatch.setattr(autopilot,'enabled',lambda:True)
    monkeypatch.setattr(autopilot,'tick',tick)
    with pytest.raises(asyncio.CancelledError):asyncio.run(scheduler.autopilot_loop())
    assert called==['checked']

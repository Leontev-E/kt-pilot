"""Reproduce the real Mini App command and the exact affirmative option it offered."""
from datetime import datetime,timezone
import pytest
from app import winner_intent as I,winner_launches as W,access,keitaro
from app import winner_api,meta_graph,autopilot,bridge,agent
from tests.test_winner_worker import worker
from tests.conftest import run,BUYER
NOW=datetime(2026,11,4,6,22,tzinfo=timezone.utc)
ORIGINAL='Найди топ прибыльных крео на UZ // DemoOffer [BUYER3] quiz 7 штук. И запусти сейчас с ними новые компании'
CONFIRMED='Да, запустить 7 по КТ 125 сейчас'
CATALOG=[{'id':125,'name':'UZ // DemoOffer [BUYER3] quiz','group_id':7},
         {'id':126,'name':'~UZ // DemoOffer [BUYER3] - сундук','group_id':7}]
REAL_PREPARE=W.prepare

def test_exact_confirmation_option_authorizes_its_explicit_target_count_and_time():
    intent=I.parse_intent(CONFIRMED,NOW)
    assert intent['campaign_id']==125 and intent['count']==7 and intent['immediate'] is True

def test_exact_first_request_resolves_only_the_canonical_tracker_name():
    intent=I.parse_intent(ORIGINAL,NOW,campaigns=CATALOG)
    assert intent['campaign_id']==125 and intent['count']==7 and intent['immediate'] is True

@pytest.mark.parametrize('text',[
    'Вот пример: '+CONFIRMED,'Не надо запускать. '+CONFIRMED,
    'Как запустить 7 по КТ 125 сейчас?', '«'+CONFIRMED+'»',
    'Да', 'Нет, запустить 7 по КТ 125 сейчас',
])
def test_confirmation_wording_does_not_bypass_authorization_for_examples_or_negation(text):
    with pytest.raises(I.WinnerIntentError):I.parse_intent(text,NOW)

def test_canonical_name_resolution_never_uses_a_model_supplied_target():
    with pytest.raises(I.WinnerIntentError):I.parse_intent(ORIGINAL,NOW,campaigns=CATALOG[1:])

def test_two_tracker_names_need_clarification():
    with pytest.raises(I.WinnerIntentError):
        I.parse_intent(ORIGINAL+' и ~UZ // DemoOffer [BUYER3] - сундук',NOW,campaigns=CATALOG)

def test_explicit_campaign_count_takes_priority_over_how_many_creatives_were_requested():
    intent=I.parse_intent('Найди 7 крео для КТ125 и запусти 3 кампании сейчас',NOW)
    assert intent['count']==3

def test_real_tool_submits_a_unique_named_campaign_without_extra_confirmation(worker):
    async def catalog():return {135:{'id':135,'name':'UZ // Selected [TEAM_A]','group_id':4}}
    worker.monkeypatch.setattr(keitaro,'campaign_map',catalog)
    text='Найди топ прибыльных крео на UZ // Selected [TEAM_A] 4 штуки. И запусти сейчас новые компании'
    async def check():
        ctx=worker.context(text=text)
        result=await W.submit(ctx,{'campaign_id':135,'count':4})
        saved=W._get(result['id'])
        assert saved['state']['intent']['campaign_id']==135 and saved['state']['intent']['count']==4
        assert result['status']=='queued'
    run(check())
    assert worker.graph.posts==[]

def test_insufficient_unique_winners_requests_a_composition_instead_of_failing():
    winners=[{'media_key':str(i),'profit':50-i,'sales':1,'spend':1} for i in range(4)]
    with pytest.raises(W.NeedInput) as error:W.select_winners(winners,{'count':7})
    assert error.value.choices['creative_counts']==[
        {'id':'unique','count':4,'name':'4 кампании без повторов'},
        {'id':'repeated','count':7,'name':'7 кампаний с повторами прибыльных креативов'}]

def test_repeats_require_explicit_user_authorization_and_keep_exact_campaign_count():
    text='Запусти 7 кампаний КТ125 сейчас с повторами прибыльных креативов'
    intent=I.parse_intent(text,NOW)
    winners=[{'media_key':str(i),'profit':50-i,'sales':1,'spend':1} for i in range(4)]
    chosen=W.select_winners(winners,intent)
    assert len(chosen)==7 and [r['media_key'] for r in chosen]==['0','1','2','3','0','1','2']

def test_explicit_no_repeats_never_enables_repeated_creatives():
    intent=I.parse_intent('Запусти 7 кампаний КТ125 сейчас без повторов',NOW)
    assert not intent.get('allow_repeated_creatives')

def test_composition_choices_are_visible_but_private_metadata_is_not_exposed():
    out=winner_api._safe({'id':'job','choices':{'creative_counts':[{'id':'unique','name':'4 кампании без повторов','count':4,'secret':'hidden'}]}})
    assert out['choices']['creative_counts']==[{'id':'unique','name':'4 кампании без повторов'}]

def test_seven_campaigns_on_four_winners_are_created_only_after_explicit_composition_reply(worker):
    import copy,httpx
    from app.tools import Ctx
    sources={j['source']['id']:j['source'] for j in worker.plan['jobs']}
    account=worker.plan['account'];cabinet=worker.plan['ad_account']
    async def handler(request):
        path=request.url.path.removeprefix('/v24.0/')
        if request.method=='GET' and path=='':
            wanted=request.url.params['ids'].split(',')
            return httpx.Response(200,json={aid:copy.deepcopy(sources[aid]) for aid in wanted})
        if request.method=='GET' and path=='act_'+cabinet+'/insights':
            return httpx.Response(200,json={'data':[{'ad_id':aid,'spend':'2'} for aid in sources]})
        return await worker.graph.handler(request)
    async def accounts(everything=False):return [{'id':account,'allowed':True}]
    async def tracker(*args,**kwargs):return {aid:{'conversions':5,'sales':1,'sale_revenue':23} for aid in sources}
    worker.monkeypatch.setattr(meta_graph,'transport',httpx.MockTransport(handler))
    worker.monkeypatch.setattr(bridge,'accounts',accounts)
    worker.monkeypatch.setattr(autopilot,'_tracker',tracker)
    # Exercise the real metadata, profit aggregation and plan builder, not the fixture's prepared plan.
    worker.monkeypatch.setattr(W,'prepare',REAL_PREPARE)
    async def check():
        ctx=worker.context(text='Запусти 7 кампаний КТ135 сейчас, бюджет каждой кампании 30 USD')
        first=await W.submit(ctx,{})
        await W.process(first['id'])
        pending=W.public(BUYER['id'],first['id'])
        assert pending['status']=='needs_input' and pending['missing']==['Состав запуска']
        assert worker.graph.posts==[]
        reply='7 кампаний с повторами прибыльных креативов'
        current=Ctx(scope=ctx.scope,user=BUYER,surface='app',conv_id=ctx.conv_id,
                    request_id=agent.add_message(ctx.conv_id,'user',reply),request_text=reply)
        resumed=await W.submit(current,{'job_id':first['id']})
        assert resumed['id']==first['id']
        await W.process(first['id'])
        result=W.public(BUYER['id'],first['id'])
        assert result['status']=='scheduled',result['error']
        assert len(result['campaigns'])==7 and result['budget_total']==210
        assert result['unique_creative_count']==4
    run(check())
    assert len(worker.graph.created('campaigns'))==7
    creatives=worker.graph.created('adcreatives')
    from urllib.parse import parse_qs
    assert len({c['object_story_id'] for c in creatives})==4
    assert len({parse_qs(c['url_tags'])['ktl'][0] for c in creatives})==7

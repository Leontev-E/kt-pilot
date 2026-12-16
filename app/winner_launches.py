"""Durable historical-creative launches. Model arguments never authorize paid writes."""
from __future__ import annotations
import asyncio,copy,hashlib,json,math,re,secrets,time
from decimal import Decimal,ROUND_DOWN
from datetime import datetime,timedelta,timezone
from urllib.parse import parse_qs,urlsplit
from zoneinfo import ZoneInfo
from . import access,autopilot as A,bridge,cabinets,db,fbtool,keitaro,launcher,launches,meta_graph,policy,profit_hold,rule_presets,writes
from . import providers, winner_intent

TZ='Europe/Samara'
MAX_COUNT=12
_tasks={}
OPEN=('queued','analyzing','preparing')
SOURCE_FIELDS=('id,name,account_id,status,campaign{id,name,status,objective,buying_type,special_ad_categories,daily_budget},'
    'adset{id,name,status,campaign_id,daily_budget,bid_strategy,bid_amount,targeting,promoted_object,optimization_goal,billing_event,attribution_spec},'
    'creative{id,name,url_tags,object_story_spec,effective_object_story_id,image_hash,video_id}')
PROOF_FIELDS=('id,name,status,effective_status,account_id,campaign{id,name,status,objective},'
    'adset{id,name,status,start_time,daily_budget,bid_strategy,bid_amount,targeting,promoted_object},'
    'creative{id,name,url_tags,object_story_spec,effective_object_story_id,image_hash,video_id}')

class WinnerError(ValueError):
    def __init__(self,message,status_code=409):
        super().__init__(message);self.status_code=status_code

def _now():return datetime.now(timezone.utc)
def _number(v):
    try:n=float(v or 0)
    except (TypeError,ValueError):raise WinnerError('Некорректные денежные показатели') from None
    if not math.isfinite(n) or n<0:raise WinnerError('Некорректные денежные показатели')
    return n

def parse_intent(text,now=None):
    try:return winner_intent.parse_intent(text,now or _now())
    except winner_intent.WinnerIntentError as error:raise WinnerError(str(error)) from None

async def _parse_request(ctx,scope):
    try:return winner_intent.parse_intent(ctx.request_text,_now()),None
    except winner_intent.WinnerIntentError as error:
        if error.field not in ('campaign','time'):raise WinnerError(str(error)) from None
    catalog=await keitaro.campaign_map()
    scoped=[c for c in catalog.values() if scope.allows_group(c.get('group_id'))]
    # Only recent user messages in this authenticated conversation may supply
    # missing context. A previously submitted job is a boundary against repeats.
    boundary=db.one('SELECT MAX(request_id) AS id FROM ai_winner_jobs WHERE conv_id=?',(ctx.conv_id,)) or {}
    previous=db.q("SELECT id,content,created_at FROM messages WHERE conv_id=? AND role='user' AND id<? AND id>? "
        "AND julianday(created_at)>=julianday((SELECT created_at FROM messages WHERE id=?))-2.0/24 ORDER BY id DESC LIMIT 8",
        (ctx.conv_id,ctx.request_id,boundary.get('id') or 0,ctx.request_id))
    try:return winner_intent.parse_followup(ctx.request_text,previous,_now(),campaigns=scoped)
    except winner_intent.WinnerIntentError as error:raise WinnerError(str(error)) from None

def media_key(cr):
    story=cr.get('object_story_spec') or {};video=cr.get('video_id') or story.get('video_data',{}).get('video_id')
    image=cr.get('image_hash') or story.get('link_data',{}).get('image_hash')
    return 'video:'+str(video) if video else 'image:'+str(image) if image else ''

def destination(cr):
    s=cr.get('object_story_spec') or {}
    value=(s.get('link_data') or {}).get('link') or ((s.get('video_data') or {}).get('call_to_action') or {}).get('value',{}).get('link')
    if not value:return str(cr.get('_resolved_destination') or '')
    u=urlsplit(value);return u.scheme+'://'+u.netloc+u.path

async def resolve_sources(graph,ads):
    """Fresh Meta post metadata identifies post-only creatives; never guess a URL."""
    from . import campaign_copies as C
    posts={}
    for ad in ads:
        cr=ad.get('creative') or {}
        if cr.get('object_story_spec'):continue
        cr.pop('_resolved_destination',None)
        post=cr.get('effective_object_story_id')
        if not post:continue
        if post not in posts:
            try:posts.update(await C.resolve_destinations(graph,[ad]))
            except C.CopyError:continue
        if post in posts:cr['_resolved_destination']=posts[post]

async def _check_post_sources(graph,plan):
    ads=[copy.deepcopy(j['source']) for j in plan['jobs'] if not j['source']['creative'].get('object_story_spec')]
    await resolve_sources(graph,ads)
    if any(destination(a['creative'])!=plan['link'] for a in ads):
        raise WinnerError('Ссылка исходного поста изменилась или недоступна; включение не отправлено')

def group_creatives(ads,metas,tracker):
    grouped={};seen=set()
    for ad in ads:
        aid=str(ad['ad_id'])
        if aid in seen:raise WinnerError('В отчёте Meta повторяются объявления')
        seen.add(aid);key=media_key((metas.get(aid) or {}).get('creative') or {})
        if not key:raise WinnerError('Не определено медиа объявления с расходом; выборка неполная')
        t=tracker.get(aid) or {};spend=_number(ad.get('spend'));income=_number(t.get('sale_revenue'))
        perf={'ad_id':aid,'spend':spend,'revenue':income,'leads':int(_number(t.get('conversions'))),'sales':int(_number(t.get('sales'))),'profit':round(income-spend,2)}
        g=grouped.setdefault(key,{'media_key':key,'spend':0,'revenue':0,'leads':0,'sales':0,'ads':[]})
        for f in ('spend','revenue','leads','sales'):g[f]+=perf[f]
        g['ads'].append(perf)
    for g in grouped.values():
        g['spend']=round(g['spend'],2);g['profit']=round(g['revenue']-g['spend'],2)
        g['ads'].sort(key=lambda a:a['profit'],reverse=True)
    return sorted(grouped.values(),key=lambda g:g['profit'],reverse=True)

def tables():
    db.exe('''CREATE TABLE IF NOT EXISTS ai_winner_jobs(id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,conv_id TEXT NOT NULL,
        request_id INTEGER UNIQUE NOT NULL,status TEXT NOT NULL,state TEXT NOT NULL,error TEXT,created_at TEXT,updated_at TEXT,
        lease TEXT,lease_until REAL DEFAULT 0,cancel_requested INTEGER DEFAULT 0)''')
    db.exe('''CREATE TABLE IF NOT EXISTS ai_winner_receipts(job_id TEXT NOT NULL,op TEXT NOT NULL,status TEXT NOT NULL,
        response TEXT,created_at TEXT,PRIMARY KEY(job_id,op))''')

def _get(jid):
    tables();r=db.one('SELECT * FROM ai_winner_jobs WHERE id=?',(str(jid),))
    if not r:raise WinnerError('Задание не найдено',404)
    r['state']=db.jload(r['state'],{});return r

def _save(row,status=None,error=None):
    if status:row['status']=status
    row['error']=error;row['updated_at']=db.now()
    with db._lock:
        sql='UPDATE ai_winner_jobs SET status=?,state=?,error=?,updated_at=? WHERE id=?'
        args=(row['status'],db.jdump(row['state']),error,row['updated_at'],row['id'])
        if row.get('_worker_lease'):sql+=' AND lease=?';args+=(row['_worker_lease'],)
        if db.conn().execute(sql,args).rowcount!=1:raise WinnerError('Задание передано другому обработчику')

def public(user_id,jid):
    row=_get(jid);scope=access.scope_for(user_id)
    if row['user_id']!=int(user_id) or not scope.can_write:raise WinnerError('Задание не найдено',404)
    s=row['state'];intent=s.get('intent') or {};plan=s.get('plan') or {}
    if s.get('group_id') and not scope.allows_group(s['group_id']):raise WinnerError('Задание не найдено',404)
    slots=3 if plan.get('structure')=='1-3-1' else 1
    campaigns=[]
    for item in s.get('results',[]):
        dto={k:item.get(k) for k in ('campaign_id','adset_id','ad_id','filename','budget','status')}
        children=item.get('adsets') or ([dict(item,slot=1)] if item.get('adset_id') else [])
        dto['adsets']=[{k:child.get(k) for k in ('slot','adset_id','ad_id','budget','status')} for child in children]
        campaigns.append(dto)
    return {'id':row['id'],'conv_id':row['conv_id'],'status':row['status'],'campaign_id':intent.get('campaign_id'),'campaign_name':s.get('campaign_name'),
            'structure':plan.get('structure') or '1-1-1','adsets_per_campaign':slots,
            'adset_count':sum(bool(a.get('adset_id')) for c in campaigns for a in c['adsets']),
            'ad_count':sum(bool(a.get('ad_id')) for c in campaigns for a in c['adsets']),
            'unique_creative_count':len({j.get('media_key') for j in plan.get('jobs',[]) if j.get('media_key')}),
            'source_guarded':bool(plan.get('guarded') and any(r.get('status')=='guarded' for r in s.get('results',[]))),
            'due_samara':plan.get('due_samara') or intent.get('due_samara'),'budget_total':plan.get('budget_total'),
            'error':row.get('error'),'missing':s.get('missing') or [],'choices':s.get('choices') or {},
            'candidates':[{**{k:j.get(k) for k in ('filename','profit','leads','sales','budget')},'small_sample':j.get('leads',0)<10} for j in plan.get('jobs',[])],
            'campaigns':campaigns,
            'created_at':row['created_at'],'updated_at':row['updated_at'],'url':'/#winnerlaunch/'+row['id']}

def list_for(user_id):
    tables();rows=db.q('SELECT id FROM ai_winner_jobs WHERE user_id=? ORDER BY created_at DESC LIMIT 30',(int(user_id),))
    result=[]
    for r in rows:
        try:result.append(public(user_id,r['id']))
        except WinnerError:continue
    return result

def _verified_message(ctx):
    r=db.one('SELECT m.*,c.user_id,c.surface FROM messages m JOIN conversations c ON c.id=m.conv_id WHERE m.id=?',(ctx.request_id,))
    if not r or r['role']!='user' or r['content']!=ctx.request_text or r['conv_id']!=ctx.conv_id or r['user_id']!=ctx.scope.user_id:
        raise WinnerError('Не подтверждено исходное поручение пользователя')
    if r['surface'] not in ('app','private'):raise WinnerError('Запуск через ИИ доступен в личном чате или мини-аппе')
    return r

async def submit(ctx,args):
    tables();_verified_message(ctx)
    scope=access.scope_for(ctx.scope.user_id)
    if not scope.can_write or not writes.allowed() or not db.setting_bool('fb_autopilot'):raise WinnerError('Запись или автопилот сейчас выключены')
    # Only this server-stored user message determines target, count, time and explicit budget.
    existing=db.one('SELECT id FROM ai_winner_jobs WHERE request_id=?',(ctx.request_id,))
    if existing:return public(scope.user_id,existing['id'])
    if args.get('job_id'):
        return await _continue(ctx,args)
    intent,source=await _parse_request(ctx,scope)
    if args.get('campaign_id') is not None and int(args['campaign_id'])!=intent['campaign_id']:raise WinnerError('Номер кампании отличается от поручения')
    if args.get('count') is not None and int(args['count'])!=intent['count']:raise WinnerError('Количество отличается от поручения')
    campaign=await keitaro.campaign(intent['campaign_id'])
    if not scope.allows_group(campaign.get('group_id')):raise WinnerError('Кампания Keitaro недоступна',403)
    intent['due_samara']=datetime.fromisoformat(intent['due_utc']).astimezone(ZoneInfo(TZ)).isoformat() if intent['due_utc'] else 'Сразу'
    jid=secrets.token_hex(10);state={'intent':intent,'group_id':campaign['group_id'],'campaign_name':campaign['name'],
                                  'request_sha':hashlib.sha256(ctx.request_text.encode()).hexdigest()}
    if source:state['clarifications']=[{'id':source['id'],'sha':hashlib.sha256(source['content'].encode()).hexdigest()}]
    db.exe('INSERT OR IGNORE INTO ai_winner_jobs(id,user_id,conv_id,request_id,status,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
           (jid,scope.user_id,ctx.conv_id,ctx.request_id,'queued',db.jdump(state),db.now(),db.now()))
    actual=db.one('SELECT id FROM ai_winner_jobs WHERE request_id=?',(ctx.request_id,))['id']
    start(actual);return public(scope.user_id,actual)

def start(jid):
    if jid in _tasks and not _tasks[jid].done():return
    task=asyncio.create_task(process(jid));_tasks[jid]=task
    def finished(t):
        if _tasks.get(jid) is t:_tasks.pop(jid,None)
        if not t.cancelled() and t.exception():db.audit(None,'ai_winner_worker_error',{'job_id':jid,'error_type':type(t.exception()).__name__})
    task.add_done_callback(finished)

def recover():
    tables()
    if not writes.allowed() or not db.setting_bool('fb_autopilot'):return
    now=time.time()
    for row in db.q("SELECT id FROM ai_winner_jobs WHERE status IN ('queued','analyzing','preparing') AND lease_until<?",(now,)):
        start(row['id'])
    for row in db.q("SELECT id,state FROM ai_winner_jobs WHERE status='scheduled' AND lease_until<?",(now,)):
        state=db.jload(row['state'],{});plan=state.get('plan') or {}
        if plan.get('guarded') and any(r.get('status')=='guarded' for r in state.get('results',[])) and datetime.fromisoformat(plan['due_utc'])<=_now():start(row['id'])

async def stop():
    tasks=list(_tasks.values())
    for task in tasks:task.cancel()
    if tasks:await asyncio.gather(*tasks,return_exceptions=True)

async def cancel(user_id,jid):
    public(user_id,jid);row=_get(jid)
    if row['status'] in ('scheduled','partial','needs_attention'):
        raise WinnerError('Кампании уже могли быть созданы. Остановите их на экране «Автопилот»; повторного запуска не будет')
    db.exe('UPDATE ai_winner_jobs SET cancel_requested=1 WHERE id=?',(jid,))
    if row['status'] not in OPEN:_save(row,'cancelled')
    return public(user_id,jid)

async def process(jid):
    row=_get(jid);lease=secrets.token_hex(12)
    if row['status']=='scheduled':
        plan=row['state'].get('plan') or {}
        if not plan.get('guarded') or not any(r.get('status')=='guarded' for r in row['state'].get('results',[])):
            return
        if not plan.get('due_utc') or datetime.fromisoformat(plan['due_utc'])>_now():return
    elif row['status'] not in OPEN:return
    with db._lock:
        claimed=db.conn().execute('UPDATE ai_winner_jobs SET lease=?,lease_until=? WHERE id=? AND lease_until<? AND status=?',
            (lease,time.time()+900,jid,time.time(),row['status'])).rowcount
    if not claimed:return
    row['_worker_lease']=lease
    row['_release_due']=row['status']=='scheduled'
    try:
        if not row['state'].get('plan'):
            _save(row,'analyzing')
            row['state']['plan']=await prepare(row)
            _save(row,'preparing')
        await execute(row)
        _save(row,'scheduled')
    except asyncio.CancelledError:
        # Successful responses are already durable; pending writes will be reconciled, never replayed.
        raise
    except NeedInput as e:
        row['state'].update(missing=e.missing,choices=e.choices);_save(row,'needs_input',str(e))
    except Cancelled:
        _save(row,'cancelled','Неотправленная часть задания отменена; уже созданные кампании перечислены в деталях')
    except Exception as e:
        ambiguous=isinstance(e,meta_graph.GraphError) and e.ambiguous
        safe=str(e) if isinstance(e,(WinnerError,meta_graph.GraphError,keitaro.KeitaroError,rule_presets.PolicyError)) else 'Внутренняя ошибка подготовки. Повторный запуск не отправлен'
        if isinstance(e,meta_graph.GraphError) and e.checkpoint:
            safe='Meta требует подтверждения входа в Ads Manager для профиля '+str((row['state'].get('plan') or {}).get('account',''))+'. Подтвердите вход перед новым поручением. Повторные заливы не отправлены'
        status='needs_attention' if ambiguous else 'partial' if any(r.get('campaign_id') for r in row['state'].get('results',[])) else 'failed'
        _save(row,status,safe[:650])
        db.audit(row['user_id'],'ai_winner_job_error',{'job_id':jid,'status':status,'error_type':type(e).__name__})
    finally:
        db.exe('UPDATE ai_winner_jobs SET lease=NULL,lease_until=0 WHERE id=? AND lease=?',(jid,lease))

class NeedInput(WinnerError):
    def __init__(self,message,missing,choices=None):
        super().__init__(message);self.missing=missing;self.choices=choices or {}
class Cancelled(Exception):pass

async def _authorized(row,plan=None):
    scope=access.scope_for(row['user_id'])
    if not scope.can_write or not writes.allowed() or not db.setting_bool('fb_autopilot'):raise WinnerError('Права записи или режим работы изменились. Запуск остановлен')
    current=_get(row['id'])
    if current['cancel_requested']:raise Cancelled()
    if row.get('_worker_lease'):
        with db._lock:
            renewed=db.conn().execute('UPDATE ai_winner_jobs SET lease_until=? WHERE id=? AND lease=?',
                (time.time()+900,row['id'],row['_worker_lease'])).rowcount
        if renewed!=1:raise WinnerError('Задание передано другому обработчику')
    msg=db.one('SELECT m.content,m.role,c.user_id,c.surface FROM messages m JOIN conversations c ON c.id=m.conv_id WHERE m.id=?',(row['request_id'],))
    if not msg or msg['role']!='user' or msg['user_id']!=row['user_id'] or msg['surface'] not in ('app','private'):
        raise WinnerError('Исходное поручение больше недоступно')
    if hashlib.sha256(msg['content'].encode()).hexdigest()!=row['state']['request_sha']:
        raise WinnerError('Исходное поручение изменилось')
    for accepted in row['state'].get('clarifications',[]):
        reply=db.one('SELECT content,role,conv_id FROM messages WHERE id=?',(accepted['id'],))
        if not reply or reply['role']!='user' or reply['conv_id']!=row['conv_id'] or hashlib.sha256(reply['content'].encode()).hexdigest()!=accepted['sha']:
            raise WinnerError('Подтверждённое уточнение больше недоступно')
    intent=row['state']['intent'];kid=intent['campaign_id']
    keitaro.invalidate('campaign:')
    campaign=await keitaro.campaign(kid)
    if not scope.allows_group(campaign.get('group_id')):raise WinnerError('Доступ к кампании Keitaro изменился')
    if intent['due_utc']:
        delta=(_now()-datetime.fromisoformat(intent['due_utc'])).total_seconds()
        if (not row.get('_release_due') and delta>=0) or (row.get('_release_due') and not 0<=delta<=900):
            raise WinnerError('Время запуска прошло; автоматический запуск с опозданием запрещён')
    if plan:
        if launcher.campaign_link(campaign)!=plan['link']:raise WinnerError('Ссылка кампании изменилась после подготовки')
        if cabinets.may_launch(scope,plan['account'],plan['ad_account']):raise WinnerError('Доступ к кабинету изменился')
        if int(cabinets.owner_of(plan['account'],plan['ad_account'])['user_id'])!=plan['cabinet_owner']:
            raise WinnerError('Владелец кабинета изменился')
        rule_presets.validate_launch(row['user_id'],plan['rule_policy']['version_id'],campaign,plan['account'],plan['ad_account'],
                                    accepted=True,pinned=plan['rule_policy'])
        for j in plan['jobs']:
            held=db.one('SELECT stage,profit_hold_started_at FROM fb_adsets WHERE adset_id=?',(j['source']['adset']['id'],)) or {}
            if held.get('profit_hold_started_at') and held.get('stage') in ('wait_profit','to_delete','deleted'):
                raise WinnerError('Источник ожидает положительного ROI или был удалён после ожидания; перезапуск не отправлен')
            reason=profit_hold.start_block_reason(plan['account'],[j['source']['adset']['id']])
            if reason:raise WinnerError(reason)
    return scope,campaign

def _cabinet(scope,kid,wanted):
    known=db.q('SELECT DISTINCT account,ad_account FROM fb_campaigns WHERE keitaro_campaign_id=?',(kid,))
    choices=[]
    for cab in db.q('SELECT * FROM fb_cabinets'):
        if cabinets.may_launch(scope,cab['account'],cab['ad_account']):continue
        if wanted and cab['ad_account']!=wanted:continue
        choices.append(cab)
    associated=[c for c in choices if any(c['account']==k['account'] and c['ad_account']==k['ad_account'] for k in known)]
    choices=associated or choices
    if len(choices)!=1:
        raise NeedInput('Укажите кабинет для запуска', ['Кабинет'],{'cabinets':[{'id':c['ad_account'],'name':c.get('name') or c['ad_account']} for c in choices]})
    return choices[0]

def _select_policy(row,campaign,cab):
    actor=row['user_id'];kid=campaign['id'];account,ad_account=cab['account'],cab['ad_account']
    rule_presets.record_context(campaign)
    explicit=row['state'].get('rule_version_id')
    default=rule_presets.select_default(int(cab['user_id']),kid,{'geos':launcher.campaign_geo(campaign)['codes']})
    source_ids={r['rule_version_id'] for r in db.q('SELECT rule_version_id FROM fb_campaigns WHERE account=? AND ad_account=? AND keitaro_campaign_id=? AND managed=1',
                                                (account,ad_account,kid)) if r.get('rule_version_id')}
    valid=[]
    for preset in rule_presets.list_presets(actor):
        v=preset.get('latest_version')
        if not v or preset.get('archived_at') or (int(preset['owner_id'])!=int(cab['user_id']) and preset['visibility']!='shared'):continue
        try:pinned=rule_presets.validate_launch(actor,v['id'],campaign,account,ad_account)
        except rule_presets.PolicyError:continue
        valid.append(pinned)
    chosen=next((v for v in valid if v['version_id']==explicit),None) if explicit else None
    if explicit and not chosen:raise NeedInput('Выбранные правила недоступны или несовместимы', ['Правила'],{'rules':[{'id':v['version_id'],'name':v['name']} for v in valid]})
    if not chosen and default:chosen=next((v for v in valid if v['version_id']==default['id']),None)
    current=[v for v in valid if v['version_id'] in source_ids]
    if not chosen and len(current)==1:chosen=current[0]
    if not chosen and len(valid)==1:chosen=valid[0]
    if not chosen:raise NeedInput('Выберите совместимый пресет правил для новых кампаний. Его можно создать в форме запуска', ['Правила'],{'rules':[{'id':v['version_id'],'name':v['name']} for v in valid]})
    return chosen

def select_winners(ranked,intent):
    winners=[g for g in ranked if g['profit']>0 and g['sales']>=1 and g['spend']>0]
    count=intent['count']
    if not winners:raise WinnerError('Разных прибыльных креативов с подтверждённым доходом не найдено')
    if len(winners)<count and not intent.get('allow_repeated_creatives'):
        raise NeedInput(f'Найдено {len(winners)} разных прибыльных креативов, а кампаний нужно {count}. Выберите состав запуска',
            ['Состав запуска'],{'creative_counts':[
                {'id':'unique','count':len(winners),'name':f'{len(winners)} кампании без повторов'},
                {'id':'repeated','count':count,'name':f'{count} кампаний с повторами прибыльных креативов'}]})
    return [winners[i%len(winners)] for i in range(count)]

async def prepare(row):
    scope,campaign=await _authorized(row);intent=row['state']['intent'];kid=intent['campaign_id']
    cab=_cabinet(scope,kid,intent.get('ad_account'));account,ad_account=cab['account'],cab['ad_account']
    if providers.bulka_external_id(account):
        raise WinnerError("Для автозапуска исторических победителей 1–3–1 нужны ключ медиа и исходный пост каждого объявления. Мост Булки возвращает ссылку и URL-теги.")
    permitted=await bridge.accounts(everything=True)
    if not any(str(a.get('id'))==account and a.get('allowed') for a in permitted):raise WinnerError('Профиль FBTool не разрешён для записи')
    link=launcher.campaign_link(campaign)
    first=(A._now_msk().date()-timedelta(days=29));last=A._now_msk().date()
    async with meta_graph.profile(account) as graph:
        meta_account=await graph.call('act_'+ad_account,fields='id,name,account_status,currency,timezone_name')
        if meta_account.get('account_status')!=1:raise WinnerError('Рекламный кабинет Meta недоступен для запуска')
        if meta_account.get('currency')!='USD':raise WinnerError('Для этого запуска поддерживается подтверждённая валюта USD')
        report=await graph.call('act_'+ad_account+'/insights',fields='ad_id,ad_name,adset_id,campaign_id,spend',
            time_range={'since':str(first),'until':str(last)},level='ad',limit=500)
        ads=report.get('data')
        if not isinstance(ads,list) or len(ads)>5000:raise WinnerError('Неполный или слишком большой отчёт Meta')
        metas={}
        for offset in range(0,len(ads),40):
            ids=','.join(str(a['ad_id']) for a in ads[offset:offset+40])
            batch=await graph.call('',ids=ids,fields=SOURCE_FIELDS)
            for aid in ids.split(','):
                if not isinstance(batch.get(aid),dict) or str(batch[aid].get('account_id'))!=ad_account:raise WinnerError('Оригиналы объявлений доступны не полностью')
                metas[aid]=batch[aid]
        await resolve_sources(graph,list(metas.values()))
    tracker=await A._tracker([{'keitaro_campaign_id':kid}],list(metas),datetime.combine(first+timedelta(days=1),datetime.min.time()),strict=True)
    # Only the selected tracker destination participates; unrelated offers cannot contribute revenue or losses.
    target=[a for a in ads if destination(metas[str(a['ad_id'])].get('creative') or {})==link]
    attributed=[aid for aid,t in tracker.items() if int(t.get('conversions') or 0)>0]
    if any(aid in metas and not destination(metas[aid].get('creative') or {}) for aid in attributed):
        raise WinnerError('Не удалось проверить адрес всех объявлений выбранной кампании')
    ranked=group_creatives(target,metas,tracker)
    winners=select_winners(ranked,intent)
    pinned=_select_policy(row,campaign,cab)
    rule=rule_presets.version_for(row['user_id'],pinned['version_id'],assign=True)[0]['config']
    names=launches.creative_names_by_campaign();jobs=[]
    campaign_labels={r['campaign_id']:r['name'] for r in db.q('SELECT campaign_id,name FROM fb_campaigns WHERE account=? AND ad_account=?',(account,ad_account))}
    group_names=await keitaro.group_names();buyer=re.sub('[^a-z0-9_]','',group_names.get(campaign['group_id'],'').lower())
    for n,g in enumerate(winners,1):
        src=copy.deepcopy(metas[g['ads'][0]['ad_id']]);aset=src.get('adset') or {};cr=src.get('creative') or {}
        expected_geo=set(launcher.campaign_geo(campaign)['codes'])
        actual_geo=set((aset.get('targeting') or {}).get('geo_locations',{}).get('countries') or [])
        if not expected_geo or actual_geo!=expected_geo:raise WinnerError('Гео исходного объявления не совпадает с выбранной кампанией Keitaro; настройки не заменены')
        if src['campaign'].get('objective')!='OUTCOME_LEADS':raise WinnerError('Для этого запуска нужен источник с целью Leads')
        if not cr.get('effective_object_story_id') or not destination(cr):raise WinnerError('Оригинальная публикация недоступна')
        pixel=str((aset.get('promoted_object') or {}).get('pixel_id') or '')
        if not pixel.isdigit():raise WinnerError('Пиксель источника не подтверждён')
        budget=intent['budget'] if intent.get('budget') is not None else _number(aset.get('daily_budget'))/100
        if intent.get('budget') is not None and intent.get('budget_scope')!='adset':
            budget=float((Decimal(str(budget))/3).quantize(Decimal('0.01'),rounding=ROUND_DOWN))
        if not budget or not rule['thresholds']['budget_min']<=budget<=rule['thresholds']['budget_max']:
            raise NeedInput('Укажите дневной бюджет одного адсета в пределах выбранных правил',['Бюджет'],{'budget_range':[rule['thresholds']['budget_min'],rule['thresholds']['budget_max']]})
        filename=names.get(src['campaign']['id'])
        if not filename:
            filename=next((names[metas[a['ad_id']]['campaign']['id']] for a in g['ads'] if metas[a['ad_id']]['campaign']['id'] in names),None)
        label=campaign_labels.get(src['campaign']['id']) or ''
        filename=filename or (label.split(' · ',1)[-1] if ' · ' in label else '') or str(cr.get('name') or src.get('name') or g['media_key'])
        filename=launches.creative_filename(filename)
        tags=launcher.build_url_params(campaign,buyer,pixel)
        if tags['dropped']:raise WinnerError('Полная ссылка трекера не помещается в лимит Meta')
        marker=hashlib.sha256((row['id']+':'+str(n)).encode()).hexdigest()[:12]
        query=launches.creative_spec({'url_tags':tags['query']+'&ktl='+marker},filename)['url_tags']
        story=cr.get('object_story_spec') or {};raw=(story.get('link_data') or {}).get('link') or ((story.get('video_data') or {}).get('call_to_action') or {}).get('value',{}).get('link') or cr.get('_resolved_destination')
        if urlsplit(raw).query or urlsplit(raw).fragment:raise WinnerError('В исходной публикации есть собственные параметры ссылки. Нужна отдельная публикация с текущим адресом трекера')
        jobs.append({'n':n,'source':src,'media_key':g['media_key'],'filename':filename,'profit':g['profit'],'leads':g['leads'],'sales':g['sales'],
                     'budget':budget,'pixel':pixel,'url_tags':query,'marker':marker})
    guarded=bool(intent['due_utc']) and (rule['thresholds'].get('profit_hold_enabled') or any(
        ((rule_presets.effective(j['source']['campaign']['id']) or {}).get('config') or {}).get('thresholds',{}).get('profit_hold_enabled') for j in jobs))
    return {'account':account,'ad_account':ad_account,'cabinet_owner':int(cab['user_id']),'link':link,'guarded':guarded,
            'structure':'1-3-1','adsets_per_campaign':3,
            'campaign_name':campaign['name'],'period':{'from':str(first),'to':str(last)},'rule_policy':pinned,
            'due_utc':intent['due_utc'],'due_samara':intent['due_samara'],'budget_total':round(sum(j['budget']*3 for j in jobs),2),
            'meta_account':meta_account,'jobs':jobs}

async def _post(row,graph,key,path,**params):
    bridge_state=await bridge.state()
    fence=await bridge.call('GET','/granted')
    if bridge_state.get('ok') is not True or bridge_state.get('dry_run') is not False:
        raise WinnerError('FBTool-мост не готов или работает в режиме проверки; реклама не отправлена')
    if row['state']['plan']['account'] not in {str(a) for a in (fence.get('fence') or [])}:
        raise WinnerError('Разрешение FBTool на профиль отозвано')
    await _authorized(row,row['state']['plan'])
    with db._lock:
        connection=db.conn();connection.execute('BEGIN IMMEDIATE')
        try:
            rec=connection.execute('SELECT * FROM ai_winner_receipts WHERE job_id=? AND op=?',(row['id'],key)).fetchone()
            if not rec:connection.execute('INSERT INTO ai_winner_receipts(job_id,op,status,created_at) VALUES (?,?,?,?)',(row['id'],key,'pending',db.now()))
            connection.execute('COMMIT')
        except BaseException:connection.execute('ROLLBACK');raise
    if rec:
        if rec['status']=='done':return db.jload(rec['response'],{})
        raise meta_graph.GraphError('Предыдущий запрос требует сверки; повтор не отправлен',ambiguous=True)
    try:response=await graph.call(path,method='POST',**params)
    except meta_graph.GraphError as e:
        db.exe('UPDATE ai_winner_receipts SET status=?,response=? WHERE job_id=? AND op=?',
               ('pending' if e.ambiguous else 'rejected',db.jdump(e.error),row['id'],key));raise
    creating=path.rsplit('/',1)[-1] in ('campaigns','adsets','ads','adcreatives')
    if creating and not re.fullmatch(r'\d+',str(response.get('id') or '')) or not creating and response.get('success') is not True:
        raise meta_graph.GraphError('Meta не подтвердила результат записи; нужна сверка',ambiguous=True)
    db.exe('UPDATE ai_winner_receipts SET status=?,response=? WHERE job_id=? AND op=?',('done',db.jdump(response),row['id'],key))
    return response

def verify_proof(p,job,result,plan,enabled):
    if str(p.get('account_id'))!=plan['ad_account'] or p['id']!=result['ad_id']:raise WinnerError('Meta вернула другой объект рекламы')
    s=p['adset'];cr=p['creative'];source=job['source'];expected=source['adset']
    assert p['campaign']['id']==result['campaign_id'] and s['id']==result['adset_id']
    assert int(s['daily_budget'])==round(job['budget']*100)
    assert s['promoted_object']['pixel_id']==job['pixel']
    assert cr['id']==result['creative_id'] and cr.get('effective_object_story_id')==source['creative']['effective_object_story_id']
    assert media_key(cr)==job['media_key'] and parse_qs(cr['url_tags'])==parse_qs(job['url_tags'])
    if cr.get('object_story_spec'):assert destination(cr)==plan['link']
    if plan['due_utc']:assert datetime.fromisoformat(s['start_time']).astimezone(timezone.utc)==datetime.fromisoformat(plan['due_utc'])
    assert s.get('bid_strategy')==expected.get('bid_strategy')
    if expected.get('bid_amount'):assert int(s['bid_amount'])==int(expected['bid_amount'])
    target=s['targeting'];original=expected['targeting']
    for field in ('age_min','age_max','genders','publisher_platforms','facebook_positions','instagram_positions','audience_network_positions'):
        if field in original:assert target.get(field)==original[field]
    assert target.get('geo_locations',{}).get('countries')==original.get('geo_locations',{}).get('countries')
    expected_status='ACTIVE' if enabled else 'PAUSED'
    assert p['status']==s['status']==expected_status
    assert p['campaign']['status']==('PAUSED' if enabled=='guarded' else expected_status)

async def execute(row):
    if providers.bulka_external_id(str((row.get('state',{}).get('plan') or {}).get('account') or '')):
        raise WinnerError("Источник плана теперь в Булке. Требуется повторно подтвердить пост и медиа исторического победителя.")
    if row['state']['plan'].get('structure')=='1-3-1':return await _execute_131(row)
    return await _execute_legacy(row)

async def _execute_legacy(row):
    plan=row['state']['plan'];await _authorized(row,plan)
    async with meta_graph.profile(plan['account']) as graph:
        account=await graph.call('act_'+plan['ad_account'],fields='account_status,currency')
        if account.get('account_status')!=1 or account.get('currency')!='USD':raise WinnerError('Кабинет или валюта Meta изменились')
        await _check_post_sources(graph,plan)
        results=row['state'].setdefault('results',[])
        for job in plan['jobs']:
            n=job['n'];source=job['source'];srcset=source['adset'];key=str(n)
            result=next((r for r in results if r['n']==n),None)
            if not result:
                result={'n':n,'filename':job['filename'],'budget':job['budget'],'status':'preparing'};results.append(result);_save(row)
            name=f"AI KT{row['state']['intent']['campaign_id']} | {row['id'][:6]} | {n} | {job['filename']}"[:160]
            async def create(kind,params):
                field={'campaigns':'campaign_id','adsets':'adset_id','adcreatives':'creative_id','ads':'ad_id'}[kind]
                r=await _post(row,graph,key+':'+kind,'act_'+plan['ad_account']+'/'+kind,**params)
                result[field]=str(r['id']);_save(row);return result[field]
            if not result.get('campaign_id'):
                await create('campaigns',{'name':name,'objective':source['campaign']['objective'],'buying_type':'AUCTION',
                    'special_ad_categories':source['campaign'].get('special_ad_categories') or [],'status':'PAUSED',
                    'is_adset_budget_sharing_enabled':False})
            if not result.get('adset_id'):
                target=copy.deepcopy(srcset['targeting'])
                for readonly in ('targeting_optimization','targeting_relaxation_types'):target.pop(readonly,None)
                params={'name':job['filename'],'campaign_id':result['campaign_id'],'daily_budget':str(round(job['budget']*100)),
                    'status':'PAUSED','billing_event':srcset.get('billing_event') or 'IMPRESSIONS',
                    'optimization_goal':srcset.get('optimization_goal') or 'OFFSITE_CONVERSIONS','targeting':target,
                    'promoted_object':{k:v for k,v in srcset['promoted_object'].items() if k in ('pixel_id','custom_event_type','custom_conversion_id')},
                    'bid_strategy':srcset.get('bid_strategy') or 'LOWEST_COST_WITHOUT_CAP'}
                if srcset.get('bid_amount'):params['bid_amount']=srcset['bid_amount']
                if srcset.get('attribution_spec'):params['attribution_spec']=srcset['attribution_spec']
                if plan['due_utc']:params['start_time']=str(int(datetime.fromisoformat(plan['due_utc']).timestamp()))
                await create('adsets',params)
            if not result.get('creative_id'):
                await create('adcreatives',{'name':name,'object_story_id':source['creative']['effective_object_story_id'],'url_tags':job['url_tags']})
            if not result.get('ad_id'):
                await create('ads',{'name':job['filename'],'adset_id':result['adset_id'],'creative':{'creative_id':result['creative_id']},'status':'PAUSED'})
            if result['status']!='scheduled':
                await _check_post_sources(graph,{'link':plan['link'],'jobs':[job]})
                proof=await graph.call(result['ad_id'],fields=PROOF_FIELDS)
                # A recovered job may already have enabled its children behind a paused parent.
                pending=any(db.one('SELECT status FROM ai_winner_receipts WHERE job_id=? AND op=?',(row['id'],key+':activate:'+kind)) for kind in ('ad','adset','campaign'))
                if not pending:verify_proof(proof,job,result,plan,False)
                else:
                    normalized=copy.deepcopy(proof);normalized['status']=normalized['campaign']['status']=normalized['adset']['status']='PAUSED'
                    verify_proof(normalized,job,result,plan,False)
                A.manage(result['campaign_id'],plan['account'],plan['ad_account'],name,row['state']['intent']['campaign_id'],row['user_id'],managed=False)
                rule_presets.attach_launch_policy(row['user_id'],result['campaign_id'],plan['rule_policy'])
                # The pinned scaling policy governs later daily copies; a new
                # wave is not a user's permanent opt-out of duplication.
                A._state(result['adset_id'],{'account':plan['account'],'ad_account_id':plan['ad_account'],'campaign_id':result['campaign_id'],'adset_name':job['filename']},{},A._iso(A._now_msk()))
                cached=copy.deepcopy(proof);cached['creative']['url_tags']='?'+cached['creative']['url_tags'].lstrip('?')
                fbtool._store_stats(plan['account'],{'data':[{'account_id':plan['ad_account'],'name':plan['meta_account'].get('name'),
                    'currency':account['currency'],'ads':{'data':[cached]}}]})
                A.manage(result['campaign_id'],plan['account'],plan['ad_account'],name,row['state']['intent']['campaign_id'],row['user_id'],managed=True)
                if policy.mode(result['campaign_id'],'stop_no_results')!='auto' or policy.mode(result['campaign_id'],'stop_cpl')!='auto':
                    raise WinnerError('Выбранные правила не включают автоматическую остановку. Кампания сохранена на паузе')
                if plan.get('guarded'):
                    due=A._iso(datetime.fromisoformat(plan['due_utc']).astimezone(ZoneInfo('Europe/Moscow')).replace(tzinfo=None))
                    db.exe('UPDATE fb_adsets SET copy_source_id=?,launch_at=? WHERE adset_id=?',(srcset['id'],due,result['adset_id']))
                    if row.get('_release_due'):await _fresh_source_guard(row,graph,job)
                for kind,oid in [('ad',result['ad_id']),('adset',result['adset_id']),('campaign',result['campaign_id'])]:
                    if kind=='campaign' and plan.get('guarded') and not row.get('_release_due'):continue
                    if kind=='campaign':await _check_post_sources(graph,{'link':plan['link'],'jobs':[job]})
                    await _post(row,graph,key+':activate:'+kind,oid,status='ACTIVE')
                guarded=plan.get('guarded') and not row.get('_release_due')
                proof=await graph.call(result['ad_id'],fields=PROOF_FIELDS);verify_proof(proof,job,result,plan,'guarded' if guarded else True)
                result.update(status='guarded' if guarded else 'scheduled',effective_status=proof.get('effective_status'));_save(row)
                if not guarded:db.exe('UPDATE fb_adsets SET launch_at=NULL WHERE adset_id=?',(result['adset_id'],))
                db.audit(row['user_id'],'ai_winner_campaign_scheduled',{'job_id':row['id'],'campaign_id':result['campaign_id'],'due_utc':plan['due_utc']})
            else:
                proof=await graph.call(result['ad_id'],fields=PROOF_FIELDS);verify_proof(proof,job,result,plan,True)
        A._remember_parents({r['campaign_id']:{'status':'PAUSED' if r['status']=='guarded' else 'ACTIVE'} for r in results})

async def _execute_131(row):
    """Build the entire protected 1-3-1 tree before enabling its parent.

    The explicit plan marker is immutable: old persisted 1-1-1 jobs never enter
    this path. Each creation has a slot-specific durable receipt, including
    ambiguous responses, so recovery cannot manufacture a fourth adset.
    """
    plan=row['state']['plan']
    if plan.get('adsets_per_campaign')!=3:raise WinnerError('Некорректная структура плана запуска')
    await _authorized(row,plan)
    async with meta_graph.profile(plan['account']) as graph:
        account=await graph.call('act_'+plan['ad_account'],fields='account_status,currency')
        if account.get('account_status')!=1 or account.get('currency')!='USD':raise WinnerError('Кабинет или валюта Meta изменились')
        await _check_post_sources(graph,plan)
        results=row['state'].setdefault('results',[])
        for job in plan['jobs']:
            key=str(job['n']);source=job['source'];srcset=source['adset']
            result=next((r for r in results if r['n']==job['n']),None)
            if result is None:
                result={'n':job['n'],'filename':job['filename'],'budget':job['budget'],'status':'preparing','adsets':[]}
                results.append(result);_save(row)
            children=result.setdefault('adsets',[])
            if len(children)>3 or len({c['slot'] for c in children})!=len(children) or any(c['slot'] not in (1,2,3) for c in children):
                raise WinnerError('Сохранённая структура адсетов не совпадает с планом')
            name=f"AI KT{row['state']['intent']['campaign_id']} | {row['id'][:6]} | {job['n']} | {job['filename']}"[:160]
            async def create(target,field,op,kind,params):
                response=await _post(row,graph,key+':'+op,'act_'+plan['ad_account']+'/'+kind,**params)
                target[field]=str(response['id']);_save(row)
            if not result.get('campaign_id'):
                await create(result,'campaign_id','campaigns','campaigns',{'name':name,'objective':source['campaign']['objective'],
                    'buying_type':'AUCTION','special_ad_categories':source['campaign'].get('special_ad_categories') or [],
                    'status':'PAUSED','is_adset_budget_sharing_enabled':False})
            if not result.get('creative_id'):
                await create(result,'creative_id','adcreatives','adcreatives',{'name':name,
                    'object_story_id':source['creative']['effective_object_story_id'],'url_tags':job['url_tags']})
            for slot in (1,2,3):
                child=next((c for c in children if c['slot']==slot),None)
                if child is None:
                    child={'slot':slot,'budget':job['budget'],'status':'preparing'};children.append(child);_save(row)
                child.update(campaign_id=result['campaign_id'],creative_id=result['creative_id'])
                if not child.get('adset_id'):
                    target=copy.deepcopy(srcset['targeting'])
                    for readonly in ('targeting_optimization','targeting_relaxation_types'):target.pop(readonly,None)
                    params={'name':f"{job['filename']} | {slot}",'campaign_id':result['campaign_id'],
                        'daily_budget':str(round(job['budget']*100)),'status':'PAUSED',
                        'billing_event':srcset.get('billing_event') or 'IMPRESSIONS',
                        'optimization_goal':srcset.get('optimization_goal') or 'OFFSITE_CONVERSIONS','targeting':target,
                        'promoted_object':{k:v for k,v in srcset['promoted_object'].items() if k in ('pixel_id','custom_event_type','custom_conversion_id')},
                        'bid_strategy':srcset.get('bid_strategy') or 'LOWEST_COST_WITHOUT_CAP'}
                    if srcset.get('bid_amount'):params['bid_amount']=srcset['bid_amount']
                    if srcset.get('attribution_spec'):params['attribution_spec']=srcset['attribution_spec']
                    if plan['due_utc']:params['start_time']=str(int(datetime.fromisoformat(plan['due_utc']).timestamp()))
                    await create(child,'adset_id',f'slot:{slot}:adsets','adsets',params)
                if not child.get('ad_id'):
                    await create(child,'ad_id',f'slot:{slot}:ads','ads',{'name':job['filename'],'adset_id':child['adset_id'],
                        'creative':{'creative_id':result['creative_id']},'status':'PAUSED'})
                if slot==1:result.update(adset_id=child['adset_id'],ad_id=child['ad_id'])
                _save(row)
            if result['status']=='scheduled':
                for child in children:
                    proof=await graph.call(child['ad_id'],fields=PROOF_FIELDS);verify_proof(proof,job,child,plan,True)
                continue
            await _check_post_sources(graph,{'link':plan['link'],'jobs':[job]})
            proofs=[]
            for child in children:
                proof=await graph.call(child['ad_id'],fields=PROOF_FIELDS)
                pending=any(db.one('SELECT status FROM ai_winner_receipts WHERE job_id=? AND op=?',
                    (row['id'],key+':'+op)) for op in (f"slot:{child['slot']}:activate:ad",f"slot:{child['slot']}:activate:adset",'activate:campaign'))
                if pending:
                    normalized=copy.deepcopy(proof);normalized['status']=normalized['campaign']['status']=normalized['adset']['status']='PAUSED'
                    verify_proof(normalized,job,child,plan,False)
                else:verify_proof(proof,job,child,plan,False)
                proofs.append(proof)
            A.manage(result['campaign_id'],plan['account'],plan['ad_account'],name,row['state']['intent']['campaign_id'],row['user_id'],managed=False)
            rule_presets.attach_launch_policy(row['user_id'],result['campaign_id'],plan['rule_policy'])
            # Preserve the assigned scaling policy and any explicit user switch.
            for child,proof in zip(children,proofs):
                A._state(child['adset_id'],{'account':plan['account'],'ad_account_id':plan['ad_account'],
                    'campaign_id':result['campaign_id'],'adset_name':f"{job['filename']} | {child['slot']}"},{},A._iso(A._now_msk()))
                cached=copy.deepcopy(proof);cached['creative']['url_tags']='?'+cached['creative']['url_tags'].lstrip('?')
                fbtool._store_stats(plan['account'],{'data':[{'account_id':plan['ad_account'],'name':plan['meta_account'].get('name'),
                    'currency':account['currency'],'ads':{'data':[cached]}}]})
            A.manage(result['campaign_id'],plan['account'],plan['ad_account'],name,row['state']['intent']['campaign_id'],row['user_id'],managed=True)
            if policy.mode(result['campaign_id'],'stop_no_results')!='auto' or policy.mode(result['campaign_id'],'stop_cpl')!='auto':
                raise WinnerError('Выбранные правила не включают автоматическую остановку. Кампания сохранена на паузе')
            if plan.get('guarded'):
                due=A._iso(datetime.fromisoformat(plan['due_utc']).astimezone(ZoneInfo('Europe/Moscow')).replace(tzinfo=None))
                for child in children:db.exe('UPDATE fb_adsets SET copy_source_id=?,launch_at=? WHERE adset_id=?',(srcset['id'],due,child['adset_id']))
                if row.get('_release_due'):await _fresh_source_guard(row,graph,job)
            for child in children:
                for kind,oid in [('ad',child['ad_id']),('adset',child['adset_id'])]:
                    await _post(row,graph,key+f":slot:{child['slot']}:activate:"+kind,oid,status='ACTIVE')
            # Re-read every child, budget and tracking tag immediately before the
            # parent can spend. The parent remains paused through all 3 proofs.
            for child in children:
                proof=await graph.call(child['ad_id'],fields=PROOF_FIELDS)
                pending=db.one('SELECT status FROM ai_winner_receipts WHERE job_id=? AND op=?',(row['id'],key+':activate:campaign'))
                verify_proof(proof,job,child,plan,True if pending else 'guarded')
            guarded=bool(plan.get('guarded') and not row.get('_release_due'))
            if not guarded:
                await _check_post_sources(graph,{'link':plan['link'],'jobs':[job]})
                await _post(row,graph,key+':activate:campaign',result['campaign_id'],status='ACTIVE')
            for child in children:
                proof=await graph.call(child['ad_id'],fields=PROOF_FIELDS);verify_proof(proof,job,child,plan,'guarded' if guarded else True)
                child.update(status='guarded' if guarded else 'scheduled',effective_status=proof.get('effective_status'))
                if not guarded:db.exe('UPDATE fb_adsets SET launch_at=NULL WHERE adset_id=?',(child['adset_id'],))
            result['status']='guarded' if guarded else 'scheduled';_save(row)
            db.audit(row['user_id'],'ai_winner_campaign_scheduled',{'job_id':row['id'],'campaign_id':result['campaign_id'],
                'due_utc':plan['due_utc'],'structure':'1-3-1','adset_count':3})
        A._remember_parents({r['campaign_id']:{'status':'PAUSED' if r['status']=='guarded' else 'ACTIVE'} for r in results})

async def _fresh_source_guard(row,graph,job):
    plan=row['state']['plan'];source=job['source']['adset']
    data=await graph.call(source['id']+'/insights',date_preset='maximum',level='ad',fields='ad_id,spend',limit=500)
    ads=data.get('data')
    if not isinstance(ads,list) or not ads:raise WinnerError('Свежие данные источника недоступны; отложенный запуск сохранён на паузе')
    created=await graph.call(source['id'],fields='created_time')
    start=datetime.fromisoformat(created['created_time']).replace(tzinfo=None)+timedelta(days=1)
    tracker=await A._tracker([{'keitaro_campaign_id':row['state']['intent']['campaign_id']}],[a['ad_id'] for a in ads],start,strict=True)
    leads=sum(int(t.get('conversions') or 0) for t in tracker.values());income=sum(_number(t.get('sale_revenue')) for t in tracker.values())
    spend=sum(_number(a.get('spend')) for a in ads)
    cfg=(rule_presets.effective(job['source']['campaign']['id']) or {}).get('config')
    if not cfg or not cfg['thresholds'].get('profit_hold_enabled'):
        cfg=rule_presets.version_for(row['user_id'],plan['rule_policy']['version_id'],assign=True)[0]['config']
    if leads>=cfg['thresholds']['profit_hold_min_leads'] and (spend<=0 or income<=spend):
        raise WinnerError('Источник не подтвердил положительный ROI; запланированная кампания оставлена на паузе')

async def _continue(ctx,args):
    row=_get(str(args['job_id']))
    if row['user_id']!=ctx.scope.user_id or row['conv_id']!=ctx.conv_id or row['status']!='needs_input':
        raise WinnerError('Нет ожидающего уточнения в этом диалоге',404)
    try:low=winner_intent.safe_reply(ctx.request_text)
    except winner_intent.WinnerIntentError as error:raise WinnerError(str(error)) from None
    missing=row['state'].get('missing') or [];changed=False
    if 'Состав запуска' in missing:
        choices=row['state'].get('choices',{}).get('creative_counts',[])
        repeats=bool(re.search(r'\bс\s+повторами\b|\bразрешаю\s+повторы\b',low))
        unique=bool(re.search(r'\bбез\s+повторов\b',low))
        option=next((c for c in choices if c['id']==('repeated' if repeats and not unique else 'unique' if unique and not repeats else '')),None)
        if not option:raise WinnerError('Уточните состав: с повторами прибыльных креативов или без повторов')
        requested=re.search(r'\b(\d+)\s*(?:кампани|компани)\w*',low)
        if requested and int(requested[1])!=int(option['count']):raise WinnerError('Количество отличается от выбранного варианта')
        row['state']['intent']['count']=int(option['count'])
        row['state']['intent']['allow_repeated_creatives']=repeats
        changed=True
    if 'Бюджет' in missing:
        try:budget=winner_intent.parse_budget_reply(ctx.request_text,row['state']['intent']['count'],default_scope='adset')
        except winner_intent.WinnerIntentError as error:raise WinnerError(str(error)) from None
        row['state']['intent'].pop('budget_total',None)
        row['state']['intent'].update(budget);changed=True
    for field,key,target in [('Кабинет','cabinets','ad_account'),('Правила','rules','rule_version_id')]:
        if field not in missing:continue
        options=row['state'].get('choices',{}).get(key,[])
        matched=[o for o in options if str(o['id']) in low or (o.get('name') and o['name'].lower() in low)]
        ordinal=re.fullmatch(r'\s*(\d{1,2})\s*',low)
        if not matched and ordinal and 1<=int(ordinal[1])<=len(options):matched=[options[int(ordinal[1])-1]]
        if len(matched)==1:
            if target=='ad_account':row['state']['intent'][target]=matched[0]['id']
            else:row['state'][target]=matched[0]['id']
            changed=True
    if not changed:raise WinnerError('Уточнение не распознано. Выберите один из вариантов задания')
    row['state'].setdefault('clarifications',[]).append({'id':ctx.request_id,'sha':hashlib.sha256(ctx.request_text.encode()).hexdigest()})
    row['state'].pop('plan',None);row['state'].pop('missing',None);row['state'].pop('choices',None)
    _save(row,'queued');start(row['id']);return public(ctx.scope.user_id,row['id'])

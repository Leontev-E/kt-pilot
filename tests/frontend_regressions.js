/* Deterministic frontend regressions. Runs the real app source with mocked I/O;
 * the small DOM fixture covers async state, not browser layout or native Telegram.
 * Run: node --test tests/frontend_regressions.js
 */
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const {test} = require('node:test');
const root = path.resolve(__dirname, '..');
const source = fs.readFileSync(path.join(root, 'web/assets/app.js'), 'utf8');
const index = fs.readFileSync(path.join(root, 'web/index.html'), 'utf8');
const ruleSourcePath = path.join(root, 'web/assets/rule-presets.js');
const autoruleSourcePath = path.join(root, 'web/assets/autorules.js');
const bulkaSourcePath = path.join(root, 'web/assets/bulka.js');
const instrumented = source.replace('  boot();', `
  globalThis.T = {SCREENS, offersEditor, actionCard, actionSheet, sheet, confirmBox, Jobs, L, startRoute, render,
    get handlers(){return handlers}, setMe(v){ME=v}, setCurrent(v){current=v},
    get current(){return current}, setMeta(v){META=v}};`);

function environment({saved = [], telegram} = {}) {
  const nodes = new Map(), events = {}, timers = new Map(); let timerId = 0, c;
  const decode = s => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');
  class Element {
    constructor(key) {
      this.key=key; this.children=new Map(); this._html=''; this.textContent='';
      this.value=''; this.disabled=false; this.hidden=false; this.inert=false;
      this.dataset={}; this.style={setProperty(){}}; this.attrs={}; this.listeners={};
      this.offsetHeight=60; this.scrollHeight=44; this.isConnected=true;
      this.classList={toggle(){}, add(){}, remove(){}, contains(){return false;}};
    }
    set innerHTML(v){this._html=v; this.children=new Map();}
    get innerHTML(){return this._html;}
    insertAdjacentHTML(where,html){this._html=where==='afterbegin'?html+this._html:this._html+html;}
    append(...nodes){for(const n of nodes){if(typeof n==='string'){this._html+=n;}else if(n){const tag=n.tagName||'span';const cls=n.className?` class="${n.className}"`:'';this._html+=`<${tag}${cls}>${n._html||n.textContent||''}</${tag}>`;}}}
    querySelector(s){
      if(!this.children.has(s)) {
        const child=new Element(this.key+' '+s);
        if(s.startsWith('#')) {
          const tag=this._html.match(new RegExp('<[^>]+id="'+s.slice(1)+'"[^>]*>'));
          const value=tag && tag[0].match(/\bvalue="([^"]*)"/);
          if(value)child.value=decode(value[1]);
        }
        this.children.set(s,child);
      }
      return this.children.get(s);
    }
    querySelectorAll(){return this.focusables || [];}
    setAttribute(k,v){this.attrs[k]=String(v);}
    getAttribute(k){return this.attrs[k] ?? null;}
    removeAttribute(k){delete this.attrs[k];}
    addEventListener(k,fn){this.listeners[k]=fn;}
    focus(){c.document.activeElement=this;}
    contains(el){return el===this || !!el?.key?.startsWith(this.key+' ');}
    closest(){return this;}
    getClientRects(){return [1];}
  }
  const node=s=>{if(!nodes.has(s))nodes.set(s,new Element(s)); return nodes.get(s);};
  const prefs=new Map(saved);
  const storage={getItem(k){return prefs.get(k)??null;},setItem(k,v){prefs.set(k,String(v));},removeItem(k){prefs.delete(k);}};
  c={console, URL, URLSearchParams, Map, Set, Intl, FormData, crypto,
    location:{search:'?dev=1',hash:'#home'}, history:{replaceState(a,b,u){c.location.hash=u;}},
    localStorage:storage,sessionStorage:storage,
    document:{querySelector:node, querySelectorAll(){return [];},activeElement:node('opener'),
      createElement(tag){const el=new Element(tag);el.tagName=tag;el.className='';return el;},
      currentScript:{src:'http://local/assets/app.js?v=23'},body:node('body'),documentElement:node('html')},
    window:{Telegram:telegram,addEventListener(k,fn){events[k]=fn;},scrollTo(){}},
    setTimeout(fn){const id=++timerId;timers.set(id,fn);return id;},clearTimeout(id){timers.delete(id);},
    fetch(u){throw new Error('Unexpected request: '+u);}};
  node('#sheet').hidden=true;node('#toast').hidden=true;
  vm.createContext(c);
  if(fs.existsSync(ruleSourcePath))vm.runInContext(fs.readFileSync(ruleSourcePath,'utf8'),c,{filename:'web/assets/rule-presets.js'});
  if(fs.existsSync(autoruleSourcePath))vm.runInContext(fs.readFileSync(autoruleSourcePath,'utf8'),c,{filename:'web/assets/autorules.js'});
  if(fs.existsSync(bulkaSourcePath))vm.runInContext(fs.readFileSync(bulkaSourcePath,'utf8'),c,{filename:'web/assets/bulka.js'});
  vm.runInContext(instrumented,c,{filename:'web/assets/app.js'});
  c.T.setMe({can:{write:true,owner:true,approve:true},write_enabled:true,fb:true});
  return {c,T:c.T,node,prefs,events,
    mount(h){node('#view').innerHTML=h;return true;},
    runLastTimer(){const [id,fn]=[...timers].at(-1);timers.delete(id);fn();}};
}
const tick=()=>new Promise(r=>setImmediate(r));

test('Bulka status cards separate the delivery receipt and never offer an unproven reversal', () => {
  const e=environment();
  const base={id:'a123',kind:'fb_status',provider:'bulka',title:'Включить объявление',status:'applied',
    status_label:'применено',can_confirm:true,can_rollback:false,rollback_reason:'Автооткат недоступен.',
    lines:['Переключатель · включён (ACTIVE)','Фактический статус · кампания на паузе (CAMPAIGN_PAUSED)','Задание Булки · job_safe']};
  const card=e.T.actionCard(base);
  assert.match(card,/CAMPAIGN_PAUSED/); assert.match(card,/включён \(ACTIVE\)/);
  assert.match(card,/job_safe/); assert.doesNotMatch(card,/data-act="a_undo"/);
  const pending={...base,status:'pending',rollback_of:'original',can_apply:false};
  assert.doesNotMatch(e.T.actionCard(pending),/data-act="a_apply"/);
  e.T.actionSheet(pending); assert.doesNotMatch(e.node('#sheet-body').innerHTML,/id="s-apply"/);
  const existing=e.T.actionCard({...base,has_rollback_receipt:true});
  assert.match(existing,/data-act="a_receipt"/); assert.doesNotMatch(existing,/data-act="a_undo"/);
  const unknown=e.T.actionCard({...base,status:'requires_verification',lines:[],
                               error:'Исход неизвестен, сверьте квитанцию. Задание job_unknown.'});
  assert.match(unknown,/Исход неизвестен, сверьте квитанцию/);assert.doesNotMatch(unknown,/повторить позже|не удался/i);
  const accepted=e.T.actionCard({...base,status:'accepted',status_label:'Принято Булкой',
    lines:['Булка приняла команду включения.','Фактический статус в этом ответе не измерялся.']});
  assert.match(accepted,/Принято Булкой/);assert.match(accepted,/не измерялся/);
  assert.doesNotMatch(accepted,/ACTIVE|CAMPAIGN_PAUSED|job_safe|data-act="a_undo"|data-act="a_apply"/);
});

test('AI winner attachments link to private job details and escape campaign labels', async()=>{
  const e=environment();e.T.setCurrent({name:'ai',arg:'history'});
  e.c.fetch=async()=>response({messages:[{role:'assistant',html:'Готово',winner_jobs:[
    {id:'own-job',status:'queued',campaign_name:'<img src=x onerror=bad>'},
    {id:'"><script>bad</script>',status:'queued',campaign_name:'Invalid'}]}]});
  await e.T.SCREENS.ai('history',e.mount,()=>true);
  const html=e.node('#chat').innerHTML;
  assert(html.includes('href="#winnerlaunch/own-job"'));
  assert(html.includes('&lt;img src=x onerror=bad&gt;'));
  assert(!html.includes('<img'));assert(!html.includes('<script>'));assert(!html.includes('Invalid'));
});

test('Telegram winner launch links resolve to the exact job or the private job list',()=>{
  const e=environment();
  assert.equal(e.T.startRoute('winnerlaunch_own-job'),'winnerlaunch/own-job');
  assert.equal(e.T.startRoute('winnerlaunch'),'winnerlaunch');
  assert.equal(e.T.startRoute('winnerlaunch_../../ai'),null);
});
const response=v=>({ok:true,json:async()=>v});
function deferred(){let resolve,reject;const promise=new Promise((r,j)=>{resolve=r;reject=j;});return {promise,resolve,reject};}
test('Wave 2: cabinet keyboard toggle leaves the picker and focused input intact',async()=>{
  const e=await launchEnvironment();
  const picker=e.node('#l-ads'), control=picker.querySelector('[data-change="adpick"]');
  assert.match(picker.innerHTML,/type="checkbox"[^>]*data-change="adpick"/);
  control.focus(); control.checked=false;
  e.T.handlers.adpick('a1',control);
  assert.equal(picker.querySelector('[data-change="adpick"]'),control);
  assert.equal(e.c.document.activeElement,control);
  assert.equal(e.T.L.ads.length,0);
});

test('Wave 2: bulk launch renders server-resolved slots, cycles and chunk count before confirmation',async()=>{
  const ads=Array.from({length:15},(_,i)=>({id:String(100+i),name:`Кабинет ${i+1}`,mine:true,usable:true}));
  const e=await launchEnvironment((u,o)=>{
    if(u.startsWith('/api/fb/ad-accounts?'))return response({ad_accounts:ads});
    if(u==='/api/fb/launch'){
      assert.equal(JSON.parse(o.body).ad_accounts.length,15);
      return response({plan_id:'PLAN',preset:'P1',total_campaigns:15,chunk_count:2,chunk_size:12,
        cyclic_reuse:true,cyclic_note:'Креативы повторяются по кругу',
        pairs:ads.map((a,i)=>({slot_index:i+1,ad_account_name:a.name,creative_filename:'first.png',estimated_daily_budget:null}))});
    }
  });
  assert.equal(typeof e.T.handlers.adall,'function');
  e.T.handlers.adall();await tick();
  const done=e.T.handlers.go();await tick();
  assert.match(e.node('#sheet-body').innerHTML,/Порций: 2, до 12 в каждой/);
  assert.match(e.node('#sheet-body').innerHTML,/Кабинет 15/);
  assert.match(e.node('#sheet-body').innerHTML,/Креативы повторяются по кругу/);
  assert.match(e.node('#sheet-body').innerHTML,/Не задан/);
  e.T.sheet.close(); await done;
});

test('Wave 2: autorules exposes OAuth source errors and unknown external identity',async()=>{
  const e=environment(); e.T.setMe({fb_launch:true});
  e.c.fetch=async u=>{
    assert.equal(u,'/api/fb/autorules/overview?refresh=false');
    return response({ok:false,read_only:true,profile_errors:[{account:'B',error:{code:'oauth',message:'Beta OAuth expired'}}],
      cabinets:[{account:'B',ad_account_id:'123',name:'Beta кабинет',identity_status:'unknown'}]});
  };
  assert.equal(typeof e.T.SCREENS.autorules,'function');
  await e.T.SCREENS.autorules('',e.mount,()=>true);
  assert.match(e.node('#view').innerHTML,/Beta OAuth expired/);
  assert.match(e.node('#view').innerHTML,/Внешние правила неизвестны/);
});
const launchMocks={
  '/api/fb/state':{can_launch:true,write_enabled:true},
  '/api/fb/accounts?all=1':{accounts:[{id:'A'},{id:'B'}]},
  '/api/fb/campaigns':{campaigns:[]},'/api/fb/batches':{batches:[]},
  '/api/fb/cabinets':{mine:[{account:'A'},{account:'B'}]},
  '/api/fb/presets':{presets:[{id:'P1',name:'Initial',geo:'UZ'}]},
  '/api/fb/rule-presets':{presets:[]},
};
const campaign=(id,link='https://current.test/')=>({campaign:{id,name:'Campaign '+id},geo:{codes:['UZ'],agree:true},link,url_params:'',preset:{id:'P1'},buyer:'buyer1'});
async function launchEnvironment(extraFetch, alive=()=>true, options) {
  const e=environment(options);
  if (options?.me) e.T.setMe(options.me);
  Object.assign(e.T.L,{account:'A',ads:['a1'],campaign:'101',mode:'spread',
    creatives:[{path:'first.png',name:'first.png'}],preset:'P1',adsets:3,budget:'10',
    page:'',cta:'LEARN_MORE',start:'now',buyer:'buyer1'});
  e.c.fetch=async(u,o)=>{
    if(extraFetch){const out=extraFetch(u,o);if(out!==undefined)return out;}
    if(launchMocks[u])return response(launchMocks[u]);
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:[]});
    if(u.startsWith('/api/fb/pages?'))return response({pages:[]});
    if(u.startsWith('/api/fb/campaign/'))return response(campaign(101));
    if(u.startsWith('/api/fb/ad-accounts?'))return response({ad_accounts:[{id:'a1',mine:true,usable:true}]});
    throw new Error('Unexpected request '+u);
  };
  await e.T.SCREENS.launch('',e.mount,alive);await tick();return e;
}

test('Wave 2: cabinet search by name and ID scopes select-all to visible ready rows',async()=>{
  const ads=[{id:'100',name:'Казань',usable:true},{id:'200',name:'Казань, запасной',usable:false},{id:'300',name:'Самара',usable:true}];
  const e=await launchEnvironment(u=>u.startsWith('/api/fb/ad-accounts?')?response({ad_accounts:ads.map(a=>({...a,mine:true}))}):undefined);
  e.T.handlers.adquery('КАЗАНЬ'); e.T.handlers.adfilter('issues'); e.T.handlers.adall();
  assert.equal(e.T.L.ads.length,0);
  assert.match(e.node('#l-ad-count').textContent,/Показано: 1 из 3/);
  e.T.handlers.adfilter('all');e.T.handlers.adall();
  assert.deepEqual([...e.T.L.ads],['100']);
  e.T.handlers.adquery('300');e.T.handlers.adfilter('ready');e.T.handlers.adall();
  assert.deepEqual([...e.T.L.ads],['100','300']);
  assert.match(e.node('#l-ad-count').textContent,/Выбрано: 2/);
  e.T.handlers.adreset();assert.equal(e.T.L.ads.length,0);assert.match(e.node('#l-ad-count').textContent,/Выбрано: 0/);
});

test('Wave 2: launch draft survives navigation and reload without leaking into a different user',async()=>{
  const key='ktp.launch.v2.%2F.7';
  const me={user:{id:7},fb_launch:true};
  const initial={account:'A',ads:['a1'],campaign:'101',creatives:[{id:'C1',path:'first.png',name:'first.png'}],mode:'pairs',pairs:[{ad_account_id:'a1',creative_id:'C1'}]};
  const mock=u=>u.startsWith('/api/fb/autorules/')?response({read_only:true}):undefined;
  const e=await launchEnvironment(mock,()=>true,{me,saved:[[key,JSON.stringify({draft:initial})]]});
  e.T.handlers.budget('22');e.T.handlers.adquery('a1');e.T.handlers.adfilter('ready');
  await e.T.SCREENS.autorules('',e.mount,()=>true);
  await e.T.SCREENS.launch('',e.mount,()=>true);await tick();
  assert.equal(e.T.L.budget,'22');assert.equal(e.T.L.pairs[0].creative_id,'C1');
  const next=await launchEnvironment(mock,()=>true,{me,saved:[...e.prefs]});
  assert.equal(next.T.L.campaign,'101');assert.equal(next.T.L.budget,'22');
  assert.equal(next.T.L.adQuery,'a1');assert.equal(next.T.L.adFilter,'ready');
  assert.equal(next.T.L.pairs[0].ad_account_id,'a1');
  const other=await launchEnvironment(mock,()=>true,{me:{...me,user:{id:8}},saved:[...e.prefs]});
  assert.equal(other.T.L.campaign,'');assert.equal(other.T.L.creatives.length,0);
});

test('Wave 2: after reload an uncertain confirmation is checked before any new POST',async()=>{
  const me={user:{id:7},fb_launch:true};
  const key='ktp.launch.v2.%2F.7';
  const draft={account:'A',ads:['a1'],campaign:'101',creatives:[{id:'C1',path:'first.png',name:'first.png'}],mode:'spread',pairs:[]};
  const fixture=[[key,JSON.stringify({draft})]];
  const e=await launchEnvironment((u,o)=>{
    if(u==='/api/fb/launch')return JSON.parse(o.body).preview?response({plan_id:'P',pairs:[{}]}):Promise.reject(new Error('Lost response'));
    if(u==='/api/fb/launch-plan/P')return Promise.reject(new Error('Network unavailable'));
  },()=>true,{me,saved:fixture});
  const run=e.T.handlers.go();await tick();e.node('#sheet-body').querySelector('#cb-yes').onclick();await run;
  assert.equal(JSON.parse(e.prefs.get(key)).pending.plan.plan_id,'P');
  const calls=[];
  const reload=await launchEnvironment((u,o)=>{
    if(!u.includes('/launch-plan/P')&&u!=='/api/fb/launch')return;
    calls.push([u,o.method]);
    return response({plan_id:'P',status:'running',batch:{id:'B'},chunks:[{id:'B'}]});
  },()=>true,{me,saved:[...e.prefs]});
  assert.equal(reload.node('#l-go').textContent,'Проверить прежний запуск');
  await reload.T.handlers.go();
  assert.deepEqual(calls,[['/api/fb/launch-plan/P','GET']]);assert.equal(reload.c.location.hash,'launchplan/P');
  assert(!reload.prefs.has(key));
});

test('Wave 2: explicit creative IDs are sent in preview and confirmed unchanged',async()=>{
  const calls=[];
  const e=await launchEnvironment((u,o)=>{
    if(u!='/api/fb/launch')return;
    calls.push(JSON.parse(o.body));
    return calls.length===1?response({plan_id:'P',pairs:[{ad_account_id:'a1',creative_id:'C2',creative_filename:'second.png'}]}):response({batch:{id:'B'}});
  });
  e.T.L.creatives=[{id:'C1',path:'first.png',name:'first.png'},{id:'C2',path:'second.png',name:'second.png'}];
  e.T.handlers.mode('pairs');e.T.handlers.pairremove({i:0});
  const run=e.T.handlers.go();await tick();
  assert.deepEqual(calls[0].pairs,[{ad_account_id:'a1',creative_id:'C2'}]);
  assert.equal(calls[0].creatives[1].id,'C2');
  assert.match(e.node('#sheet-body').innerHTML,/second.png/);
  e.node('#sheet-body').querySelector('#cb-yes').onclick();await run;
  assert.deepEqual(calls[1].pairs,calls[0].pairs);
  assert.equal(calls[1].plan_id,'P');assert.equal(e.T.L.creatives.length,0);
});

test('Wave 2: plan polls parent progress and never styles an unverified job as done',async()=>{
  const e=environment();let reads=0;
  e.c.fetch=async u=>{
    assert.equal(u,'/api/fb/launch-plan/P');reads++;
    const job={creative:'Один',status:'done',stage_status:reads===1?'creating':'requires_verification',verification_reason:'Нет подтверждения привязки',job_key:'private-key'};
    return response({plan_id:'P',status:reads===1?'running':'requires_verification',chunk_count:2,chunk_size:12,total_campaigns:15,
      chunks:[{status:'done',jobs:[job],total:12},{status:'queued',jobs:[],total:3}]});
  };
  const running=e.T.SCREENS.launchplan('P',e.mount,()=>true);await tick();
  assert.match(e.node('#view').innerHTML,/Создаётся/);
  e.runLastTimer();await running;
  const html=e.node('#progress-view').innerHTML;
  assert.match(html,/Порция 2/);assert.match(html,/pill warn flow-pill">Требует проверки/);
  assert.match(html,/<details[^>]*>.*Нет подтверждения привязки/s);
  assert.doesNotMatch(html,/class="job done"/);assert.equal(reads,2);
});

test('Wave 2: daily limits show fresh, stale, unknown and errors; settings are scoped to the exact POST',async()=>{
  const calls=[];
  const entries=[{freshness:'fresh',daily_spend_limit:'250',daily_spend_remaining:'180',currency:'USD'},
    {freshness:'stale',daily_spend_limit:'250',currency:'USD'},{freshness:'unknown',daily_spend_limit:null},{freshness:'error',source_error:'rate_limit'}];
  const e=await launchEnvironment((u,o)=>{
    if(u.startsWith('/api/fb/ad-accounts?'))return response({ad_accounts:entries.map((daily_limit,i)=>({id:`a${i+1}`,name:`Test ${i+1}`,mine:true,usable:true,daily_limit}))});
    if(u==='/api/fb/daily-limits')return response({ok:true,auto_from_fbtool:false,items:[],profiles:[]});
    if(u.startsWith('/api/fb/daily-limits/')){calls.push([u,o.method,JSON.parse(o.body)]);return response({ok:true,auto_from_fbtool:true,profiles:[]});}
  });
  const html=e.node('#l-ads').innerHTML;
  assert.match(html,/Лимит: \$250, ост. \$180/);assert.match(html,/Устарело: \$250/);
  assert.match(html,/Лимит неизвестен/);assert.match(html,/Ошибка лимита/);assert.doesNotMatch(html,/\$0|Лимит: 0/);
  assert.equal(e.node('#l-limit-auto').checked,false);
  await e.T.handlers.limitsauto('',{checked:true});await e.T.handlers.limitsrefresh();
  assert.equal(e.node('#l-limit-auto').checked,true);
  assert.deepEqual(calls,[['/api/fb/daily-limits/settings','POST',{auto_from_fbtool:true}],['/api/fb/daily-limits/refresh','POST',{account:'A'}]]);
});

test('Wave 2: autorules template detail and cross-profile dry run expose rules, targets and warnings without write operations',async()=>{
  const e=environment(),calls=[];e.T.setMe({fb_launch:true});
  const cabinets=[{account:'9',ad_account_id:'77',name:'Казань',account_name:'Альфа',identity_status:'confirmed'},
    {account:'8',ad_account_id:'77',name:'Самара',account_name:'Бета',identity_status:'unknown'}];
  e.c.fetch=async (u,o)=>{
    calls.push([u,o.method,o.headers['X-Dev-User'],o.body?JSON.parse(o.body):null]);
    if(u.includes('/overview?'))return response({ok:true,read_only:true,cabinets,templates:[{id:'42',name:'Порог CPL'}]});
    if(u.includes('/template/'))return response({ok:true,read_only:true,effective_rules:[{name:'Порог CPL',action:'PAUSE',scope:'ADSET',status:'ACTIVE',timezone:null,
      details:{conditions:[{field:'CPL',operator:'>',value:'10'}]}}],mappings:[]});
    if(u.endsWith('/preview'))return response({ok:true,read_only:true,target_cabinets:cabinets,effective_actions:[{name:'Порог CPL',action:'PAUSE'}],warnings:['Сверьте лимит.']});
    throw new Error('unexpected path');
  };
  await e.T.SCREENS.autorules('',e.mount,()=>true);
  assert.equal(e.node('#ar-preview').hidden,false,'Standalone primary button is visible');
  assert.equal(e.node('#ar-preview').disabled,true);
  e.T.handlers.artemplate({i:'0'});await tick();
  assert.match(e.node('#sheet-body').innerHTML,/Часовой пояс<\/dt><dd>Не указан/);
  assert.match(e.node('#sheet-body').innerHTML,/CPL &gt; 10/);e.T.sheet.close();
  e.T.handlers.arselect('rule:42');e.T.handlers.artarget('0',{checked:true});e.T.handlers.artarget('1',{checked:true});
  await e.T.handlers.arpreview();
  const html=e.node('#ar-result').innerHTML;
  assert.match(html,/Казань/);assert.match(html,/Самара/);assert.match(html,/Пауза/);assert.match(html,/Сверьте лимит/);
  assert.doesNotMatch(e.node('#view').innerHTML,/<button[^>]*>\s*(Применить|Привязать|Удалить|Сохранить)/);
  assert.deepEqual(calls.filter(([,method])=>method==='POST'),[['/api/fb/autorules/preview','POST','1',
    {action:'attach',type:'rule',rule:'42',targets:[{account:'9',ad_accounts:['77']},{account:'8',ad_accounts:['77']}]}]]);
});

test('Wave 2: group simulation uses only its group selector and avoids claiming success on refusal',async()=>{
  const e=environment(); e.T.setMe({fb_launch:true});
  e.c.fetch=async (u,o)=>{
    if(u.includes('/overview?'))return response({read_only:true,groups:[{id:'17',name:'Группа'}],cabinets:[{account:'8',ad_account_id:'77'}]});
    assert.equal(u,'/api/fb/autorules/preview');
    assert.deepEqual(JSON.parse(o.body),{action:'attach',type:'group',rule_group:'17',targets:[{account:'8',ad_accounts:['77']}]});
    return response({ok:false,read_only:true,warnings:['Источник отказал']});
  };
  await e.T.SCREENS.autorules('',e.mount,()=>true);
  e.T.handlers.arselect('group:17');e.T.handlers.artarget('0',{checked:true});await e.T.handlers.arpreview();
  assert.match(e.node('#ar-result').innerHTML,/FBTool не подтвердил предпросмотр.*Источник отказал/s);
  assert.doesNotMatch(e.node('#ar-result').innerHTML,/Предпросмотр готов/);
});

test('Wave 2: navigation marks the active page and a Telegram MainButton replaces, not duplicates, the browser CTA',async()=>{
  const params=[];const native={setParams(v){params.push(v);},onClick(){},offClick(){},hide(){}};
  const e=await launchEnvironment(undefined,()=>true,{telegram:{WebApp:{initData:'mock',MainButton:native}}});
  assert.equal(e.node('#l-go').hidden,true);assert.equal(params.at(-1).text,'Проверить и запустить');assert.equal(params.at(-1).is_active,true);
  const standalone=await launchEnvironment(undefined,()=>true,{telegram:{WebApp:{initData:'',MainButton:native}}});
  assert.equal(standalone.node('#l-go').hidden,false);
  const tabs=['launch','autopilot','autorules'].map(name=>{const a=e.node('nav-'+name);a.dataset.fbTab=name;return a;});
  e.c.document.querySelectorAll=(s)=>s==='#fb-nav a'?tabs:[];
  e.T.setMe({fb_launch:true});e.c.location.hash='#autorules';
  e.c.fetch=async()=>response({read_only:true});await e.T.render();
  assert.equal(e.node('#fb-nav').hidden,false);
  assert.equal(tabs[2].getAttribute('aria-current'),'page');assert.equal(tabs[0].getAttribute('aria-current'),null);
});

test('Wave 2: launch errors separate retry copy from diagnostics; new UI sources respect the copy rules',async()=>{
  const e=await launchEnvironment(u=>u==='/api/fb/launch'?{ok:false,status:409,json:async()=>({error:'RAW/451',conflicts:[{code:'NO_MAP',message:'RAW/452'}]})}:undefined);
  await e.T.handlers.go();
  const html=e.node('#l-error').innerHTML;
  assert.match(html,/Не удалось подготовить или отправить запуск.*Повторить/s);
  const [visible, details]=html.split('<details');
  assert.doesNotMatch(visible,/RAW|NO_MAP/);assert.match(details,/RAW\/451.*NO_MAP: RAW\/452/s);
  const launchSource=source.slice(source.indexOf('  const newLaunchDraft'),source.indexOf('  // ---------- Автопилот:'));
  assert.doesNotMatch(launchSource+index+fs.readFileSync(autoruleSourcePath,'utf8'),/\u2014|гость|\bstyle="/iu);
});

test('campaign-bound presets clear a cached foreign buyer and show the complete tracking link',async()=>{
  const e=await launchEnvironment(u=>{
    if(u==='/api/fb/presets')return response({presets:[
      {id:'P1',name:"US // Sam's Club Revshare [BUYER3]",geo:'US'},
      {id:'TEAM_A',name:"US // Sam's Club Revshare [TEAM_A]",geo:'US'}]});
    if(u.startsWith('/api/fb/campaign/'))return response({...campaign(101,'https://tracker.example.test/CVsRCjRz'),
      campaign:{id:101,name:"US // Sam's Club Revshare [TEAM_A]"},geo:{codes:['US'],agree:true},
      preset_ids:['TEAM_A'],preset:{id:'TEAM_A'},tracking_url:'https://tracker.example.test/CVsRCjRz?ad={{ad.id}}&creative_id={{ad.name}}&site={{site_source_name}}'});
  });
  assert.equal(e.T.L.preset,'');
  assert(e.node('#l-preset').innerHTML.includes('[TEAM_A]'));
  assert(!e.node('#l-preset').innerHTML.includes('[BUYER3]'));
  assert(e.node('#l-sum').innerHTML.includes('[TEAM_A]'));
  assert(e.node('#l-camp').innerHTML.includes('creative_id={{ad.name}}'));
  assert(e.node('#l-sum').innerHTML.includes('https://tracker.example.test/CVsRCjRz'));
});

test('changing Keitaro campaign clears a manual template even when both share the same geo',async()=>{
  const e=await launchEnvironment(u=>{
    if(u==='/api/fb/presets')return response({presets:[{id:'P1',name:'CloudVPN',geo:'US'},{id:'P2',name:'SmartWatch',geo:'US'}]});
    if(u.startsWith('/api/fb/campaign/202'))return response({...campaign(202),preset_ids:['P1','P2'],preset:{id:'P2'}});
  });
  e.T.handlers.preset('P1');
  e.T.handlers.camppick({id:'202'});await tick();
  assert.equal(e.T.L.preset,'');
  assert(e.node('#l-sum').innerHTML.includes('SmartWatch'));
  assert(!e.node('#l-sum').innerHTML.includes('CloudVPN'));
});

test('returning to campaign selection immediately clears the previous manual template',async()=>{
  const e=await launchEnvironment();e.T.handlers.preset('P1');
  e.T.handlers.campchange();assert.equal(e.T.L.preset,'');
});

test('actual launch uses exactly the previewed snapshot and plan_id, with form locked',async()=>{
  const pending=deferred(),calls=[];
  const e=await launchEnvironment((u,o)=>{
    if(u!='/api/fb/launch')return;
    calls.push(JSON.parse(o.body));
    return calls.length===1?pending.promise:response({batch:{id:'B'}});
  });
  const done=e.T.handlers.go();await tick();
  assert.equal(e.node('#l-form').disabled,true,'preview locks every form control');
  Object.assign(e.T.L,{campaign:'202',budget:'500',creatives:[{path:'second.png',name:'second.png'}],start:'tonight'});
  pending.resolve(response({plan_id:'PLAN',preset:'P1',pairs:[{}],structure:'1-3-1'}));await tick();
  assert.equal(e.node('#l-form').disabled,true,'confirmation keeps controls locked');
  assert(e.node('#sheet-body').innerHTML.includes('сразу'),'confirmation describes the snapshot');
  e.node('#sheet-body').querySelector('#cb-yes').onclick();await done;
  const actual={...calls[1]};delete actual.plan_id;delete actual.preview;
  const preview={...calls[0]};delete preview.preview;
  assert(!Object.hasOwn(calls[0],'rule_version_id'),'default selection omits the override so the server can resolve saved defaults');
  assert.deepEqual(actual,preview);assert.equal(calls[1].plan_id,'PLAN');
});

test('cancel by dismissing confirmation unlocks launch and sends no actual request',async()=>{
  const calls=[];
  const e=await launchEnvironment((u,o)=>{if(u==='/api/fb/launch'){calls.push(JSON.parse(o.body));return response({plan_id:'P',preset:'P1',pairs:[{}],structure:'1-3-1'});}});
  const done=e.T.handlers.go();await tick();e.T.sheet.close();
  await Promise.race([done,new Promise((_,reject)=>setTimeout(()=>reject(new Error('Dismissed confirmation never resolved')),100))]);
  assert.equal(calls.length,1);assert.equal(e.node('#l-form').disabled,false);
});

test('failed queue request restores launch controls',async()=>{
  let n=0;
  const e=await launchEnvironment(u=>{if(u==='/api/fb/launch')return ++n===1?response({plan_id:'P',preset:'P1',pairs:[{}],structure:'1-3-1'}):Promise.reject(new Error('Queue unavailable'));});
  const done=e.T.handlers.go();await tick();e.node('#sheet-body').querySelector('#cb-yes').onclick();await done;
  assert.equal(e.node('#l-form').disabled,false);assert.equal(e.node('#l-go').disabled,false);
  assert.equal(e.node('#toast').textContent,'Queue unavailable');
});

test('lost actual response retries the same plan without another preview',async()=>{
  const calls=[];let actual=0,reads=0;
  const e=await launchEnvironment((u,o)=>{
    if(u==='/api/fb/launch-plan/PLAN')return ++reads===1?Promise.reject(new Error('Connection still unavailable')):response({plan_id:'PLAN',status:'prepared',batch:null});
    if(u!='/api/fb/launch')return;
    const body=JSON.parse(o.body);calls.push(body);
    if(body.preview)return response({plan_id:'PLAN',preset:'P1',pairs:[{}],structure:'1-3-1'});
    return ++actual===1?Promise.reject(new Error('Lost response')):response({batch:{id:'B'}});
  });
  const first=e.T.handlers.go();await tick();e.node('#sheet-body').querySelector('#cb-yes').onclick();await first;
  assert.equal(e.node('#l-form').disabled,false);
  const second=e.T.handlers.go();await tick();
  assert.equal(calls.filter(c=>c.preview).length,1);await second;assert.equal(actual,2);
  assert.deepEqual(calls[1],calls[2]);assert.equal(calls[2].plan_id,'PLAN');
});

test('unknown actual outcome blocks a new preview even if form is edited',async()=>{
  let posts=0;
  const e=await launchEnvironment((u,o)=>{
    if(u==='/api/fb/launch-plan/PLAN')return Promise.reject(new Error('Result unavailable'));
    if(u!='/api/fb/launch')return;
    posts++;const body=JSON.parse(o.body);
    return body.preview?response({plan_id:'PLAN',preset:'P1',pairs:[{}],structure:'1-3-1'}):Promise.reject(new Error('Lost response'));
  });
  const first=e.T.handlers.go();await tick();e.node('#sheet-body').querySelector('#cb-yes').onclick();await first;
  e.T.handlers.budget('500');const second=e.T.handlers.go();await tick();assert.equal(posts,2,'No new preview or queue until old outcome is known');await second;
});

test('recovery opens the already queued batch after lost response',async()=>{
  let posts=0;
  const e=await launchEnvironment((u,o)=>{
    if(u==='/api/fb/launch-plan/PLAN')return response({plan_id:'PLAN',status:'queued',batch:{id:'RECOVERED'}});
    if(u!='/api/fb/launch')return;
    posts++;return JSON.parse(o.body).preview?response({plan_id:'PLAN',preset:'P1',pairs:[{}],structure:'1-3-1'}):Promise.reject(new Error('Lost response'));
  });
  const first=e.T.handlers.go();await tick();e.node('#sheet-body').querySelector('#cb-yes').onclick();await first;
  assert.equal(e.c.location.hash,'batch/RECOVERED');assert.equal(posts,2);
});

test('older account response cannot change selected account cabinet state',async()=>{
  const requests={};
  const e=await launchEnvironment(u=>{if(u.startsWith('/api/fb/ad-accounts?'))return (requests[u]=deferred()).promise;});
  e.T.handlers.acc({v:'B'});await tick();
  assert.equal(e.node('#l-go').disabled,true,'A new profile must not keep the old cabinet launch button enabled');
  requests['/api/fb/ad-accounts?account=B'].resolve(response({ad_accounts:[{id:'b1',mine:true,usable:true}]}));await tick();
  requests['/api/fb/ad-accounts?account=A'].resolve(response({ad_accounts:[{id:'a1',mine:true,usable:true}]}));await tick();
  assert.equal(e.T.L.account,'B');assert.equal(e.T.L.ads[0],'b1');
  assert(e.node('#l-ads').innerHTML.includes('b1'));
});

test('older campaign metadata cannot poison the next summary redraw',async()=>{
  const requests={};
  const e=await launchEnvironment(u=>{if(u.startsWith('/api/fb/campaign/'))return (requests[u]=deferred()).promise;});
  e.T.handlers.camppick({id:'202'});await tick();
  requests['/api/fb/campaign/202?buyer=buyer1'].resolve(response(campaign(202,'https://new.test/')));await tick();
  requests['/api/fb/campaign/101?buyer=buyer1'].resolve(response(campaign(101,'https://old.test/')));await tick();
  e.T.handlers.budget('20');
  assert(e.node('#l-sum').innerHTML.includes('new.test'));assert(!e.node('#l-sum').innerHTML.includes('old.test'));
});

test('metadata for earlier buyer tag cannot replace current buyer metadata',async()=>{
  const requests={};
  const e=await launchEnvironment(u=>{if(u.startsWith('/api/fb/campaign/'))return (requests[u]=deferred()).promise;});
  e.T.handlers.buyer('buyer2');e.runLastTimer();await tick();
  requests['/api/fb/campaign/101?buyer=buyer2'].resolve(response({...campaign(101,'https://buyer2.test/'),buyer:'buyer2'}));await tick();
  requests['/api/fb/campaign/101?buyer=buyer1'].resolve(response(campaign(101,'https://buyer1.test/')));await tick();
  e.T.handlers.budget('20');assert(e.node('#l-sum').innerHTML.includes('buyer2.test'));
});

test('late ask tracks answer but cannot navigate after user leaves chat',async()=>{
  const e=environment(),ask=deferred();e.T.Jobs.loop=()=>{};
  e.c.fetch=async u=>{assert.equal(u,'/api/ask');return ask.promise;};
  e.T.setCurrent({name:'ai',arg:'new'});await e.T.SCREENS.ai('new',e.mount,()=>true);
  e.node('#q').value='question';const done=e.node('#send').onclick();await tick();
  e.T.setCurrent({name:'bundles',arg:''});e.c.location.hash='#bundles';
  ask.resolve(response({job_id:'J',conv_id:'C'}));await done;
  assert.equal(e.c.location.hash,'#bundles');assert.equal(e.T.current.arg,'');
  assert.equal(e.T.Jobs.pendingFor('C'),'J');
});

test('older breakdown result and errors cannot overwrite current dimension',async()=>{
  const e=environment(),requests=[];e.T.setMeta({metrics:[{key:'clicks',kind:'int',label:'clicks'}],dimensions:[],default_metrics:[]});
  e.c.fetch=async(u,o)=>{
    if(u.startsWith('/api/campaign/'))return response({campaign:{name:'C',buyer:'X',state:'active',id:1},streams:[],period:{label:'P'}});
    const pending=deferred();requests.push(pending);return pending.promise;
  };
  await e.T.SCREENS.campaign('1',e.mount,()=>true);await tick();e.T.handlers.bd({v:'os'},{});await tick();
  requests[1].resolve(response({rows:[{os:'Android',os_label:'Android',clicks:10}],total:{clicks:10}}));await tick();
  requests[0].resolve(response({rows:[{placement:'Feed',placement_label:'Feed',clicks:10}],total:{clicks:10}}));await tick();
  assert(e.node('#bd-box').innerHTML.includes('Android'));assert(!e.node('#bd-box').innerHTML.includes('Feed'));
  e.T.handlers.bd({v:'day'},{});e.T.handlers.bd({v:'os'},{});await tick();
  requests[3].resolve(response({rows:[{os:'Android',os_label:'Android'}],total:{}}));await tick();
  requests[2].reject(new Error('Stale failure'));await tick();
  assert(e.node('#bd-box').innerHTML.includes('Android'));
});

test('equalizing and normalizing shares retains entered reason',()=>{
  const e=environment();e.T.offersEditor({},{name:'stream',stream_id:1,offers:[{offer_id:1,name:'A',state:'active',share:60},{offer_id:2,name:'B',state:'active',share:40}]});
  const b=e.node('#sheet-body');b.querySelector('#reason').value='Reason entered by user';
  b.querySelector('#eq').onclick();assert.equal(b.querySelector('#reason').value,'Reason entered by user');
  b.querySelector('#norm').onclick();assert.equal(b.querySelector('#reason').value,'Reason entered by user');
});

test('persisted zero-count filter stays visible with zero and can be reset',async()=>{
  const e=environment();e.c.localStorage.setItem('ktp.b.status','dead');
  e.c.fetch=async()=>response({rows:[{status:'ok',clicks:500}],count:1,period:{label:'7d'}});
  await e.T.SCREENS.bundles('',e.mount,()=>true);
  assert.match(e.node('#view').innerHTML,/data-v="dead"[^>]*>[^<]*<span[^>]*>0<\/span>/);
  e.T.handlers.status({v:''},{});assert.equal(e.c.localStorage.getItem('ktp.b.status'),'');
  assert(e.node('#b-count').textContent.startsWith('1 из 1'));
});

test('failed AI job visibly renders error even if refresh has only user message',async()=>{
  const e=environment();e.T.Jobs.loop=()=>{};let first=true;
  e.c.fetch=async u=>{
    if(u==='/api/actions')return response({actions:[]});
    assert.equal(u,'/api/conversations/C');const pending=first?{job_id:'J',progress:[]}:null;first=false;
    return response({messages:[{role:'user',text:'Question'}],pending});
  };
  e.T.setCurrent({name:'ai',arg:'C'});await e.T.SCREENS.ai('C',e.mount,()=>true);
  e.T.Jobs.map.delete('J');for(const listener of e.T.Jobs.listeners)await listener({id:'J',conv:'C',job:{status:'error',error:'Could not answer, try again'}});
  assert(e.node('#chat').innerHTML.includes('Could not answer, try again'));assert(!e.node('#send').disabled);
});

test('persisted AI failure and local completion render one error',async()=>{
  const e=environment();e.T.Jobs.loop=()=>{};let first=true;
  e.c.fetch=async u=>{
    if(u==='/api/actions')return response({actions:[]});
    const pending=first?{job_id:'J',progress:[]}:null;
    const messages=[{role:'user',text:'Question'}];
    if(!first)messages.push({role:'assistant',html:'Could not answer, try again'});first=false;
    return response({messages,pending});
  };
  e.T.setCurrent({name:'ai',arg:'C'});await e.T.SCREENS.ai('C',e.mount,()=>true);
  e.T.Jobs.map.delete('J');for(const listener of e.T.Jobs.listeners)await listener({id:'J',conv:'C',job:{status:'error',error:'Could not answer, try again'}});
  assert.equal(e.node('#chat').innerHTML.split('Could not answer, try again').length-1,1);
});

test('sheet traps keyboard focus, Escape cancels, and returns focus to opener',()=>{
  const e=environment(),opener=e.c.document.activeElement;
  e.T.sheet.open('<b>Menu</b><button>One</button>');
  const b=e.node('#sheet-body'),first=b.querySelector('first'),last=b.querySelector('last');b.focusables=[first,last];
  last.focus();let prevented=false;
  assert.equal(typeof e.events.keydown,'function','dialog handles keyboard');
  e.events.keydown({key:'Tab',shiftKey:false,preventDefault(){prevented=true;}});
  assert(prevented);assert.equal(e.c.document.activeElement,first);
  first.focus();e.events.keydown({key:'Tab',shiftKey:true,preventDefault(){}});assert.equal(e.c.document.activeElement,last);
  e.events.keydown({key:'Escape',preventDefault(){}});
  assert(e.node('#sheet').hidden);assert.equal(e.c.document.activeElement,opener);assert.equal(e.node('#app').inert,false);
});

test('modals, toast and zoom expose appropriate accessibility semantics',()=>{
  assert.match(index,/id="sheet-body"[^>]*role="dialog"[^>]*aria-modal="true"/);
  assert.match(index,/id="toast"[^>]*aria-live="polite"/);
  assert(!index.includes('maximum-scale=1'));assert(!index.includes('user-scalable=no'));
});

test('settings controls have associated accessible labels',async()=>{
  const e=environment();e.T.setMe({can:{owner:true},fb:false,groups:[]});
  e.c.fetch=async()=>response({settings:{write_enabled:'1',alerts_enabled:'1',digest_enabled:'1',fbtool_enabled:'0'},spent_today:0});
  await e.T.SCREENS.settings('',e.mount,()=>true);const html=e.node('#view').innerHTML;
  for(const k of ['write_enabled','alerts_enabled','digest_enabled','fbtool_enabled','digest_hour','min_clicks','daily_budget_usd','user_daily_budget_usd']) {
    assert(html.includes('for="setting-'+k+'"'),k+' label');assert(html.includes('id="setting-'+k+'"'),k+' control');
  }
});

test('all moderation issues remain available and searchable inside collapsed list',async()=>{
  const e=environment();e.c.fetch=async u=>u==='/api/fb/overview'?response({enabled:true,accounts:[],ad_issues:Array.from({length:50},(_,i)=>({name:'Issue '+i,effective_status:'DISAPPROVED'}))}):response({rows:[]});
  await e.T.SCREENS.fb('',e.mount,()=>true);const html=e.node('#view').innerHTML;
  assert.match(html,/<details[^>]*>\s*<summary>[^<]*50/);assert(html.includes('Поиск проблем модерации'));
  e.T.handlers.issueSearch('Issue 49');
  assert(e.node('#fb-issues-list').innerHTML.includes('Issue 49'));assert(!e.node('#fb-issues-list').innerHTML.includes('Issue 0'));
});

test('autopilot shows real interval, operational failures and distinct status/stage',async()=>{
  const e=environment();e.T.setMe({can:{},fb:true});
  e.c.fetch=async u=>response(u==='/api/fb/state'?{ok:true}:{enabled:true,check_every_min:10,nominal_check_every_min:30,check_soon:true,recent_failures:7,
    last_check_at:'2026-10-21T08:00:00Z',next_check_at:'2026-10-21T08:10:00Z',rules:{},
    campaigns:[{campaign_id:'C',name:'Campaign',managed:true}],adsets:[{campaign_id:'C',adset_id:'S',status:'ACTIVE',stage:'stopped'}],
    issues:[{campaign_id:'C',adset_id:'S',action:'start_adset',attempts:3,last_error:'Failed to become ACTIVE',manual_required:true,last_at:'2026-10-21T08:00:00Z'}]});
  await e.T.SCREENS.autopilot('',e.mount,()=>true);const html=e.node('#view').innerHTML;
  assert(e.node('#subtitle').textContent.includes('10 мин'));assert(html.toLowerCase().includes('ускоренн'));assert(html.includes('7'));
  assert(html.includes('Failed to become ACTIVE'));assert(html.includes('Статус FB'));assert(html.includes('Этап правила'));assert(html.includes('МСК'));
});

test('an active adset with paused ads is not counted as delivering',async()=>{
  const e=environment();
  e.c.fetch=async(url)=>{
    if(String(url).includes('/api/fb/autopilot'))return response({enabled:true,campaigns:[{campaign_id:'c1',name:'CloudVPN',managed:1}],adsets:[{campaign_id:'c1',adset_id:'s1',status:'ACTIVE',ad_status:'PAUSED',stage:'wait_approve',leads:13,spend:14.14}],proposals:[],journal:[],checks:[],rules:{},jobs:{}});
    return response({});
  };
  await e.T.SCREENS.autopilot('',e.mount,()=>true);
  const html=e.node('#view').innerHTML;
  assert(html.includes('работают 0 из 1'));
  assert(html.includes('Объявления: на паузе'));
});

test('autopilot shows the original creative filename on adsets and in details',async()=>{
  const e=environment();
  e.c.fetch=async u=>response(u==='/api/fb/state'?{ok:true}:{enabled:true,rules:{},
    campaigns:[{campaign_id:'C',name:'Campaign',managed:true}],
    adsets:[{campaign_id:'C',adset_id:'S',status:'ACTIVE',ad_status:'ACTIVE',stage:'new',creative_name:'Крео <врач>.mp4'}]});
  await e.T.SCREENS.autopilot('',e.mount,()=>true);
  assert(e.node('#view').innerHTML.includes('Файл креатива: Крео &lt;врач&gt;.mp4'));
  e.T.handlers.adset({id:'S'});
  assert(e.node('#sheet-body').innerHTML.includes('Крео &lt;врач&gt;.mp4'));
});

test('parent campaign pause is explicit and cannot be bypassed by starting its adset',async()=>{
  const e=environment();
  e.c.fetch=async u=>response(u==='/api/fb/state'?{ok:true}:{enabled:true,rules:{},
    campaigns:[{campaign_id:'PARENT',name:'Parent paused',managed:true,status:'PAUSED'},
      {campaign_id:'NORMAL',name:'Ordinary',managed:true,status:'ACTIVE'}],
    adsets:[{campaign_id:'PARENT',adset_id:'BLOCKED',status:'CAMPAIGN_PAUSED',stage:'stopped'},
      {campaign_id:'NORMAL',adset_id:'PAUSED',status:'PAUSED',stage:'stopped'},
      {campaign_id:'NORMAL',adset_id:'ACTIVE',status:'ACTIVE',stage:'running'}]});
  await e.T.SCREENS.autopilot('',e.mount,()=>true);
  const html=e.node('#view').innerHTML;
  assert(html.includes('Статус FB: кампания на паузе'));assert(html.includes('Статус FB: адсет на паузе'));
  e.T.handlers.adset({id:'BLOCKED'});
  let detail=e.node('#sheet-body').innerHTML;
  assert(detail.includes('FBTool'));assert(detail.includes('кампании'));
  assert(!detail.includes('id="as-go"'),'No useless child start while parent is paused');
  e.T.handlers.adset({id:'PAUSED'});detail=e.node('#sheet-body').innerHTML;
  assert(detail.includes('id="as-go"'));assert(detail.includes('Включить адсет'));
  e.T.handlers.adset({id:'ACTIVE'});detail=e.node('#sheet-body').innerHTML;
  assert(detail.includes('id="as-go"'));assert(detail.includes('Остановить адсет'));
});

test('ROI hold shows its persisted deadline and does not offer a bypass start',async()=>{
  const e=environment();e.T.setMe({can:{owner:true},fb:true});
  e.c.fetch=async u=>response(u==='/api/fb/state'?{ok:true}:{enabled:true,rules:{},
    campaigns:[{campaign_id:'C',name:'CloudVPN',managed:true,profit_hold_policy:{min_leads:13,hours:72}}],
    adsets:[{campaign_id:'C',adset_id:'S',status:'PAUSED',ad_status:'PAUSED',stage:'wait_profit',
      profit_hold_started_at:'2026-10-30T05:57:32+00:00',profit_hold_until:'2026-11-02T05:57:32+00:00',
      leads:31,sales:1,profit:-17.64,roi:-43.4}]});
  await e.T.SCREENS.autopilot('',e.mount,()=>true);
  const html=e.node('#view').innerHTML;
  assert(html.includes('ждёт положительный ROI'));
  assert(html.includes('Срок ожидания ROI'));
  assert(html.includes('72'));
  e.T.handlers.adset({id:'S'});
  const detail=e.node('#sheet-body').innerHTML;
  assert(detail.includes('Срок ожидания ROI'));
  assert(!detail.includes('id="as-go"'));
});

const ruleConfig={context:{geos:['UZ'],vertical:'nutra',result_model:'lead_to_sale',currency:'USD',budget_mode:'ABO'},thresholds:{profit_hold_enabled:true,profit_hold_min_leads:13,profit_hold_hours:72,max_cpl:1.5},rule_modes:{roi_hold:'auto',roi_resume:'auto',roi_expired:'confirm',copy:'off'},schedule:{timezone:'Europe/Samara',check_minutes:30},scaling:{enabled:false}};
const ruleVersion={id:'V3',number:3,config:ruleConfig};
const rulePreset={id:'R',name:'UZ <ROI>',owner_id:1,visibility:'private',latest_version:ruleVersion,usage_count:2,can_edit:true};
const ruleList={presets:[rulePreset],defaults:{config:ruleConfig},capabilities:{},campaigns:[{campaign_id:'C1',name:'My campaign',ad_account:'123',rule_version_id:'V2'}]};

test('rule library escapes names and distinguishes saved versions from campaign assignments',async()=>{
  const e=environment();e.c.fetch=async()=>response(ruleList);
  assert.equal(typeof e.T.SCREENS.rulepresets,'function');
  await e.T.SCREENS.rulepresets('',e.mount,()=>true);
  const h=e.node('#view').innerHTML;
  assert(h.includes('UZ &lt;ROI&gt;'));assert(h.includes('v3'));assert(h.includes('Сохранение версии не меняет'));
});

test('rule assignment previews before applying and preserves pause deadlines',async()=>{
  const e=environment(),calls=[];
  e.c.fetch=async(u,o)=>{
    calls.push({u,b:o?.body&&JSON.parse(o.body)});
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u==='/api/fb/rule-presets/R')return response({preset:rulePreset,versions:[ruleVersion]});
    if(u==='/api/fb/rule-assignments/preview')return response({id:'PREVIEW',can_apply:true,targets:[{campaign_id:'C1'}],changes:[],active_holds:[{adset_id:'S',until:'2026-11-02T05:57:00+00:00'}],warnings:[],errors:[]});
    if(u==='/api/fb/rule-assignments')return response({applied:['C1'],version_id:'V3',mode:'auto'});
    return response({});
  };
  await e.T.SCREENS.rulepreset('R/assign',e.mount,()=>true);
  e.T.handlers.rptarget({id:'C1'},{checked:true});
  await e.T.handlers.rppreview({},e.node('preview'));
  assert.equal(calls.filter(c=>c.u==='/api/fb/rule-assignments').length,0);
  assert.equal(calls.find(c=>c.u==='/api/fb/rule-assignments/preview').b.cycle_handling,'preserve');
  assert(e.node('#view').innerHTML.includes('Начатые паузы'));
  await e.T.handlers.rpapply({},e.node('apply'));
  const apply=calls.find(c=>c.u==='/api/fb/rule-assignments').b;
  assert.equal(apply.preview_id,'PREVIEW');assert(apply.idempotency_key);
});

test('failed rule assignment never shows success or drops chosen targets',async()=>{
  const e=environment();
  e.c.fetch=async(u)=>{
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u==='/api/fb/rule-presets/R')return response({preset:rulePreset,versions:[ruleVersion]});
    if(u==='/api/fb/rule-assignments/preview')throw new Error('Statistics unavailable');
    return response({});
  };
  await e.T.SCREENS.rulepreset('R/assign',e.mount,()=>true);
  e.T.handlers.rptarget({id:'C1'},{checked:true});
  const b=e.node('preview');await e.T.handlers.rppreview({},b);
  assert.equal(b.disabled,false);assert.equal(e.node('#toast').textContent,'Statistics unavailable');
  assert(!e.node('#view').innerHTML.includes('Применено'));
});

test('launch keeps FBTool creative template and rule version independent in the exact plan snapshot',async()=>{
  const calls=[];
  const e=await launchEnvironment((u,o)=>{
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({...ruleList,presets:[{...rulePreset,launch_eligible:true}]});
    if(u==='/api/fb/launch'){calls.push(JSON.parse(o.body));return response({plan_id:'RULEPLAN',preset:'P1',pairs:[{}],structure:'1-3-1'});}
  });
  assert.equal(typeof e.T.handlers.ruleversion,'function');
  e.T.handlers.preset('P1');
  e.T.handlers.ruleversion('V3');
  const done=e.T.handlers.go();await tick();e.T.sheet.close();await done;
  assert.equal(calls[0].preset,'P1');assert.equal(calls[0].rule_version_id,'V3');
  e.T.handlers.camppick({id:'202'});await tick();
  assert.equal(e.T.L.ruleVersion,'');
});

test('launch rule library selects for the saved launch draft without assigning existing campaigns',async()=>{
  const calls=[];
  const e=await launchEnvironment((u,o)=>{
    calls.push(u);
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:[{...rulePreset,launch_eligible:true}]});
  });
  assert.equal(typeof e.T.handlers.rulesmanage,'function');
  e.T.handlers.rulesmanage();
  assert.equal(e.c.location.hash,'rulepresets/launch');
  await e.T.SCREENS.rulepresets('launch',e.mount,()=>true);
  const html=e.node('#view').innerHTML;
  assert(html.includes('Вернуться к запуску'));
  assert(!html.includes('/assign'),'Launch context must never enter bulk assignment');
  e.T.handlers.rplaunchchoose({id:'V3'});
  assert.equal(e.c.location.hash,'launch');
  assert.equal(e.T.L.ruleVersion,'V3');assert.equal(e.T.L.campaign,'101');
  assert.equal(e.T.L.creatives[0].name,'first.png');
  assert(!calls.some(u=>u.includes('/rule-assignments')));
});

test('launch disables an incompatible rule before upload and explains owner restrictions inline',async()=>{
  const e=await launchEnvironment(u=>{
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:[{...rulePreset,launch_eligible:false,launch_errors:['Владелец не разрешил автоматическое удаление']}]});
  });
  const options=e.node('#l-rule-version').innerHTML;
  assert.match(options,/<option[^>]+value="V3"[^>]+disabled/);
  e.T.handlers.ruleversion('V3');
  assert.equal(e.T.L.ruleVersion,'','Disabled options must also be rejected by the handler');
  assert(e.node('#l-rule-description').innerHTML.includes('автоматическое удаление'));
});

test('fan page chooser uses authorized page names and drops a page from a different profile',async()=>{
  const calls=[];
  const e=await launchEnvironment(u=>{
    if(u.startsWith('/api/fb/pages?')){calls.push(u);return response({pages:[{id:'PG1',name:'DemoOffer page'}]});}
  });
  assert(calls.some(u=>u.includes('account=A')&&u.includes('ad_accounts=a1')&&u.includes('preset=P1')));
  assert.match(e.node('#view').innerHTML,/<select[^>]+id="l-page"/);
  assert(e.node('#l-page').innerHTML.includes('DemoOffer page'));
  e.T.handlers.page('PG1');assert.equal(e.T.L.page,'PG1');
  e.T.handlers.acc({v:'B'});await tick();
  assert.equal(e.T.L.page,'');
});

test('a stale fan page response cannot replace pages for the current account',async()=>{
  const reads=[];
  const e=await launchEnvironment(u=>{
    if(u.startsWith('/api/fb/pages?')){const d=deferred();reads.push({u,d});return d.promise;}
    if(u==='/api/fb/ad-accounts?account=B')return response({ad_accounts:[{id:'b1',mine:true,usable:true}]});
  });
  e.T.handlers.acc({v:'B'});await tick();
  const old=reads.find(x=>x.u.includes('account=A'));
  const current=reads.findLast(x=>x.u.includes('account=B'));
  assert(old&&current);
  current.d.resolve(response({pages:[{id:'NEW',name:'Current page'}]}));await tick();
  old.d.resolve(response({pages:[{id:'OLD',name:'Other buyer page'}]}));await tick();
  assert(e.node('#l-page').innerHTML.includes('Current page'));
  assert(!e.node('#l-page').innerHTML.includes('Other buyer page'));
});

test('launch validation errors stay next to the launch form after the toast disappears',async()=>{
  const e=await launchEnvironment(u=>{
    if(u==='/api/fb/launch')return Promise.reject(new Error('Владелец не разрешил автоматическое удаление'));
  });
  await e.T.handlers.go();
  assert.equal(e.node('#l-error').hidden,false);
  assert(e.node('#l-error').innerHTML.includes('автоматическое удаление'));
  assert(e.node('#l-error').innerHTML.includes('Разрешения и лимиты'));
});

test('editing rules from a launch returns to rule choice and never opens campaign assignment',async()=>{
  const e=await launchEnvironment(u=>{
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:[{...rulePreset,launch_eligible:true}]});
    if(u==='/api/fb/rule-presets/R')return response({preset:rulePreset,versions:[ruleVersion],draft:{revision:1,config:ruleConfig}});
    if(u==='/api/fb/rule-presets/R/versions')return response({version:{...ruleVersion,id:'V4',number:4}});
  });
  await e.T.SCREENS.rulepresets('launch',e.mount,()=>true);
  await e.T.SCREENS.rulepreset('R/edit',e.mount,()=>true);
  assert(!e.node('#view').innerHTML.includes('Далее: выбрать кампании'));
  await e.T.handlers.rpsave({},e.node('save'));
  assert.equal(e.c.location.hash,'rulepresets/launch');
  assert.equal(e.T.L.creatives[0].name,'first.png');
});

test('rule details opened from a launch offer return and selection instead of bulk assignment',async()=>{
  const e=await launchEnvironment(u=>{
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:[{...rulePreset,launch_eligible:true}]});
    if(u==='/api/fb/rule-presets/R')return response({preset:rulePreset,versions:[ruleVersion]});
  });
  await e.T.SCREENS.rulepresets('launch',e.mount,()=>true);
  await e.T.SCREENS.rulepreset('R',e.mount,()=>true);
  const html=e.node('#view').innerHTML;
  assert(!html.includes('/assign'));
  assert(html.includes('Выбрать для нового запуска'));
  await e.T.handlers.rplaunchdetail({},e.node('choose'));
  assert.equal(e.T.L.ruleVersion,'V3');assert.equal(e.c.location.hash,'launch');
  await e.T.SCREENS.rulepreset('R/history',e.mount,()=>true);
  assert(!e.node('#view').innerHTML.includes('/assign'),'History must also preserve the launch flow');
});

test('failed batch with zero completed campaigns shows detailed Meta guidance and no success claim',async()=>{
  const e=environment();
  e.c.fetch=async()=>response({id:'FAILED',status:'failed',done:0,total:1,campaign_name:'DemoOffer',jobs:[{n:1,creative:'uz dia1.png',ad_account:'985',status:'failed',status_text:'Ошибка',error_code:'meta_auth_required',error:'Meta требует подтверждения входа в Ads Manager'}]});
  await e.T.SCREENS.batch('FAILED',e.mount,()=>true);
  const h=e.node('#view').innerHTML;
  assert(!h.includes('Готовые кампании уже под автопилотом'));
  assert(h.includes('Кампании не запущены'));assert(h.includes('подтверждения входа'));
  assert(h.includes('повторно автоматически'));
});

test('blocked default offers an explicit confirmed copy and preserves original rule thresholds',async()=>{
  const calls=[],alternative={config:{...ruleConfig,rule_modes:{...ruleConfig.rule_modes,roi_expired:'confirm'}},changes:['Удаление после ожидания ROI: автоматически → сначала спросить']};
  let created=false;
  const e=await launchEnvironment((u,o)=>{
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:created?[{...rulePreset,latest_version:{...ruleVersion,id:'SAFE'},launch_eligible:true}]:[],rule_default:{version_id:'V3',name:'Legacy ROI',config:ruleConfig,launch_eligible:false,launch_errors:['Владелец не разрешил автоматическое удаление'],launch_alternative:alternative}});
    if(u==='/api/fb/rule-presets'&&o?.method==='POST'){calls.push(JSON.parse(o.body));created=true;return response({preset:{...rulePreset,latest_version:{...ruleVersion,id:'SAFE'}}});}
  });
  assert.equal(e.node('#l-go').disabled,true);
  assert(e.node('#l-rule-description').innerHTML.includes('Сохранить отдельный разрешённый пресет'));
  const action=e.T.handlers.ruleadapt({},e.node('adapt'));await tick();
  assert.equal(calls.length,0,'No config creation before explicit confirmation');
  assert(e.node('#sheet-body').innerHTML.includes('автоматически → сначала спросить'));
  e.node('#sheet-body').querySelector('#cb-yes').onclick();await action;await tick();
  assert.equal(calls.length,1);assert.deepEqual(calls[0].config.thresholds,ruleConfig.thresholds);
  assert.equal(e.T.L.ruleVersion,'SAFE');assert.equal(e.T.L.creatives[0].name,'first.png');
});

test('rule options failure blocks default launch and offers an inline retry that revalidates it',async()=>{
  let reads=0,launches=0;
  const e=await launchEnvironment(u=>{
    if(u.startsWith('/api/fb/launch-rule-options?'))return ++reads===1?Promise.reject(new Error('Library unavailable')):response({presets:[],rule_default:null});
    if(u==='/api/fb/launch'){launches++;throw new Error('Must not preview while rule checks are unavailable');}
  });
  assert.equal(e.node('#l-go').disabled,true);
  assert(e.node('#l-rule-description').innerHTML.includes('Library unavailable'));
  assert(e.node('#l-rule-description').innerHTML.includes('data-act="rulesretry"'));
  await e.T.handlers.go();assert.equal(launches,0);
  await e.T.handlers.rulesretry();await tick();
  assert.equal(reads,2);assert.equal(e.node('#l-go').disabled,false);
});

for(const change of ['campaign','account','ads','policy','leave']) {
  test(`a late rule copy response cannot replace a changed ${change} launch draft`,async()=>{
    const pending=deferred();let live=true,posts=0;
    const e=await launchEnvironment((u,o)=>{
      if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:[],rule_default:{version_id:'V3',name:'Legacy ROI',config:ruleConfig,launch_eligible:false,launch_errors:['Владелец не разрешил автоматическое удаление'],launch_alternative:{config:ruleConfig,changes:['Автоудаление → подтверждение']}}});
      if(u==='/api/fb/rule-presets'&&o?.method==='POST'){posts++;return pending.promise;}
    },()=>live);
    const action=e.T.handlers.ruleadapt({},e.node('adapt'));await tick();
    e.node('#sheet-body').querySelector('#cb-yes').onclick();await tick();
    assert.equal(posts,1);
    if(change==='campaign')Object.assign(e.T.L,{campaign:'202',ruleVersion:'',ruleCampaign:''});
    if(change==='account')e.T.L.account='B';
    if(change==='ads')e.T.L.ads=['b1'];
    if(change==='policy')Object.assign(e.T.L,{ruleVersion:'OTHER',ruleCampaign:'101'});
    if(change==='leave')live=false;
    const before=JSON.stringify(e.T.L);
    pending.resolve(response({preset:{...rulePreset,latest_version:{...ruleVersion,id:'SAFE'}}}));
    await action;await tick();
    assert.equal(JSON.stringify(e.T.L),before,'Only the exact still-visible launch context may receive the new rule version');
    assert(e.node('#toast').textContent.includes('библиотеке'),'A saved copy is reported without assigning the new draft');
  });
}

test('changing the cabinet during rule-copy confirmation does not create or assign a preset',async()=>{
  let posts=0;
  const e=await launchEnvironment((u,o)=>{
    if(u.startsWith('/api/fb/launch-rule-options?'))return response({presets:[],rule_default:{version_id:'V3',name:'Legacy ROI',config:ruleConfig,launch_eligible:false,launch_errors:['Нет разрешения'],launch_alternative:{config:ruleConfig,changes:['Автоудаление → подтверждение']}}});
    if(u==='/api/fb/rule-presets'&&o?.method==='POST'){posts++;return response({preset:{...rulePreset,latest_version:{...ruleVersion,id:'SAFE'}}});}
  });
  const action=e.T.handlers.ruleadapt({},e.node('adapt'));await tick();
  e.T.L.ads=['b1'];
  e.node('#sheet-body').querySelector('#cb-yes').onclick();await action;await tick();
  assert.equal(posts,0);assert.equal(e.T.L.ruleVersion,'');
});

test('editing accepts decimal comma and saves a new version without assigning campaigns',async()=>{
  const e=environment(),calls=[];
  e.c.fetch=async(u,o)=>{
    calls.push({u,b:o?.body&&JSON.parse(o.body)});
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u==='/api/fb/rule-presets/R')return response({preset:rulePreset,versions:[ruleVersion],draft:{revision:4,name:rulePreset.name,config:ruleConfig}});
    if(u==='/api/fb/rule-presets/R/versions')return response({preset:{...rulePreset,latest_version:{...ruleVersion,id:'V4',number:4}}});
    throw new Error('Unexpected '+u);
  };
  await e.T.SCREENS.rulepreset('R/edit',e.mount,()=>true);
  const field=e.node('max-cpl');field.dataset={path:'thresholds.max_cpl',numeric:'1'};
  e.T.handlers.rpfield('1,75',field);
  await e.T.handlers.rpsave({},e.node('save'));
  const call=calls.find(c=>c.u==='/api/fb/rule-presets/R/versions');
  assert.equal(call.b.config.thresholds.max_cpl,1.75);assert.equal(call.b.revision,4);
  assert.equal(calls.filter(c=>c.u.startsWith('/api/fb/rule-assignments')).length,0);
  assert(e.c.location.hash.includes('/assign/'));
});

test('draft preview follows strict API and reports stored statistics without pretending to apply',async()=>{
  const e=environment(),calls=[];
  e.c.fetch=async(u,o)=>{
    calls.push({u,b:o?.body&&JSON.parse(o.body)});
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u==='/api/fb/rule-presets/R')return response({preset:rulePreset,versions:[ruleVersion],draft:{revision:1,config:ruleConfig}});
    if(u==='/api/fb/rule-presets/R/preview')return response({valid:true,can_apply:false,actions:[],statistics_source:'latest_journal',warnings:[]});
    throw new Error('Unexpected '+u);
  };
  await e.T.SCREENS.rulepreset('R/edit',e.mount,()=>true);
  await e.T.handlers.rpcheck({},e.node('check'));
  const b=calls.find(c=>c.u.endsWith('/preview')).b;
  assert(!Object.hasOwn(b,'name'));assert.equal(b.revision,1);
  assert(!e.node('#view').innerHTML.includes('Применение пока недоступно'));
});

test('presets navigation is visible while autopilot data is still loading',async()=>{
  const e=environment(),pending=deferred();
  e.c.fetch=async u=>u==='/api/fb/autopilot'?pending.promise:response({});
  const task=e.T.SCREENS.autopilot('',e.mount,()=>true);
  const during=e.node('#view').innerHTML;
  pending.resolve(response({enabled:true,rules:{},campaigns:[],adsets:[]}));await task;
  assert(during.includes('href="#rulepresets"'),'Navigation must not wait for campaign statistics');
});

test('presets navigation survives an autopilot data error',async()=>{
  const e=environment();e.c.fetch=async u=>{if(u==='/api/fb/autopilot')throw new Error('Stats timeout');return response({});};
  await e.T.SCREENS.autopilot('',e.mount,()=>true);
  const html=e.node('#view').innerHTML;
  assert(html.includes('Stats timeout'));assert(html.includes('href="#rulepresets"'));
});

test('buyers can open presets directly from reports and the profile menu',async()=>{
  const e=environment();e.T.setMe({user:{name:'Buyer'},can:{owner:false,write:true},groups:[],fb_launch:true,fb:true});
  e.c.fetch=async()=>response({reports:[]});
  await e.T.SCREENS.reports('',e.mount,()=>true);
  assert(e.node('#view').innerHTML.includes('data-to="rulepresets"'));
  e.node('#btn-menu').onclick();
  assert(e.node('#sheet-body').innerHTML.includes('data-k="rulepresets"'));
});

test('refresh loads the new build with a fresh URL and preserves the current route',async()=>{
  const e=environment(),destinations=[],calls=[];
  e.c.location.href='https://pilot.test/?start=autopilot#autopilot';
  e.c.location.replace=u=>destinations.push(u);
  e.c.fetch=async u=>{calls.push(u);assert.equal(u,'/api/me');return response({web_version:'32'});};
  await e.node('#btn-refresh').onclick();
  assert.equal(destinations.length,1);
  const url=new URL(destinations[0]);assert.equal(url.hash,'#autopilot');assert.equal(url.searchParams.get('start'),'autopilot');assert.equal(url.searchParams.get('_v'),'32');
  assert.deepEqual(calls,['/api/me']);
});

test('returning to an old open app offers the update without discarding edits',async()=>{
  const e=environment(),destinations=[];
  e.c.location.href='https://pilot.test/#rulepreset/R/edit';e.c.location.replace=u=>destinations.push(u);
  e.c.fetch=async()=>response({web_version:'32'});
  assert.equal(typeof e.events.focus,'function');
  await e.events.focus();
  assert.equal(destinations.length,0);assert(e.node('#toast').textContent.includes('обновление'));
  e.node('#toast').onclick();assert.equal(destinations.length,1);
  assert.equal(new URL(destinations[0]).hash,'#rulepreset/R/edit');
});

test('Telegram start parameters can open the rule library directly',()=>{
  const e=environment();assert.equal(e.T.startRoute('rulepresets'),'rulepresets');assert.equal(e.T.startRoute('presets'),'rulepresets');
});

test('preset cards expose edit and apply without a detour through the version detail',async()=>{
  const e=environment();e.c.fetch=async()=>response(ruleList);
  await e.T.SCREENS.rulepresets('',e.mount,()=>true);
  const h=e.node('#view').innerHTML;
  assert(h.includes('href="#rulepreset/R/assign"'));
  assert(h.includes('href="#rulepreset/R/edit"'));
  assert(h.includes('Применить к кампаниям'));
});

test('editor explains the three steps and makes choosing campaigns the primary action',async()=>{
  const e=environment();e.c.fetch=async u=>response(u==='/api/fb/rule-presets'?ruleList:{preset:rulePreset,versions:[ruleVersion],draft:{revision:1,config:ruleConfig}});
  await e.T.SCREENS.rulepreset('R/edit',e.mount,()=>true);
  const h=e.node('#view').innerHTML;
  assert(h.includes('aria-label="Шаги настройки"'));assert(h.includes('Далее: выбрать кампании'));
  assert(h.includes('когда вы нажмёте «Применить»'));
  assert(h.includes('Когда останавливать рекламу'));
  assert(!h.includes('data-path="scaling.copy_budget"'),'Disabled copying should not expose a wall of budget fields');
});

test('campaign selection starts with targets and disables checking an empty selection',async()=>{
  const e=environment();e.c.fetch=async u=>response(u==='/api/fb/rule-presets'?ruleList:{preset:rulePreset,versions:[ruleVersion]});
  await e.T.SCREENS.rulepreset('R/assign',e.mount,()=>true);
  let h=e.node('#view').innerHTML;
  assert(h.includes('Выберите кампании'));assert(h.indexOf('rp-campaign-search')<h.indexOf('data-change="rpmode"'));
  assert(/<button[^>]+data-act="rppreview"[^>]*disabled/.test(h));
  e.T.handlers.rptarget({id:'C1'},{checked:true});
  assert.equal(e.node('#rp-preview-next').disabled,false);
});

test('owner selects a buyer by name instead of entering their Telegram id',async()=>{
  const e=environment();e.T.setMe({user:{id:1,name:'Owner'},can:{owner:true}});
  e.c.fetch=async u=>response(u==='/api/team'?{users:[{id:1,name:'Owner',role:'owner'},{id:2,name:'TEAM_A',role:'buyer'}]}:u.startsWith('/api/fb/rule-limits')?{limits:{allow_copy:false,max_copy_budget:0}}:{limit_fields:{allow_copy:{type:'boolean'},max_copy_budget:{type:'number'}}});
  await e.T.SCREENS.rulelimits('',e.mount,()=>true);
  const h=e.node('#view').innerHTML;
  assert(/<select[^>]+id="rp-limit-user"/.test(h));assert(h.includes('TEAM_A'));assert(!h.includes('ID баера'));
});

test('changing to purchases disables incompatible approve waits and preserves numeric thresholds',async()=>{
  const e=environment();let saved;
  e.c.fetch=async(u,o)=>{
    if(u==='/api/fb/rule-presets')return response(ruleList);
    if(u.endsWith('/versions')){saved=JSON.parse(o.body).config;return response({preset:rulePreset});}
    return response({preset:rulePreset,versions:[ruleVersion],draft:{revision:1,config:ruleConfig}});
  };
  await e.T.SCREENS.rulepreset('R/edit',e.mount,()=>true);
  const field=e.node('model');field.dataset={path:'context.result_model'};
  e.T.handlers.rpfield('purchase',field);
  assert.equal(e.node('#view').querySelector('[data-path="thresholds.profit_hold_enabled"]').disabled,true);
  await e.T.handlers.rpsave({},e.node('save'));
  assert.equal(saved.thresholds.profit_hold_enabled,false);assert.equal(saved.rule_modes.no_approve,'off');
  assert.equal(saved.thresholds.max_cpl,1.5);assert.equal(saved.thresholds.profit_hold_hours,72);
});

test('launch shows inline busy banner and keeps MainButton visible with loading state during preview and confirm',async()=>{
  const params=[];
  let progressCalls=0;
  const native={setParams(v){params.push(v);},onClick(){},offClick(){},hide(){},showProgress(){progressCalls++;},hideProgress(){}};
  const previewPending=deferred(), confirmPending=deferred();
  let step=0;
  const e=await launchEnvironment((u)=>{
    if(u==='/api/fb/launch')return (++step===1?previewPending:confirmPending).promise;
  },()=>true,{telegram:{WebApp:{initData:'mock',MainButton:native}}});
  const done=e.T.handlers.go();await tick();
  assert.equal(e.node('#l-status').hidden,false);
  assert.match(e.node('#l-status').innerHTML,/Готовлю план запуска/);
  assert.equal(params.at(-1).text,'Готовлю план запуска…');
  assert.equal(params.at(-1).is_visible,true);
  assert.equal(params.at(-1).is_active,false);
  assert(progressCalls>=1,'Native Telegram spinner should start while preparing plan');
  previewPending.resolve(response({plan_id:'PLAN',preset:'P1',pairs:[{ad_account_id:'a1',creative_filename:'first.png'}],structure:'1-3-1'}));
  await tick();
  assert.equal(e.node('#l-status').hidden,true,'Busy banner clears once preview modal opens');
  e.node('#sheet-body').querySelector('#cb-yes').onclick();
  await tick();
  assert.equal(e.node('#l-status').hidden,false);
  assert.match(e.node('#l-status').innerHTML,/Ставлю кампании в очередь/);
  confirmPending.resolve(response({batch:{id:'B'}}));
  await done;
});

test('bulka paid progress screen shows clear verdict, scheduled start time and Новый запуск CTA',async()=>{
  const e=environment();
  e.T.setMe({user:{id:1,name:'Test'},can:{write:true,owner:true,approve:true},write_enabled:true,fb:true,fb_launch:true,bulka:true});
  let state={provider:'bulka',plan_id:'P1',request_id:'REQ1',confirmed:true,confirm_version:1,
    delivery_status:'PAUSED',launch_state:'verifying',created_campaigns:5,total_campaigns:5,
    status:'running',campaign_name:'UZ Offer',chunks:[{status:'running',done:0,total:5,jobs:[]}],
    launch_review:{version:1,amount:'100',currency:'USD',start:'tonight',start_at:'2026-12-17T00:00:00+03:00'}};
  e.c.fetch=async()=>response(state);
  const loop=e.T.SCREENS.launchplan('bulka/P1',e.mount,()=>true);await tick();
  let viewHtml=e.node('#view').innerHTML;
  let deliveryHtml=e.node('#bulka-delivery').innerHTML;
  assert(viewHtml.includes('Новый запуск'));
  assert(!viewHtml.includes('К запуску'));
  assert.match(deliveryHtml,/Кампании созданы, идёт сверка/);
  assert.match(deliveryHtml,/Обновляется автоматически/);
  assert.match(deliveryHtml,/Повторно нажимать «Запустить» не нужно/);
  assert.match(viewHtml,/Создано: 5 из 5/);
  state={...state,launch_state:'scheduled',delivery_status:'ACTIVE',status:'done',start_at:'2026-12-17T00:00:00+03:00',
    chunks:[{status:'done',done:5,total:5,jobs:[]}]};
  e.runLastTimer();await loop;
  deliveryHtml=e.node('#bulka-delivery').innerHTML;
  assert.match(deliveryHtml,/Запуск запланирован/);
  assert.match(deliveryHtml,/17\.12,\s*00:00 МСК/);
  assert.match(deliveryHtml,/Повторно нажимать «Запустить» не нужно/);
});

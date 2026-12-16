/* Rule preset library. The server owns validation, permissions and immutable versions. */
(() => {
  'use strict';
  window.KTPRulePresets = (ui) => {
    const {api,esc,$,$$,view,SCREENS,getMe,getHandlers,setTitle,go,toast,confirmBox,pref,setPref,F}=ui;
    const modes={auto:'Выполнять автоматически',confirm:'Сначала спросить',notify:'Только уведомлять',off:'Не использовать'};
    const assignmentModes={auto:'Применять правила',observe:'Наблюдать без изменений',paused:'Пауза автопилота'};
    const verticals={nutra:'Нутра',sweepstakes:'Свипстейки',ecommerce:'Товары',other:'Другая'};
    const models={lead_to_sale:'Лид → апрув',purchase:'Покупка',delayed_revenue:'Отложенный доход'};
    const ruleLabels={stop_no_results:'Нет результатов',stop_cpl:'Дорогой результат',day_stop:'Расход за день без результатов',no_approve:'Лиды без апрува',resume:'Возврат адсета',delete_stopped:'Удаление остановленных',copies_failed:'Неудачные копии',expired_copies:'Завершение ожидания копий',roi_hold:'Пауза при неположительном ROI',roi_resume:'Возврат после плюса',roi_expired:'Срок ожидания ROI истёк',copy:'Создание копий'};
    const copy=(o)=>JSON.parse(JSON.stringify(o));
    let launchFlow=false;
    const libraryRoute=()=>launchFlow?'rulepresets/launch':'rulepresets';
    const uid=()=>String(getMe()?.user?.id || getMe()?.user?.tg_id || 'me');
    const owner=()=>!!getMe()?.can?.owner;
    const opt=(items,value)=>Object.entries(items).map(([v,l])=>`<option value="${esc(v)}" ${String(v)===String(value)?'selected':''}>${esc(l)}</option>`).join('');
    const back=(href,label='Назад')=>`<a class="rp-back" href="#${esc(href==='rulepresets'?libraryRoute():href)}">← ${esc(label)}</a>${launchFlow?'<a class="rp-link" href="#launch">Вернуться к запуску: креативы и настройки сохранены →</a>':''}`;
    const nav=()=>`<nav class="rp-subnav" aria-label="Автопилот"><a href="#autopilot">Кампании</a><a href="#rulepresets" aria-current="page">Пресеты правил</a></nav>`;
    const readable=(s)=>typeof s==='string'?s:JSON.stringify(s);
    const messages=(rows,kind='warn')=>(rows||[]).length?`<div class="rp-notice ${kind}" role="status">${rows.map(r=>`<p>${esc(typeof r==='string'?r:r.message||r.error||readable(r))}</p>`).join('')}</div>`:'';
    const date=(raw,tz='Europe/Samara')=>{if(!raw)return 'не указано';try{const value=typeof raw==='number'?raw*1000:/[Zz]|[+-]\d\d:?\d\d$/.test(raw)?raw:raw+'Z';return new Intl.DateTimeFormat('ru-RU',{timeZone:tz,dateStyle:'short',timeStyle:'short'}).format(new Date(value));}catch(e){return raw;}};
    const detailPreset=(r)=>r.preset||r;
    const versionOf=(p)=>p.latest_version||null;
    const editable=(p)=>p.can_edit!==undefined?p.can_edit:owner()||String(p.owner_id)===uid();
    const contextText=(c={})=>[(c.geos||[]).join(', ')||'Все ГЕО',verticals[c.vertical]||c.vertical,models[c.result_model]||c.result_model,c.currency,c.budget_mode==='any'?'':c.budget_mode].filter(Boolean).join(' · ');
    const ruleSummary=(cfg={})=>{const t=cfg.thresholds||{};return t.profit_hold_enabled&&cfg.rule_modes?.roi_hold!=='off'?`После ${t.profit_hold_min_leads} результатов при ROI ≤ 0: пауза на ${t.profit_hold_hours} ч`:`Нет результатов: ${t.spend_no_leads??'-'}; предел стоимости: ${t.max_cpl??'-'} ${cfg.context?.currency||''}`;};
    const readList=()=>api('/api/fb/rule-presets');
    const buttons=(html)=>`<div class="rp-actions">${html}</div>`;
    const steps=(active)=>`<ol class="rp-steps" aria-label="Шаги настройки">${(launchFlow?['Правила','Выбор пресета','Запуск']:['Правила','Кампании','Применение']).map((label,i)=>`<li class="${i===active?'current':i<active?'complete':''}" ${i===active?'aria-current="step"':''}><span aria-hidden="true">${i+1}</span>${label}</li>`).join('')}</ol>`;
    const money=(v,cfg)=>cfg?.context?.currency&&cfg.context.currency!=='USD'?`${F.num(v)} ${esc(cfg.context.currency)}`:F.money(v);
    const campaignDative=n=>n%10===1&&n%100!==11?'кампании':'кампаниям';
    function plainRules(cfg={}) {
      const t=cfg.thresholds||{},r=cfg.rule_modes||{},s=cfg.scaling||{},lines=[],purchase=cfg.context?.result_model==='purchase';
      if(t.spend_no_leads!==undefined&&r.stop_no_results!=='off')lines.push(`Нет ${purchase?'покупок':'лидов'} при расходе ${money(t.spend_no_leads,cfg)} → пауза адсета`);
      if(t.max_cpl!==undefined&&r.stop_cpl!=='off')lines.push(`${purchase?'Покупка':'Лид'} дороже ${money(t.max_cpl,cfg)} → пауза ${t.keep_profitable_over_cpl===false?'независимо от прибыли':'если адсет не в прибыли'}`);
      if(t.profit_hold_enabled&&r.roi_hold!=='off')lines.push(`После ${F.int(t.profit_hold_min_leads)} лидов без плюсового ROI → пауза на ${F.int(t.profit_hold_hours)} ч`);
      else if(t.leads_without_approve!==undefined&&r.no_approve!=='off')lines.push(`${F.int(t.leads_without_approve)} лидов без апрува → ожидание ${F.int(t.wait_days_no_approve)} дн.`);
      lines.push(s.enabled&&r.copy!=='off'?`Копировать прибыльные адсеты: ${F.int(s.copies_per_run)} за раз`:'Копирование выключено');
      return `<ul class="rp-plain-rules">${lines.map(line=>`<li>${line}</li>`).join('')}</ul>`;
    }

    function campaignCard(c) {
      const p=c.rule_policy||c.policy||c.rule_preset;
      const v=c.rule_version_id||p?.version_id;
      return `<div class="rp-campaign-policy"><span class="rp-eyebrow">Действующие правила</span><b>${v?`${esc(p?.name||c.rule_preset_name||'Пресет правил')} · v${esc(p?.number||c.rule_version_number||'?')}`:'Текущие правила кампании'}</b>
        <span class="tiny muted">${esc(assignmentModes[c.rule_mode||p?.mode||'auto'])}${p?.config?.schedule?.timezone?' · '+esc(p.config.schedule.timezone):''}</span>
        <a class="btn sm line" href="#rulepresets/${esc(c.campaign_id)}">${v?'Заменить пресет':'Выбрать пресет'}</a></div>`;
    }

    SCREENS.rulepresets=async(target,mount,alive)=>{
      setTitle('Пресеты правил','стратегии автопилота');
      const data=await readList();if(!alive())return;
      launchFlow=target==='launch';
      const launch=launchFlow?ui.getLaunchDraft?.():null;
      let eligible=[],eligibilityError='';
      if(launchFlow&&launch?.campaign&&launch?.account&&launch?.ads?.length){
        try{const params=new URLSearchParams({campaign_id:launch.campaign,account:launch.account,ad_accounts:launch.ads.join(',')});const r=await api('/api/fb/launch-rule-options?'+params);eligible=r.presets||[];}
        catch(e){eligibilityError=e.message;}
        if(!alive())return;
      }
      let tab='mine',query='',geo='',vertical='';
      const presets=data.presets||[];
      function draw(){
        const shown=presets.filter(p=>tab==='archive'?!!p.archived_at:!p.archived_at&&(tab==='team'?['team','shared'].includes(p.visibility):String(p.owner_id)===uid()||(!getMe()?.user&&editable(p))))
          .filter(p=>!query||p.name.toLowerCase().includes(query.toLowerCase()))
          .filter(p=>!geo||(versionOf(p)?.config?.context?.geos||[]).includes(geo))
          .filter(p=>!vertical||versionOf(p)?.config?.context?.vertical===vertical);
        const geos=[...new Set(presets.flatMap(p=>versionOf(p)?.config?.context?.geos||[]))].sort();
        mount(`<div class="rp-shell rp-library">${nav()}
          ${launchFlow?`<div class="rp-notice"><b>Правила для нового запуска · Keitaro #${esc(launch?.campaign||'не выбрана')}</b><p>Выберите пресет и вернитесь к запуску. Уже работающие кампании сохранят свои правила.</p><a class="rp-link" href="#launch">Вернуться к запуску: креативы и настройки сохранены →</a>${eligibilityError?`<p class="bad-t">${esc(eligibilityError)}</p>`:''}</div>`:target?`<div class="rp-notice">Выбираете правила для кампании <b>${esc((data.campaigns||[]).find(c=>String(c.campaign_id)===String(target))?.name||target)}</b>. Сначала откройте нужный пресет.</div>`:''}
          <div class="rp-heading"><h1>Выберите пресет</h1><p class="small muted">${launchFlow?'Выбор действует только для подготовленного запуска. Изменить пороги можно кнопкой «Изменить правила».':'Готовые правила: применить к кампаниям. Другие пороги: «Изменить правила».'}</p></div>
          <div class="rp-toolbar"><a class="btn" href="#rulepreset/new">＋ Создать пресет</a><a class="rp-link" href="#rulelimits">Разрешения и лимиты</a></div>
          <label class="sr-only" for="rp-search">Поиск по названию</label><input class="inp" id="rp-search" value="${esc(query)}" data-input="rpsearch" placeholder="Найти пресет по названию">
          <div class="rp-subnav" role="group" aria-label="Доступность пресетов">${[['mine','Мои'],['team','Командные'],['archive','Архив']].map(([v,l])=>`<button class="${tab===v?'on':''}" data-act="rptab" data-v="${v}">${l}</button>`).join('')}</div>
          <details class="rp-filters" ${geo||vertical?'open':''}><summary>Фильтры по ГЕО и вертикали${geo||vertical?' · включены':''}</summary><div class="rp-grid"><label class="rp-field">ГЕО<select class="inp" data-change="rpgeo">${opt({'':'Все ГЕО',...Object.fromEntries(geos.map(g=>[g,g]))},geo)}</select></label><label class="rp-field">Вертикаль<select class="inp" data-change="rpvertical">${opt({'':'Все вертикали',...verticals},vertical)}</select></label></div></details>
          ${(data.launch_defaults||[]).length?`<details class="card"><summary>Правила будущих запусков (${data.launch_defaults.length})</summary>${data.launch_defaults.map(d=>`<div class="rp-summary-row"><div><b>${esc(d.preset_name||'Сохранённые правила')} · v${esc(d.number||'?')}</b><p class="tiny muted">${d.keitaro_campaign_id?'Keitaro #'+esc(d.keitaro_campaign_id):esc(contextText(d.context))}</p></div><button class="btn line sm" data-act="rpdefaultremove" data-id="${esc(d.id)}">Убрать выбор по умолчанию</button></div>`).join('')}</details>`:''}
          <div class="rp-list">${shown.map(p=>{const v=versionOf(p),cfg=v?.config||{},draft=p.has_draft||p.draft,availability=eligible.find(x=>String(x.id)===String(p.id));
              return `<article class="card rp-preset"><div class="row"><span class="rp-eyebrow">${['team','shared'].includes(p.visibility)?'Командный':'Личный'}${p.archived_at?' · Архив':''}</span><span class="pill ${v?'acc':'gray'}">${v?'v'+esc(v.number):'Черновик'}</span></div>
              <a class="rp-card-title" href="#rulepreset/${esc(p.id)}${target&&!launchFlow?'/assign/'+esc(target):''}">${esc(p.name)} <span aria-hidden="true">↗</span></a>
              <span class="small muted">${esc(contextText(cfg.context))}</span>${plainRules(cfg)}
              <span class="rp-usage">${p.usage_count?`Выбран для кампаний: ${F.int(p.usage_count)}`:'Пока не применяется к кампаниям'}${draft?' · Есть несохранённые в версию настройки':''}</span>
              <div class="rp-card-actions">${v&&!p.archived_at?(launchFlow?`<button class="btn" data-act="rplaunchchoose" data-id="${esc(v.id)}" ${availability?.launch_eligible===true?'':'disabled'}>Выбрать для нового запуска</button>${availability?.launch_errors?.length?messages(availability.launch_errors,'bad'):availability?.launch_eligible!==true?'<span class="tiny muted">Выберите кампанию и кабинет в форме запуска, чтобы проверить доступность.</span>':''}`:`<a class="btn" href="#rulepreset/${esc(p.id)}/assign${target?'/'+esc(target):''}">${target?'Выбрать для этой кампании':'Применить к кампаниям'}</a>`):''}${p.archived_at?`<a class="btn line" href="#rulepreset/${esc(p.id)}">Открыть архивный пресет</a>`:editable(p)?`<a class="btn line" href="#rulepreset/${esc(p.id)}/edit">Изменить правила</a>`:`<a class="btn line" href="#rulepreset/new/clone/${esc(p.id)}">Создать свою копию</a>`}</div><a class="rp-link" href="#rulepreset/${esc(p.id)}">Подробности и история →</a></article>`;
          }).join('')||`<div class="card rp-empty"><b>${query||geo||vertical?'По этим фильтрам ничего нет':tab==='archive'?'Архив пуст':tab==='team'?'Командных пресетов пока нет':'У вас пока нет личных пресетов'}</b><p class="small muted">${query||geo||vertical?'Измените запрос или снимите фильтры.':'Создайте свой пресет или скопируйте действующие правила кампании.'}</p>${!query&&!geo&&!vertical&&tab==='mine'?'<a class="btn line" href="#rulepreset/new">Создать пресет</a>':''}</div>`}</div><p class="tiny muted">Сохранение версии не меняет правила уже работающих кампаний. Последний шаг: проверить изменения и нажать «Применить».</p></div>`);
        getHandlers().rptab=(ds)=>{tab=ds.v;draw();};
        getHandlers().rplaunchchoose=ds=>{const p=eligible.find(p=>String(p.latest_version?.id)===String(ds.id));if(p?.launch_eligible===true&&ui.getLaunchDraft?.().campaign===launch?.campaign)ui.selectLaunchRule?.(ds.id);else toast('Пресет недоступен. Вернитесь к запуску и проверьте кампанию и кабинет.','bad');};
        getHandlers().rpgeo=v=>{geo=v;draw();};getHandlers().rpvertical=v=>{vertical=v;draw();};
        getHandlers().rpsearch=(v,el)=>{query=v;const start=el.selectionStart;draw();const input=$('#rp-search');input.focus();try{input.setSelectionRange(start,start);}catch(e){/* old webview */}};
        getHandlers().rpdefaultremove=async(ds,button)=>{if(!await confirmBox('Убрать эти правила по умолчанию для будущих запусков? Уже назначенные кампании сохранят свои версии.'))return;await run(button,alive,async()=>{await api('/api/fb/rule-defaults/'+encodeURIComponent(ds.id),{method:'DELETE'});data.launch_defaults=(data.launch_defaults||[]).filter(d=>String(d.id)!==String(ds.id));if(alive()){toast('Выбор по умолчанию снят','good');draw();}});};
      }
      draw();
    };

    SCREENS.rulepreset=async(arg,mount,alive)=>{
      const [id='new',page='',target='',versionId='']=arg.split('/');
      const [library,detail]=await Promise.all([readList(),id==='new'?Promise.resolve(null):api('/api/fb/rule-presets/'+encodeURIComponent(id))]);
      if(!alive())return;
      if(id==='new'){newScreen(library,mount,alive,page==='clone'?target:'');return;}
      const p=detailPreset(detail),versions=detail.versions||[],latest=versionOf(p)||versions[0];
      setTitle(p.name,'пресет правил');
      if(page==='assign'){assignmentScreen(p,versions.find(v=>String(v.id)===versionId)||latest,library,target,mount,alive);return;}
      if(page==='edit'){editorScreen(p,detail,library,mount,alive);return;}
      if(page==='history'){historyScreen(p,versions,mount);return;}
      const cfg=latest?.config||detail.draft?.config||{};
      const hasDraft=detail.draft&&(!latest||JSON.stringify(detail.draft.config)!==JSON.stringify(latest.config));
      mount(`<div class="rp-shell">${back('rulepresets','Пресеты правил')}<article class="card rp-detail"><div class="row"><span class="rp-eyebrow">${['team','shared'].includes(p.visibility)?'Командный пресет':'Личный пресет'}</span><span class="pill ${p.archived_at?'gray':'acc'}">${p.archived_at?'В архиве':latest?'v'+esc(latest.number):'Черновик'}</span></div><h1>${esc(p.name)}</h1><p class="small muted">${esc(contextText(cfg.context))}</p><p>${esc(ruleSummary(cfg))}</p><span class="small muted">Используют ваших кампаний: ${F.int(p.usage_count||0)}</span>${hasDraft?'<div class="rp-notice">Есть сохранённый черновик. Работающие кампании продолжают использовать назначенные им версии.</div>':''}${buttons(`${editable(p)?`<a class="btn" href="#rulepreset/${esc(id)}/edit">${latest?'Изменить правила':'Продолжить черновик'}</a>`:''}${latest&&!p.archived_at?(launchFlow?'<button class="btn line" data-act="rplaunchdetail">Выбрать для нового запуска</button>':`<a class="btn ${editable(p)?'line':''}" href="#rulepreset/${esc(id)}/assign">Назначить кампаниям</a>`):''}<button class="btn line" data-act="rpclone">Сделать копию</button>`)}</article>
        ${overview(cfg)}<div class="rp-actions"><a class="btn line" href="#rulepreset/${esc(id)}/history">История версий</a>${editable(p)?`<button class="btn line" data-act="rparchive">${p.archived_at?'Восстановить':'В архив'}</button>`:''}</div><p class="tiny muted">Архивирование скрывает пресет из новых назначений. Кампании сохраняют назначенную версию.</p></div>`);
      getHandlers().rpclone=()=>go(`rulepreset/new/clone/${id}`);
      getHandlers().rplaunchdetail=(_,button)=>run(button,alive,async()=>{
        const launch=ui.getLaunchDraft?.();
        if(!launch?.campaign||!launch?.account||!launch?.ads?.length)throw new Error('Вернитесь к запуску и выберите кампанию и кабинет.');
        const params=new URLSearchParams({campaign_id:launch.campaign,account:launch.account,ad_accounts:launch.ads.join(',')});
        const r=await api('/api/fb/launch-rule-options?'+params),choice=(r.presets||[]).find(x=>String(x.latest_version?.id)===String(latest?.id));
        if(!choice||choice.launch_eligible!==true)throw new Error(choice?.launch_errors?.join('. ')||'Пресет недоступен для этого запуска. Измените правила или выберите другой пресет.');
        if(alive())ui.selectLaunchRule?.(latest.id);
      });
      getHandlers().rparchive=async(_,b)=>{if(!await confirmBox(p.archived_at?'Вернуть пресет в библиотеку?':'Убрать пресет в архив? Назначенные кампании сохранят свои правила.'))return;await run(b,alive,async()=>{await api(`/api/fb/rule-presets/${encodeURIComponent(id)}/archive`,{body:{archived:!p.archived_at}});if(alive())go(`rulepreset/${id}`);});};
    };

    function overview(cfg){
      return `<div class="card rp-overview"><h2>Как будут работать правила</h2>${plainRules(cfg)}${cfg.thresholds?.profit_hold_enabled?'<p class="small muted">Возврат после паузы ROI требует двух проверок с положительной прибылью с интервалом от 10 минут.</p>':''}<div class="rp-summary-row"><b>Проверки</b><span>Каждые ${esc(cfg.schedule?.check_minutes||30)} мин · ${esc(cfg.schedule?.timezone||'Часовой пояс не указан')}</span></div></div>`;
    }

    async function run(button,alive,work){
      if(button?.disabled)return;
      if(button)button.disabled=true;
      try{await work();}catch(e){if(alive())toast(e.message,'bad');}
      finally{if(alive()&&button)button.disabled=false;}
    }

    function newScreen(library,mount,alive,cloneId=''){
      setTitle('Создать пресет','сначала выберите основу');
      const copied=(library.presets||[]).find(p=>String(p.id)===String(cloneId));
      mount(`<div class="rp-shell">${back('rulepresets','Все пресеты')}${steps(0)}<div class="rp-heading"><h1>Создайте свой пресет</h1><p class="muted small">Дайте правилам название. Можно начать с базовых настроек или взять правила работающей кампании.</p></div><div class="card"><label class="rp-field">Как назвать пресет<input class="inp" id="rp-name" maxlength="120" value="${esc(copied?'Копия · '+copied.name:'')}" placeholder="Например: UZ · Нутра · ROI 72ч"></label><label class="rp-field">С каких правил начать<select class="inp" id="rp-source"><option value="new">Базовые настройки · настрою под себя</option><optgroup label="Взять правила своей кампании">${(library.campaigns||[]).map(c=>`<option value="campaign:${esc(c.campaign_id)}">${esc(c.name||c.campaign_id)}</option>`).join('')}</optgroup><optgroup label="Скопировать готовый пресет">${(library.presets||[]).filter(p=>!p.archived_at&&versionOf(p)).map(p=>`<option value="preset:${esc(p.id)}" ${String(p.id)===String(cloneId)?'selected':''}>${esc(p.name)}</option>`).join('')}</optgroup></select></label>${owner()||library.capabilities?.can_manage_shared?'<details class="rp-secondary"><summary>Кто сможет использовать пресет</summary><label class="rp-field">Доступ<select class="inp" id="rp-visibility"><option value="private">Только я</option><option value="shared">Вся команда</option></select></label></details>':''}<p class="small muted">На следующем шаге настроим остановки, возврат и копирование. К кампаниям правила применяются после итоговой проверки.</p><button class="btn" data-act="rpcreate">Продолжить к правилам</button><a class="rp-link" href="#rulelimits">Посмотреть разрешения на копии и удаление →</a></div></div>`);
      getHandlers().rpcreate=async(_,button)=>run(button,alive,async()=>{
        const name=$('#rp-name').value.trim();if(!name)throw new Error('Введите название пресета');
        const source=$('#rp-source').value||'new',body={name};
        if(owner()||library.capabilities?.can_manage_shared)body.visibility=$('#rp-visibility').value||'private';
        if(source.startsWith('campaign:'))body.from_campaign_id=source.slice(9);
        else if(source.startsWith('preset:'))body.clone_id=source.slice(7);
        else body.config=copy(library.capabilities?.default_config||library.defaults?.config||library.defaults);
        const r=await api('/api/fb/rule-presets',{body});if(alive())go(`rulepreset/${detailPreset(r).id}/edit`);
      });
    }

    const thresholdFields={
      spend_no_leads:['Расход без результатов',0.01,'money'],max_cpl:['Предельная стоимость результата',0.01,'money'],min_leads_before_eval:['Минимум результатов для оценки стоимости',1,'int'],day_spend_no_leads:['Расход за день без результатов',0.01,'money'],
      leads_without_approve:['Лидов без апрува для остановки',1,'int'],wait_days_no_approve:['Ожидать апрув, полных дней',1,'int'],profit_hold_min_leads:['Начать ожидание ROI после результатов',1,'int'],profit_hold_hours:['Длительность паузы ROI, часов',1,'int'],
      wait_days_copies_failed:['Ожидание неудачных копий, дней',1,'int'],max_test_copies:['Предельное число тестовых копий',1,'int'],max_unprofitable_streak:['Подряд неудачных копий',1,'int'],budget_min:['Минимальный бюджет копии',0.01,'money'],budget_max:['Максимальный бюджет копии',0.01,'money'],target_cpl:['Целевая стоимость результата',0.01,'money']};
    const scalingFields={copies_per_run:['Копий за проход',1],copy_budget:['Бюджет копии',0.01],min_results:['Минимум результатов источника',1],min_roi:['Минимальный ROI источника, %',0.1],cooldown_hours:['Интервал между копиями, часов',0.5],max_copies_24h:['Копий за последние 24 часа',1],max_active_adsets:['Активных адсетов максимум',1],max_total_budget:['Общий предел дневных бюджетов',0.01]};
    const scheduleFields={midnight:'Возвращать адсеты в работу',copies:'Создавать копии',review:'Проверять ожидания',deletions:'Удалять после ожидания'};

    function editorScreen(p,detail,library,mount,alive){
      if(!editable(p)){mount(`<div class="rp-shell">${back('rulepreset/'+p.id)}<div class="card">Этот пресет доступен для просмотра. Создайте свою копию для изменения правил.</div></div>`);return;}
      const last=versionOf(p)||detail.versions?.[0],draft=detail.draft||{};
      let revision=draft.revision||0,working={name:draft.name||p.name,config:copy(draft.config||last?.config||library.capabilities?.default_config||library.defaults?.config||library.defaults)},staleLocal=null;
      const localKey=`rule-draft.${uid()}.${p.id}`;
      try{const local=JSON.parse(pref(localKey,'null'));if(local&&local.revision===revision)working=local.working;else if(local?.working)staleLocal=local;}catch(e){/* malformed local draft */}
      let dirty=false,busy=false,preview=null,formError=null,rendered=false;
      const expanded=new Set();
      const previewTargets=new Set();
      const config=working.config,limits=detail.limits||library.capabilities?.limits||{};
      for(const section of ['context','thresholds','rule_modes','schedule','scaling'])config[section] ||= {};
      const currency=()=>config.context.currency||'USD';
      const store=()=>{dirty=true;setPref(localKey,JSON.stringify({revision,working}));const n=$('#rp-draft-status');if(n)n.textContent='Изменения сохранены на этом устройстве. Сохраните черновик для доступа с другого.';};
      const field=(path,label,type='number',step=1,hint='')=>{const [s,k]=path.split('.'),v=config[s]?.[k];return `<label class="rp-field">${esc(label)}${type==='select'?`<select class="inp" data-change="rpfield" data-path="${esc(path)}">${hint}</select>`:`<input class="inp" data-input="rpfield" data-path="${esc(path)}" type="${type==='number'?'text':type}" ${type==='number'?`inputmode="${step===1?'numeric':'decimal'}"`:''} value="${esc(v??'')}" ${type==='number'?`data-numeric="1" data-integer="${step===1?'1':'0'}"`:''}>`}${hint&&type!=='select'?`<span class="tiny muted">${esc(hint)}</span>`:''}</label>`;};
      const numeric=(section,key)=>{const f=thresholdFields[key]||scalingFields[key];return field(section+'.'+key,f[0]+(f[2]==='money'||['copy_budget','max_total_budget'].includes(key)?' · '+currency():''),'number',f[1]);};
      const mode=(key,description)=>{
        const deletion=['delete_stopped','expired_copies','roi_expired'].includes(key),copyBlocked=key==='copy'&&limits.allow_copy===false;
        const blocked=(m)=>deletion&&(m==='auto'&&limits.allow_auto_delete===false||['auto','confirm'].includes(m)&&limits.allow_delete===false)||copyBlocked&&['auto','confirm'].includes(m);
        return `<div class="rp-rule"><div><b class="small">${esc(ruleLabels[key])}</b><p class="tiny muted">${esc(description)}</p>${deletion&&limits.allow_auto_delete===false?'<p class="tiny muted">Автоудаление не разрешено владельцем.</p>':''}${copyBlocked?'<p class="tiny muted">Копирование пока не разрешено владельцем.</p>':''}</div><label class="rp-field"><span>Что делать</span><select class="inp" aria-label="${esc(ruleLabels[key])}: действие" data-change="rpfield" data-path="rule_modes.${key}">${Object.entries(modes).map(([value,label])=>`<option value="${value}" ${value===(config.rule_modes[key]||'off')?'selected':''} ${blocked(value)?'disabled':''}>${label}${blocked(value)?' · нужно разрешение':''}</option>`).join('')}</select></label></div>`;
      };
      const section=(title,subtitle,body,open=false)=>`<details class="card rp-section" data-rp-section="${esc(title)}" ${(rendered?expanded.has(title):open)?'open':''}><summary><span><b>${title}</b><small>${subtitle}</small></span></summary><div class="rp-section-body">${body}</div></details>`;
      function draw(){
        if(rendered){expanded.clear();$$('[data-rp-section]',view).filter(el=>el.open).forEach(el=>expanded.add(el.dataset.rpSection));}
        setTitle('Настроить правила',working.name);
        const locked=(config.scaling.enabled&&limits.allow_copy===false)||(['delete_stopped','roi_expired','expired_copies'].some(k=>config.rule_modes[k]==='auto')&&limits.allow_auto_delete===false);
        const stop=`<div class="rp-rule-card">${mode('stop_no_results','Если лидов ещё нет, остановить адсет после указанного расхода.')}${numeric('thresholds','spend_no_leads')}</div><div class="rp-rule-card">${mode('stop_cpl',config.thresholds.keep_profitable_over_cpl===false?'Остановить дорогой адсет независимо от прибыли. До снижения общей стоимости ниже предела возврат запрещён.':'Остановить дорогой адсет. Адсет с подтверждённой прибылью продолжит работу.')}<div class="rp-grid">${numeric('thresholds','max_cpl')}${config.thresholds.min_leads_before_eval!==undefined?numeric('thresholds','min_leads_before_eval'):''}</div><label class="rp-check rp-toggle"><input type="checkbox" data-change="rpfield" data-path="thresholds.keep_profitable_over_cpl" ${config.thresholds.keep_profitable_over_cpl!==false?'checked':''}><span><b>Сохранять прибыльные адсеты при дорогом CPL</b><small>Выключите, чтобы предел стоимости действовал для всех адсетов</small></span></label></div><details class="rp-extra"><summary>Дополнительно: расход за день без лидов</summary>${mode('day_stop','Остановить до следующего разрешённого возврата, если сегодня расход есть, а лидов нет.')}${numeric('thresholds','day_spend_no_leads')}</details>`;
        const roi=`<label class="rp-check rp-toggle"><input type="checkbox" data-change="rpfield" data-path="thresholds.profit_hold_enabled" ${config.thresholds.profit_hold_enabled?'checked':''}><span><b>Ждать положительный ROI</b><small>Дать время поздним апрувам и доходу</small></span></label>${config.thresholds.profit_hold_enabled?`<p class="small muted">ROI ≤ 0 означает, что подтверждённый доход ещё не покрыл расход. Пауза действует на все объявления адсета.</p><div class="rp-grid">${numeric('thresholds','profit_hold_min_leads')}${numeric('thresholds','profit_hold_hours')}</div>${mode('roi_hold','Поставить объявления на паузу после указанного числа лидов, если адсет не в плюсе.')}${mode('roi_resume','Вернуть объявления, когда прибыль подтвердится двумя проверками с интервалом не меньше 10 минут.')}${mode('roi_expired','Если срок вышел и плюса нет: удалить адсет после свежей проверки. При ошибке данных удаление откладывается.')}`:'<p class="small muted">Ожидание положительного ROI выключено. Обычные правила остановки и возврата продолжают действовать.</p>'}`;
        const extra=`${config.context.result_model==='purchase'?'<p class="small muted">Для покупок ожидание апрува не используется.</p>':`${mode('no_approve','Остановить объявления, если набрано достаточно лидов, но ещё нет апрува.')}<div class="rp-grid">${numeric('thresholds','leads_without_approve')}${numeric('thresholds','wait_days_no_approve')}</div>`}${mode('resume','Возвращать остановленные адсеты, когда пришли дополнительные лиды или появилась прибыль.')}${mode('delete_stopped','Удалять оставшиеся неэффективными адсеты после проверки и необходимого подтверждения.')}${mode('copies_failed','Останавливать объявления после серии неудачных копий.')}<div class="rp-grid">${numeric('thresholds','max_unprofitable_streak')}${numeric('thresholds','max_test_copies')}${numeric('thresholds','wait_days_copies_failed')}</div>${mode('expired_copies','Завершать ожидание неудачных копий по правилам автопилота.')}`;
        const scaling=`<label class="rp-check rp-toggle"><input type="checkbox" data-change="rpfield" data-path="scaling.enabled" ${config.scaling.enabled?'checked':''} ${limits.allow_copy===false&&!config.scaling.enabled?'disabled':''}><span><b>Создавать копии прибыльных адсетов</b><small>В пределах бюджета и разрешений владельца</small></span></label>${limits.allow_copy===false?`<div class="rp-notice warn">Копирование пока не разрешено. ${owner()?'Откройте разрешения и установите пределы расходов.':'Попросите владельца включить копирование и установить пределы расходов.'}<a class="rp-link" href="#rulelimits/${esc(p.owner_id||uid())}">Открыть разрешения →</a></div>`:''}${config.scaling.enabled?`${mode('copy','Копировать только подходящие прибыльные источники. Убыточные источники на паузе не копируются.')}<div class="rp-grid">${Object.keys(scalingFields).map(k=>numeric('scaling',k)).join('')}</div>`:'<p class="small muted">Новые копии по этому пресету создаваться не будут.</p>'}`;
        const passport=`<div class="rp-grid">${field('context.geos','Страны · например UZ, US','text')}${field('context.vertical','Вертикаль','select',1,opt(verticals,config.context.vertical))}${field('context.result_model','Что считаем результатом','select',1,opt(models,config.context.result_model))}${field('context.currency','Валюта порогов','select',1,opt({USD:'Доллары · USD',...(config.context.currency&&config.context.currency!=='USD'?{[config.context.currency]:config.context.currency}:{})},config.context.currency))}${field('context.budget_mode','Где задан бюджет','select',1,opt({any:'Определить по кампании',ABO:'В адсете · ABO',CBO:'В кампании · CBO'},config.context.budget_mode))}</div><p class="tiny muted">Пустой список стран означает все страны. Денежные правила сейчас поддерживают USD; копирование: бюджеты адсетов ABO.</p>`;
        const schedule=`${field('schedule.timezone','Часовой пояс','select',1,opt({[config.schedule.timezone]:config.schedule.timezone,'Europe/Samara':'Самара · UTC+4','Europe/Moscow':'Москва · UTC+3','UTC':'UTC'},config.schedule.timezone))}<div class="rp-grid">${Object.entries(scheduleFields).map(([key,label])=>field('schedule.'+key,label,'time')).join('')}</div>${field('schedule.check_minutes','Как часто проверять · минут','number',1)}<p class="tiny muted">Пустое время отключает соответствующее плановое действие. Уже начатые паузы сохранят исходный срок.</p>`;
        mount(`<div class="rp-shell rp-editor">${back('rulepresets','Все пресеты')}${steps(0)}<div class="rp-heading"><h1>Настройте правила</h1><p class="small muted">Укажите, когда останавливать рекламу и что делать дальше. Изменения начнут действовать, когда вы нажмёте «Применить» на последнем шаге.</p></div>${formError?messages([formError.message],'bad'):''}${locked?`<div class="rp-notice warn">Для сохранения этих правил нужны дополнительные разрешения на копирование или автоудаление. Установите разрешения или выключите соответствующее действие.<a class="rp-link" href="#rulelimits/${esc(p.owner_id||uid())}">Настроить разрешения →</a></div>`:''}${staleLocal?'<div class="rp-notice warn">На другом устройстве уже сохранены более свежие настройки. Ваша локальная копия тоже сохранена.<button class="btn line sm" data-act="rprecoverlocal">Вернуть мою локальную копию</button></div>':''}<fieldset class="rp-form" id="rp-form" ${busy?'disabled':''}><label class="rp-field">Название пресета<input class="inp" id="rp-editor-name" maxlength="120" data-input="rpname" value="${esc(working.name)}"></label><div class="card rp-live-summary"><b>Этот пресет будет работать так</b><div id="rp-plain-summary">${plainRules(config)}</div></div>
          ${section('Когда останавливать рекламу','Нет лидов или лид обходится слишком дорого',stop,true)}
          ${section('Ожидание прибыли и возврат',config.thresholds.profit_hold_enabled?`После ${F.int(config.thresholds.profit_hold_min_leads)} лидов · пауза ${F.int(config.thresholds.profit_hold_hours)} ч`:'Ожидание ROI выключено',roi,!!config.thresholds.profit_hold_enabled)}
          ${section('Копирование прибыльных адсетов',config.scaling.enabled?'Копирование включено':'Копирование выключено',scaling)}
          ${section('Другие правила возврата и удаления','Без апрува, остановленные адсеты и неудачные копии',extra)}
          ${section('Страны и тип рекламы',esc(contextText(config.context)),passport)}
          ${section('Расписание',`${esc(config.schedule.timezone)} · каждые ${esc(config.schedule.check_minutes)} мин`,schedule)}
          <details class="card rp-secondary"><summary>Проверить правила без применения</summary><p class="small muted">Можно заранее посмотреть решения по сохранённой статистике. Кампании это не изменит.</p><details><summary>Выбрать кампании для пробной проверки · <span id="rp-test-count">${previewTargets.size}</span></summary><div class="rp-campaign-list">${(library.campaigns||[]).map(c=>`<label class="rp-target"><input type="checkbox" data-act="rptesttarget" data-id="${esc(c.campaign_id)}" ${previewTargets.has(String(c.campaign_id))?'checked':''}><span><b class="small">${esc(c.name||c.campaign_id)}</b></span></label>`).join('')}</div></details><button class="btn line" data-act="rpcheck">Проверить правила</button></details>
          ${preview?`<section class="card"><h2>Результат пробной проверки</h2>${previewContent(preview)}</section>`:''}
          <div class="rp-draft-tools"><button class="rp-text-button" data-act="rpdraft">Сохранить черновик и продолжить позже</button><span class="tiny muted" id="rp-draft-status">${dirty?'Есть изменения на этом устройстве':last?'Редактируете сохранённые правила':'Настраиваете новый пресет'}</span></div><div class="card rp-save"><button class="btn" data-act="rpsave">${launchFlow?'Сохранить и вернуться к выбору для запуска':'Далее: выбрать кампании'}</button><span class="tiny muted">${launchFlow?'Текущие кампании сохранят свои правила. Новый запуск подтвердите в форме залива.':'Применение к рекламе: на последнем шаге.'}</span></div></fieldset></div>`);
        rendered=true;
        if(config.context.result_model&&config.context.result_model!=='lead_to_sale'){
          const toggle=$('[data-path="thresholds.profit_hold_enabled"]',view);
          if(toggle){toggle.disabled=true;toggle.closest('label').insertAdjacentHTML('afterend','<p class="small muted">Ожидание апрува и ROI сейчас доступно для модели «Лид → апрув». Для выбранной модели используйте правила стоимости результата.</p>');}
        }
        if(formError&&/^[a-z_]+\.[a-z_]+$/.test(formError.field||'')){const el=$(`[data-path="${formError.field}"]`,view);if(el){el.setAttribute('aria-invalid','true');const section=el.closest('details');if(section)section.open=true;el.focus();}}
        const h=getHandlers();
        h.rprecoverlocal=()=>{working.name=staleLocal.working.name;for(const section of ['context','thresholds','rule_modes','schedule','scaling'])config[section]=copy(staleLocal.working.config[section]||{});staleLocal=null;store();draw();};
        h.rpname=v=>{working.name=v;store();};
        h.rptesttarget=(ds,el)=>{el.checked?previewTargets.add(String(ds.id)):previewTargets.delete(String(ds.id));const n=$('#rp-test-count');if(n)n.textContent='Выбрано: '+previewTargets.size;};
        h.rpfield=(value,el)=>{const [section,key]=el.dataset.path.split('.');let v=el.type==='checkbox'?el.checked:value;
          if(section==='context'&&key==='geos')v=String(value).toUpperCase().split(/[\s,;]+/).filter(Boolean);
          else if(section==='context'&&key==='currency')v=String(value).toUpperCase();
          else if(el.dataset.numeric){v=String(value).trim().replace(',','.');if(v!==''&&Number.isFinite(Number(v)))v=Number(v);}
          else if(section==='schedule'&&key!=='timezone'&&key!=='check_minutes'&&!value)v=null;
          config[section][key]=v;
          if(section==='context'&&key==='result_model'&&v!=='lead_to_sale'){
            config.rule_modes.no_approve='off';config.thresholds.profit_hold_enabled=false;
            toast('Для этой модели отключено ожидание апрува и ROI. Остальные пороги сохранены.');
          }
          store();
          const summary=$('#rp-plain-summary');if(summary)summary.innerHTML=plainRules(config);
          if(section==='context'&&['result_model','currency'].includes(key)||section==='scaling'&&key==='enabled'||section==='thresholds'&&['profit_hold_enabled','keep_profitable_over_cpl'].includes(key))draw();
        };
        const payload=()=>({name:working.name.trim(),config:copy(config),revision});
        const action=async(button,fn)=>{if(busy)return;busy=true;formError=null;const el=$('#rp-form');if(el)el.disabled=true;await run(button,alive,async()=>{try{await fn();}catch(e){if(alive()){formError={message:e.message,field:e.field};draw();}throw e;}});busy=false;if(alive()&&$('#rp-form'))$('#rp-form').disabled=false;};
        h.rpdraft=(_,button)=>action(button,async()=>{const r=await api(`/api/fb/rule-presets/${encodeURIComponent(p.id)}/draft`,{method:'PATCH',body:payload()});revision=r.draft?.revision??r.revision??revision+1;dirty=false;setPref(localKey,JSON.stringify({revision,working}));if(alive()){toast('Черновик сохранён','good');$('#rp-draft-status').textContent='Черновик сохранён. Работающие кампании продолжают использовать прежнюю версию.';}});
        h.rpcheck=(_,button)=>action(button,async()=>{const body={...payload(),campaign_ids:[...previewTargets]};delete body.name;const r=await api(`/api/fb/rule-presets/${encodeURIComponent(p.id)}/preview`,{body});if(alive()){preview=r;draw();}});
        h.rpsave=(_,button)=>action(button,async()=>{const r=await api(`/api/fb/rule-presets/${encodeURIComponent(p.id)}/versions`,{body:payload()});setPref(localKey,'null');if(alive()){const v=r.version||r.preset?.latest_version;if(launchFlow){toast('Правила сохранены. Проверьте их для нового запуска.','good');go('rulepresets/launch');}else{toast('Правила сохранены. Теперь выберите кампании.','good');go(`rulepreset/${p.id}/assign/${v?'/'+v.id:''}`);}}});
      }
      draw();
    }

    function fieldTitle(path){const [section,key]=String(path).split('.');return thresholdFields[key]?.[0]||scalingFields[key]?.[0]||ruleLabels[key]||scheduleFields[key]||({geos:'ГЕО',vertical:'Вертикаль',result_model:'Модель результата',currency:'Валюта',budget_mode:'Бюджетная схема',enabled:'Масштабирование',profit_hold_enabled:'Ожидание положительного ROI',keep_profitable_over_cpl:'Сохранять прибыльные при дорогом CPL',timezone:'Часовой пояс',check_minutes:'Интервал проверок'}[key])||path;}
    const valueText=(v)=>Array.isArray(v)?v.join(', ')||'Все':typeof v==='boolean'?(v?'Включено':'Выключено'):modes[v]||assignmentModes[v]||models[v]||verticals[v]||readable(v);
    function actionsContent(actions){
      const labels={stop_ad:'Пауза всех объявлений адсета',stop_adset:'Пауза адсета',stop_campaign:'Пауза кампании',start_ad:'Возврат объявлений',start_adset:'Возврат адсета',delete_adset:'Удаление адсета',copy_adset:'Создание копии'};
      return actions?.length?`<div class="rp-preview-actions">${actions.map(a=>`<div class="rp-change"><b>${esc(labels[a.action]||a.action||'Решение')} · ${esc(a.adset_id||'')}</b><span>${esc(a.reason||'')}</span>${a.snapshot_at?`<span>Снимок проверки: ${esc(date(/[Zz]|[+-]\d\d:?\d\d$/.test(a.snapshot_at)?a.snapshot_at:a.snapshot_at+'+03:00'))} · Самара</span>`:''}</div>`).join('')}</div>`:'<p class="tiny muted">На имеющихся снимках подходящих действий не найдено. Это не заменяет свежую проверку статистики.</p>';
    }
    function previewContent(r){
      const targets=r.targets||[];
      return `${r.statistics_source==='latest_journal'?'<div class="rp-notice">Воспроизведение решений по последним сохранённым проверкам. Не прогноз прибыли. Перед исполнением нужны свежие данные.</div>':''}${r.valid===true?'<p class="up">Настройки прошли проверку. Для назначения сохраните версию.</p>':''}${r.message?`<p class="small">${esc(r.message)}</p>`:''}${messages(r.errors,'bad')}${messages(r.warnings)}${r.actions?actionsContent(r.actions):''}${r.can_apply===false&&r.valid===undefined&&!r.errors?.length?'<p class="down">Применение пока недоступно. Проверьте совместимость и лимиты.</p>':''}${targets.length?`<div class="rp-target-results">${targets.map(t=>`<div class="rp-summary-row"><b>${esc(t.name||t.campaign_name||t.campaign_id||t.adset_id||'Кампания')}</b><span>${esc(t.action||t.reason||t.status||'Правила проверены')}</span>${t.actions?actionsContent(t.actions):''}${t.errors?messages(t.errors,'bad'):''}${t.warnings?messages(t.warnings):''}</div>`).join('')}</div>`:''}${r.changes?.length?`<h3>Что изменится</h3>${r.changes.map(change=>`<div class="rp-change">${esc(typeof change==='string'?change:change.label||fieldTitle(change.key||change.path||change.field||'Правило'))}${typeof change==='object'?`<span>${esc(valueText(change.before??change.from??'-'))} → ${esc(valueText(change.after??change.to??'-'))}</span>`:''}</div>`).join('')}`:''}${r.active_holds?.length?`<h3>Начатые паузы · ${r.active_holds.length}</h3><p class="small muted">Сроки сохранятся. Перезапуск приложения и назначение новой версии не сбросят отсчёт.</p>${r.active_holds.map(h=>`<div class="rp-change"><b>Адсет ${esc(h.adset_id||h.id||'')}</b><span>${h.profit_hold_until||h.until||h.deadline?'До '+esc(date(h.profit_hold_until||h.until||h.deadline)):'Начало паузы: '+esc(date(h.ad_paused_at?/[Zz]|[+-]\d\d:?\d\d$/.test(h.ad_paused_at)?h.ad_paused_at:h.ad_paused_at+'+03:00':null))} · Самара</span></div>`).join('')}`:''}${r.summary?`<p class="small">${esc(readable(r.summary))}</p>`:''}`;
    }

    function assignmentScreen(p,version,library,target,mount,alive){
      if(!version||p.archived_at){mount(`<div class="rp-shell">${back('rulepreset/'+p.id)}<div class="card">Для назначения нужна сохранённая версия неархивного пресета.</div></div>`);return;}
      const campaigns=library.campaigns||[],selected=new Set(target?[String(target)]:[]);
      let mode='auto',cycle='preserve',query='',preview=null,busy=false,key=null,scope='existing';
      const source=()=>({version_id:version.id,campaign_ids:[...selected],mode,cycle_handling:cycle});
      function draw(){
        const shown=campaigns.filter(c=>!query||String(c.name||c.campaign_id).toLowerCase().includes(query.toLowerCase()));
        const hidden=[...selected].filter(id=>!shown.some(c=>String(c.campaign_id)===id)).length;
        setTitle(preview?'Проверить и применить':'Выбрать кампании',p.name);
        const allShown=shown.length>0&&shown.every(c=>selected.has(String(c.campaign_id)));
        mount(`<div class="rp-shell">${back('rulepresets','Все пресеты')}${steps(preview?2:1)}<div class="rp-heading"><h1>${preview?'Проверьте изменения':'Выберите кампании'}</h1><p class="small muted">${preview?'После применения автопилот будет использовать эти правила.':'Где должен работать пресет «'+esc(p.name)+'»?'}</p></div><div class="rp-selected-preset"><div><small>Выбранный пресет</small><b>${esc(p.name)}</b><span>${esc(contextText(version.config?.context))}</span></div><a class="rp-link" href="#rulepreset/${esc(p.id)}/edit">Изменить</a></div>
          ${preview?`<section class="card rp-final-preview"><div class="row"><b>Кампаний: ${selected.size}</b><span class="pill acc">${esc(assignmentModes[mode])}</span></div>${previewContent(preview)}<p class="tiny muted">Проверка действительна до ${esc(date(preview.expires_at))} по Самаре. Перед применением права и лимиты проверяются повторно.</p><div class="rp-notice">Сроки уже начатых пауз сохранятся. ${cycle==='confirm'?'Действия по этим паузам потребуют вашего подтверждения.':'Условия действующих ожиданий сохранятся в пределах актуальных разрешений.'}</div><div class="rp-save rp-final-actions"><button class="btn" data-act="rpapply" ${preview.can_apply===false||preview.errors?.length?'disabled':''}>Применить к ${selected.size} ${campaignDative(selected.size)}</button><button class="rp-text-button" data-act="rpbacktargets">Назад к выбору кампаний</button></div></section>`:`<fieldset class="rp-form" id="rp-assignment-form" ${busy?'disabled':''}><div class="rp-destination-tabs" role="group" aria-label="Где использовать правила"><button type="button" class="${scope==='existing'?'on':''}" data-act="rpscopepick" data-v="existing" aria-pressed="${scope==='existing'}">Текущие кампании</button><button type="button" class="${scope==='future'?'on':''}" data-act="rpscopepick" data-v="future" aria-pressed="${scope==='future'}">Будущие запуски</button></div>
          ${scope==='existing'?`<label class="rp-field">Найти кампанию<input class="inp" id="rp-campaign-search" data-input="rpcampaignsearch" value="${esc(query)}" placeholder="Название кампании или ID"></label><div class="row"><button class="rp-text-button" data-act="rpselectshown">${allShown?'Снять выбор с показанных':'Выбрать все найденные'} (${shown.length})</button><b class="small" id="rp-selected">Выбрано: ${selected.size}${hidden?' · вне поиска: '+hidden:''}</b></div><div class="card rp-campaign-list">${shown.map(c=>`<label class="rp-target"><input type="checkbox" data-act="rptarget" data-id="${esc(c.campaign_id)}" ${selected.has(String(c.campaign_id))?'checked':''}><span><b class="small">${esc(c.name||c.campaign_id)}</b><small>${c.managed===0?'Автопилот выключен':'Автопилот включён'}${c.rule_version_id?' · Правила уже назначены':''}</small><small>Кабинет ${esc(c.ad_account||'-')} · ${esc(c.campaign_id)}</small></span></label>`).join('')||'<div class="rp-empty"><b>Кампаний не найдено</b><p class="small muted">Измените запрос или откройте «Кампании и автопилот», чтобы подключить кампанию.</p></div>'}</div><details class="card rp-secondary"><summary>Дополнительные настройки применения</summary><label class="rp-field">Как работать после применения<select class="inp" data-change="rpmode">${opt(assignmentModes,mode)}</select></label><p class="tiny muted">«Наблюдать» рассчитывает решения без изменений рекламы. «Пауза автопилота» приостанавливает автоматические действия, сохраняя текущие статусы рекламы.</p><label class="rp-field">Что делать с уже начатыми паузами<select class="inp" data-change="rpcycle">${opt({preserve:'Сохранить условия и сроки',confirm:'Сохранить сроки, затем спросить меня'},cycle)}</select></label></details><div class="card rp-save"><button class="btn" id="rp-preview-next" data-act="rppreview" ${selected.size?'':'disabled'}>Далее: проверить изменения</button><span class="tiny muted">${selected.size?'Сначала покажем изменения. Применение: на следующем шаге.':'Отметьте хотя бы одну кампанию выше.'}</span></div>`:`<div class="card"><label class="rp-field">Для какой кампании Keitaro<select class="inp" id="rp-default-kt"><option value="">Для подходящих по ГЕО и типу рекламы</option>${(library.keitaro_campaigns||[...new Map(campaigns.filter(c=>c.keitaro_campaign_id).map(c=>[String(c.keitaro_campaign_id),{id:c.keitaro_campaign_id,name:c.keitaro_campaign_name||c.name}])).values()]).map(c=>`<option value="${esc(c.id)}">${esc(c.name)} · #${esc(c.id)}</option>`).join('')}</select></label><p class="small muted">Эти правила будут выбраны по умолчанию в новых запусках. Работающие кампании сохранят свои настройки.</p><button class="btn" data-act="rpdefault">Сохранить для будущих запусков</button></div>`}</fieldset>`}</div>`);
        const h=getHandlers();
        h.rptarget=(ds,el)=>{el.checked?selected.add(String(ds.id)):selected.delete(String(ds.id));const n=$('#rp-selected');if(n)n.textContent='Выбрано: '+selected.size;const button=$('#rp-preview-next');if(button)button.disabled=!selected.size;};
        h.rpselectshown=()=>{shown.forEach(c=>allShown?selected.delete(String(c.campaign_id)):selected.add(String(c.campaign_id)));draw();};
        h.rpcampaignsearch=(v,el)=>{query=v;const pos=el.selectionStart;draw();const input=$('#rp-campaign-search');input.focus();try{input.setSelectionRange(pos,pos);}catch(e){/* old webview */}};
        h.rpmode=v=>{mode=v;};h.rpcycle=v=>{cycle=v;};h.rpscope=v=>{scope=v;draw();};
        h.rpscopepick=ds=>h.rpscope(ds.v);
        h.rpbacktargets=()=>{preview=null;key=null;draw();};
        h.rppreview=async(_,button)=>{if(busy)return;if(!selected.size){toast('Выберите хотя бы одну кампанию','bad');return;}busy=true;const f=$('#rp-assignment-form');if(f)f.disabled=true;await run(button,alive,async()=>{const r=await api('/api/fb/rule-assignments/preview',{body:source()});if(alive()){preview=r;key='rp-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);draw();}});busy=false;if(alive()&&$('#rp-assignment-form'))$('#rp-assignment-form').disabled=false;};
        h.rpapply=async(_,button)=>{if(busy||!preview||preview.can_apply===false||preview.errors?.length)return;busy=true;await run(button,alive,async()=>{const r=await api('/api/fb/rule-assignments',{body:{preview_id:preview.id,idempotency_key:key}});if(alive()){mount(`<div class="rp-shell">${steps(3)}<div class="card sev-good rp-success"><span class="pill good">Готово</span><h1>Правила применены</h1><b>${esc(p.name)}</b><p>Кампаний: ${Array.isArray(r.applied)?r.applied.length:Number(r.applied)||selected.size}. ${esc(assignmentModes[mode])}.</p><p class="small muted">Уже начатые паузы сохранили свои сроки. Журнал покажет фактические действия автопилота.</p><a class="btn" href="#autopilot">Посмотреть кампании</a><a class="rp-link" href="#rulepresets">К пресетам правил</a></div></div>`);toast('Правила применены','good');}});busy=false;};
        h.rpdefault=async(_,button)=>run(button,alive,async()=>{const kt=$('#rp-default-kt').value,body={version_id:version.id};if(kt)body.keitaro_campaign_id=Number(kt);else body.context=copy(version.config.context);await api('/api/fb/rule-defaults',{body});if(alive()){toast('Правила для будущих запусков сохранены','good');go('rulepreset/'+p.id);}});
      }
      draw();
    }

    function historyScreen(p,versions,mount){
      setTitle('История версий',p.name);
      mount(`<div class="rp-shell">${back('rulepreset/'+p.id,p.name)}<div class="rp-heading"><h1>Сохранённые версии</h1><p class="small muted">${launchFlow?'Для нового запуска выберите актуальную проверенную версию в библиотеке правил.':'Версии неизменяемы. Чтобы вернуть прежние правила, назначьте нужную версию через проверку.'}</p></div>${versions.map(v=>`<article class="card"><div class="row"><b>v${esc(v.number)}</b><span class="tiny muted">${esc(date(v.created_at))} · Самара</span></div><span class="small muted">${esc(contextText(v.config?.context))}</span><p class="small">${esc(ruleSummary(v.config))}</p><details><summary>Все параметры версии</summary><pre class="rp-json">${esc(JSON.stringify(v.config,null,2))}</pre></details>${!p.archived_at?(launchFlow?'<a class="btn line sm" href="#rulepresets/launch">Выбрать актуальные правила для запуска</a>':`<a class="btn line sm" href="#rulepreset/${esc(p.id)}/assign//${esc(v.id)}">Назначить v${esc(v.number)}</a>`):''}</article>`).join('')||'<div class="card">Пока нет сохранённых версий. Продолжите черновик.</div>'}</div>`);
    }

    const limitFallback={allow_auto_delete:{label:'Автоматическое удаление',type:'boolean'},allow_delete:{label:'Удаление с подтверждением',type:'boolean'},allow_copy:{label:'Создание копий',type:'boolean'},max_copy_budget:{label:'Максимальный бюджет копии',type:'number'},max_copies_per_run:{label:'Копий за проход',type:'integer'},max_copies_24h:{label:'Копий за 24 часа',type:'integer'},max_active_adsets:{label:'Активных адсетов',type:'integer'},max_total_budget:{label:'Сумма дневных бюджетов',type:'number'},min_cooldown_hours:{label:'Минимальный интервал копий, часов',type:'number'},min_check_minutes:{label:'Минимальный интервал проверок, минут',type:'integer'}};
    SCREENS.rulelimits=async(arg,mount,alive)=>{
      setTitle('Лимиты владельца','общие для всех пресетов');
      const user=arg||uid();
      const [r,caps,team]=await Promise.all([api('/api/fb/rule-limits'+(arg?'?user_id='+encodeURIComponent(arg):'')),api('/api/fb/policy-capabilities'),owner()?api('/api/team').catch(()=>({users:[]})):Promise.resolve({users:[]})]);if(!alive())return;
      const limits=r.limits||r,descriptor=caps.limit_fields||limitFallback;
      const fields=Array.isArray(descriptor)?descriptor.map(f=>[f.key,f]):Object.entries(descriptor);
      const people=(team.users||[]).filter(person=>['owner','lead','buyer'].includes(person.role));
      if(!people.some(person=>String(person.id)===String(user)))people.unshift({id:user,name:String(user)===uid()?(getMe()?.user?.name||'Мои разрешения'):'Выбранный пользователь'});
      const renderField=([key,desc])=>{const label=desc.label||limitFallback[key]?.label||key,type=desc.type||typeof limits[key];return type==='boolean'||typeof limits[key]==='boolean'?`<label class="rp-check"><input type="checkbox" data-limit="${esc(key)}" ${limits[key]?'checked':''}><span>${esc(label)}</span></label>`:`<label class="rp-field">${esc(label)}<input class="inp" type="text" inputmode="decimal" data-limit="${esc(key)}" value="${esc(limits[key]??'')}" placeholder="0: не разрешено"></label>`;};
      const copyKeys=new Set(['allow_copy','max_copy_budget','max_copies_per_run','max_copies_24h','max_active_adsets','max_total_budget','min_cooldown_hours']);
      mount(`<div class="rp-shell">${back('rulepresets','Пресеты правил')}<div class="rp-heading"><h1>Что разрешено баеру</h1><p class="small muted">Баер настраивает свои пресеты в этих пределах. Они общие для всех его кампаний и пресетов.</p></div>${owner()?`<div class="card"><label class="rp-field">Выберите участника команды<select class="inp" id="rp-limit-user" data-change="rplimituser">${people.map(person=>`<option value="${esc(person.id)}" ${String(person.id)===String(user)?'selected':''}>${esc(person.name||'Участник команды')}${person.role_label?' · '+esc(person.role_label):''}</option>`).join('')}</select></label></div>`:'<div class="rp-notice">Это ваши доступные разрешения. Для увеличения пределов обратитесь к владельцу.</div>'}<fieldset class="rp-form" id="rp-limit-form" ${owner()?'':'disabled'}><div class="card"><h2>Удаление рекламы</h2><p class="small muted">Сначала разрешите удаление с подтверждением. Автоматическое удаление включается отдельно.</p>${fields.filter(([key])=>['allow_delete','allow_auto_delete'].includes(key)).map(renderField).join('')}</div><details class="card rp-section" ${limits.allow_copy?'open':''}><summary><span><b>Копирование адсетов</b><small>${limits.allow_copy?'Разрешено в пределах ниже':'Пока запрещено · открыть настройки'}</small></span></summary><div class="rp-section-body"><p class="small muted">Для включения копий задайте бюджет, количество, общий предел и интервал. Нулевой предел запрещает действие.</p>${fields.filter(([key])=>copyKeys.has(key)).map(renderField).join('')}</div></details><div class="card"><h2>Частота проверок</h2>${fields.filter(([key])=>!copyKeys.has(key)&&!['allow_delete','allow_auto_delete'].includes(key)).map(renderField).join('')}</div>${owner()?'<div class="card rp-save"><button class="btn" data-act="rplimitsave">Сохранить разрешения</button></div>':''}</fieldset><p class="tiny muted">Новые пределы проверяются перед действиями. Бюджеты уже созданной рекламы остаются прежними.</p></div>`);
      getHandlers().rplimituser=value=>{const id=String(value||$('#rp-limit-user').value);if(/^\d+$/.test(id))go('rulelimits/'+id);};
      getHandlers().rplimitsave=async(_,button)=>run(button,alive,async()=>{const body={};$$('[data-limit]',view).forEach(el=>{const raw=el.value.trim().replace(',','.');body[el.dataset.limit]=el.type==='checkbox'?el.checked:raw===''?null:Number(raw);});await api('/api/fb/rule-limits?user_id='+encodeURIComponent(user),{method:'PATCH',body});if(alive())toast('Ограничения сохранены','good');});
    };
    return {campaignCard,contextText,ruleSummary};
  };
})();

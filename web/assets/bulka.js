(() => {
  'use strict';

  window.KTPBulka = ({api, esc, F, empty, localTime, confirmBox, view, setTitle, getMe}) => {
    const base = '/api/fb/bulka';
    const ephemeral = new Map();
    const profileNames = new Map();
    let persistent = true;
    const periods = [['today', 'Сегодня'], ['yesterday', 'Вчера'], ['7d', '7 дней'], ['14d', '14 дней']];
    const levels = [['campaign', 'Кампании'], ['adset', 'Группы объявлений'], ['ad', 'Объявления']];
    const receiptLabels = {
      preparing: 'Булка готовит план',
      prepared: 'План готов к проверке',
      submitting: 'KT Pilot отправляет подтверждение',
      submitted: 'Булка приняла подтверждение',
      unknown: 'Исход запроса пока неизвестен',
      rejected: 'Запрос отклонён',
      expired: 'Срок подтверждения истёк',
    };
    function userKey(name) {
      const me = getMe();
      return `ktp.bulka.${encodeURIComponent(me.team || '')}.${encodeURIComponent(me.user.id)}.${name}`;
    }

    function saved(name) {
      const key = userKey(name);
      if (persistent) {
        try {
          const value = JSON.parse(localStorage.getItem(key));
          ephemeral.set(key, value);
          return value;
        } catch { persistent = false; }
      }
      return ephemeral.get(key) ?? null;
    }

    function save(name, value) {
      const key = userKey(name);
      if (value === null) ephemeral.delete(key);
      else ephemeral.set(key, value);
      if (!persistent) return;
      try {
        if (value === null) localStorage.removeItem(key);
        else localStorage.setItem(key, JSON.stringify(value));
      } catch { persistent = false; }
    }

    function get(path, params) {
      const query = new URLSearchParams(params).toString();
      return api(base + path + (query ? '?' + query : ''));
    }

    function options(entries, selected) {
      return entries.map(([value, name]) =>
        `<option value="${esc(value)}" ${String(value) === String(selected) ? 'selected' : ''}>${esc(name)}</option>`
      ).join('');
    }

    function message(box, text) {
      box.innerHTML = `<p class="small muted" role="status">${esc(text)}</p>`;
    }

    function failure(box, text, error, retry, label = 'Повторить') {
      box.innerHTML = `<div class="banner bad flow-error"><b role="alert">${esc(text)}</b>
        <span>${esc(error.message)}</span>${retry ? `<button type="button" class="btn sm line">${esc(label)}</button>` : ''}</div>`;
      if (retry) box.querySelector('button').onclick = retry;
    }

    async function withProfile(mount, alive, onProfile, fixedProfile = '') {
      if (!mount('<div class="card flow-panel" id="bulka-profiles"></div><div class="stack" id="bulka-content"></div>')) return;
      const top = view.querySelector('#bulka-profiles');
      const content = view.querySelector('#bulka-content');
      message(top, 'Загружаем доступные профили Булки…');
      let accounts;
      try {
        ({accounts} = await get('/accounts'));
        if (!Array.isArray(accounts)) throw new Error('В ответе нет списка профилей.');
      } catch (error) {
        if (alive()) failure(top, 'Не удалось получить профили Булки', error, () => withProfile(mount, alive, onProfile, fixedProfile));
        return;
      }
      if (!alive()) return;
      if (!accounts.length) {
        top.innerHTML = empty('Нет доступных профилей Булки', 'Проверьте, что профиль добавлен в команду и открыт для вашего ключа.');
        return;
      }
      for (const account of accounts) profileNames.set(userKey('name.' + account.id), account.name);
      const last = saved('profile');
      if (fixedProfile && !accounts.some(a => a.id === fixedProfile && a.status === '1')) {
        message(top, 'Профиль связки сейчас недоступен.'); return;
      }
      const initial = fixedProfile || (accounts.some((a) => a.id === last) ? last : (accounts.length === 1 ? accounts[0].id : ''));
      top.innerHTML = `<label for="bulka-profile">Профиль Булки</label><select class="inp" id="bulka-profile">
        ${options([['', 'Выберите профиль'], ...accounts.map((a) => [a.id, a.name || a.id])], initial)}</select>`;
      const select = top.querySelector('select');
      if (fixedProfile) select.disabled = true;
      let selection = 0;
      const show = async () => {
        const version = ++selection;
        const isCurrent = () => alive() && version === selection && content.isConnected;
        const account = select.value;
        if (!fixedProfile) save('profile', account || null);
        content.replaceChildren();
        if (!account) return;
        try { await onProfile(content, account, isCurrent); }
        catch (error) {
          if (isCurrent()) failure(content, 'Не удалось получить данные профиля', error, show);
        }
      };
      select.onchange = show;
      await show();
    }

    function rowMetric(label, value) {
      return `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`;
    }

    function reportRows(data) {
      if (!Array.isArray(data.rows)) throw new Error('В ответе нет строк отчёта.');
      const time = data.synced_at ? `Данные обновлены ${localTime(data.synced_at)}` : 'Синхронизация пока не подтверждена';
      if (!data.rows.length) return `<div class="card">${empty('За этот период нет строк отчёта', time)}</div>`;
      const currency = data.currencies?.length === 1 ? data.currencies[0] : '';
      const amount = F.reportMoney(data.total_spend, currency, data.spend_by_currency);
      const label = data.total_spend == null ? 'Расход по валютам' : 'Расход за период';
      return `<div class="stack"><b>${label} · ${esc(amount)}</b>
        ${data.currency_note ? `<span class="small muted">${esc(data.currency_note)}</span>` : ''}
        <span class="small muted">${esc(time)}</span></div>
        <div class="list cols">${data.rows.map((r) => `<article class="card"><b>${esc(r.name || r.id)}</b>
          <dl class="bulka-metrics">${rowMetric(r.spend == null ? 'Расход по валютам' : 'Расход', F.reportMoney(r.spend, r.currency, r.spend_by_currency))}
          ${rowMetric('Клики FB', F.int(r.fb_clicks))}${rowMetric('Лиды FB', F.int(r.leads_fb))}
          ${rowMetric('Доход Keitaro', F.reportMoney(r.sale_revenue, r.revenue_currency))}
          ${rowMetric('Прибыль', r.profit == null && r.currency_note ? 'Нет расчёта' : F.reportMoney(r.profit, r.revenue_currency))}
          ${rowMetric('ROI', r.roi == null && r.currency_note ? 'Нет расчёта' : F.pct(r.roi))}</dl>
          ${r.currency_note ? `<p class="small muted">${esc(r.currency_note)}</p>` : ''}</article>`).join('')}</div>`;
    }

    async function report(mount, alive) {
      setTitle('Facebook', 'Отчёт Булки');
      await withProfile(mount, alive, async (box, account, current) => {
        box.innerHTML = `<section class="card flow-panel"><div class="launch-filters">
          <label class="stack">Период<select class="inp" id="bulka-period">${options(periods, saved('period') || '7d')}</select></label>
          <label class="stack">Группировка<select class="inp" id="bulka-level">${options(levels, saved('level') || 'campaign')}</select></label></div>
          ${getMe().can.approve ? '<button type="button" class="btn line flow-start" id="bulka-refresh">Обновить сегодня и вчера</button>' : ''}
          <div id="bulka-refresh-status" aria-live="polite"></div></section><div class="stack" id="bulka-rows"></div>`;
        const period = box.querySelector('#bulka-period'), level = box.querySelector('#bulka-level');
        const rows = box.querySelector('#bulka-rows');
        let revision = 0;
        const load = async () => {
          const version = ++revision;
          save('period', period.value);
          save('level', level.value);
          message(rows, 'Загружаем строки отчёта…');
          try {
            const data = await get('/report', {account, period: period.value, level: level.value});
            if (current() && revision === version) rows.innerHTML = reportRows(data);
          } catch (error) {
            if (current() && revision === version) failure(rows, 'Не удалось загрузить отчёт Булки', error, load);
          }
        };
        period.onchange = level.onchange = load;
        const refresh = box.querySelector('#bulka-refresh');
        if (refresh) refresh.onclick = async () => {
          const notice = box.querySelector('#bulka-refresh-status');
          refresh.disabled = true;
          message(notice, 'Обновляем статистику профиля…');
          try {
            await api(base + '/refresh', {body: {account}});
            if (current()) { message(notice, 'Булка обновила данные за сегодня и вчера.'); await load(); }
          } catch (error) {
            if (current()) failure(notice, 'Не удалось обновить статистику Булки', error);
          } finally {
            if (current()) refresh.disabled = false;
          }
        };
        await load();
      });
    }

    const wizardSessions = new Map();
    function setupDraft(makeDraft,setup) {
      const draft=makeDraft(),runtime=setup?.runtime_overrides || {};
      if (!setup) return draft;
      return Object.assign(draft,{
        account:String(setup.account),ads:setup.ad_accounts.map(String),campaign:String(setup.keitaro_campaign_id),
        preset:String(setup.preset_id),presetCampaign:String(setup.keitaro_campaign_id),adsets:runtime.adset_count || 3,
        page:String(runtime.page_id || ''),pixel:String(runtime.pixel_id || ''),
        creatives:(runtime.media_ids || []).map((id,i)=>({id,path:id,name:setup.creatives?.find(row=>row.id===id)?.name || 'Креатив из связки '+(i+1)})),
      });
    }
    async function wizard(slug, makeDraft) {
      const actorKey=userKey('');
      const {setups} = await get('/launch/setups');
      if (userKey('')!==actorKey) throw new Error('Пользователь изменился. Откройте мастер заново.');
      if (!Array.isArray(setups)) throw new Error('В ответе нет сохранённых связок.');
      const setup = slug ? setups.find(item => item.id === slug) : null;
      if (slug && !setup) throw new Error('Связка недоступна для этого пользователя.');
      const suffix = setup ? '.' + setup.id + '.' + setup.preset_id + '.' + setup.version : '';
      const key = userKey('wizard' + (setup ? '.'+encodeURIComponent(JSON.stringify([setup.id,setup.account,[...setup.ad_accounts].sort(),setup.keitaro_campaign_id,setup.preset_id,setup.version])) : ''));
      let session = wizardSessions.get(key);
      if (!session) {
        const draft = setupDraft(makeDraft,setup);
        let stored;
        try { stored = JSON.parse(localStorage.getItem(key)); } catch {}
        if (stored?.draft && Array.isArray(stored.draft.ads) && Array.isArray(stored.draft.creatives) && Array.isArray(stored.draft.pairs)) {
          const legacyEmpty=setup && !stored.draft.account && !stored.draft.campaign && !stored.draft.preset && !stored.draft.ads.length && !stored.draft.creatives.length && !stored.draft.pairs.length;
          if (!legacyEmpty) for (const field of Object.keys(draft)) if (Object.hasOwn(stored.draft,field)) draft[field]=stored.draft[field];
        } else if (!stored?.reset) {
          const previous=saved('launch-draft'+suffix);
          if (previous?.account && (!setup || previous.basis===JSON.stringify(setup))) {
            const values=previous.runtime_overrides || {};
            draft.account=String(previous.account);
            if (Array.isArray(previous.ad_accounts)) {draft.ads=previous.ad_accounts.map(String);draft.selectionCleared=!draft.ads.length;}
            if (previous.preset_id) {draft.preset=String(previous.preset_id);draft.presetCampaign=String(draft.campaign);}
            if (Number.isInteger(values.adset_count)) draft.adsets=values.adset_count;
            if (values.page_id) draft.page=String(values.page_id);
            if (values.pixel_id) draft.pixel=String(values.pixel_id);
            if (Array.isArray(values.media_ids)) draft.creatives=values.media_ids.map((id,i)=>({id,path:id,name:'Креатив из черновика '+(i+1)}));
          }
        }
        session = {draft, setup, storageKey:key, pending:stored?.pending || null, submitting:false, save(clear=false) {
          if (clear && !this.pending) Object.assign(this.draft,setupDraft(makeDraft,this.setup));
          try { localStorage.setItem(key,JSON.stringify({draft:this.draft,pending:this.pending})); } catch {}
        }};
        wizardSessions.set(key,session);
      }
      session.setup=setup;
      if (setup) {
        const draft=session.draft, base=setupDraft(makeDraft,setup);
        if (draft.account!==base.account) Object.assign(draft,{account:base.account,ads:base.ads,pairs:[],selectionCleared:false,page:base.page,pixel:base.pixel});
        if (String(draft.campaign)!==base.campaign) Object.assign(draft,{ruleVersion:'',ruleCampaign:''});
        Object.assign(draft,{campaign:base.campaign,preset:base.preset,presetCampaign:base.presetCampaign});
      }
      function request(path, opts = {}) {
        if (!path.startsWith('/api/fb/')) throw new Error('Неизвестный адрес мастера.');
        const target = new URL(path,location.origin), route = target.pathname.slice('/api/fb/'.length);
        if (route === 'campaigns' || route === 'rule-presets') return api(path,opts);
        if (route === 'accounts') return get('/accounts');
        if (route === 'presets') return get('/presets');
        if (route === 'media') {
          opts.form.append('account',session.draft.account);
          session.draft.ads.forEach(id=>opts.form.append('ad_accounts',id));
          return api(base+'/media',opts);
        }
        if (route === 'cabinets/add' || route === 'cabinets/remove') {
          const {account,ad_account}=opts.body;
          return api(base+'/cabinets/'+(route.endsWith('/add')?'claim':'release'),{body:{account,ad_account}});
        }
        const known = ['state','cabinets','ad-accounts','batches','pages','daily-limits','daily-limits/refresh','daily-limits/settings','launch-rule-options','launch'];
        if (!known.includes(route) && !/^(?:campaign|launch-plan|launch-by-request|batch)\/[A-Za-z0-9._:%-]+$/.test(route)) throw new Error('Операция мастера недоступна в Булке.');
        return api(base+'/wizard/'+route+target.search,opts);
      }
      const old = saved('launch'+suffix);
      const legacy = old?.body?.request_id ? {pending:old, key:'launch'+suffix, actorKey} : null;
      return {setup,setups,session,request,legacy};
    }

    function sameSnapshot(one,two) {
      function canonical(value) {
        if (Array.isArray(value)) return value.map(canonical);
        if (value && typeof value==='object') return Object.fromEntries(Object.keys(value).sort().map(key=>[key,canonical(value[key])]));
        return value;
      }
      return JSON.stringify(canonical(one))===JSON.stringify(canonical(two));
    }

    function resumeIntent(status, local) {
      if (status?.launch_state || status?.launch_review || status?.can_resume!==true || status.provider!=='bulka' || status.delivery_status!=='PAUSED' ||
          !Number.isInteger(status.remaining_pairs) || status.remaining_pairs<1 || !status.request_id || !status.plan_id) return null;
      const current=local || saved('wizard-confirm.'+status.plan_id) ||
        [...wizardSessions.entries()].find(([key,item])=>key.startsWith(userKey('wizard')) && item.pending?.plan?.plan_id===status.plan_id)?.[1]?.pending;
      if (current && (current.phase!=='confirm' || current.requestId!==status.request_id ||
          current.plan?.plan_id!==status.plan_id || !current.snapshot)) return null;
      const snapshot=current ? current.snapshot : status.resume_snapshot;
      if (!snapshot || (Object.hasOwn(snapshot,'start_active') && snapshot.start_active!==false) || !snapshot.account || !Array.isArray(snapshot.creatives) || !snapshot.creatives.length ||
          ['preview','plan_id','request_id'].some(key=>Object.hasOwn(snapshot,key))) return null;
      if (current && status.resume_snapshot && !sameSnapshot(snapshot,status.resume_snapshot)) return null;
      return {snapshot,requestId:status.request_id,plan:{plan_id:status.plan_id},phase:'confirm'};
    }

    function isPaidReceipt(status) {
      if (!status || (status.provider && status.provider!=='bulka')) return false;
      if (status.launch_state || status.confirm_version===1 || status.launch_review?.version===1 || status.preview?.launch_review?.version===1 || status.delivery_intent==='start_v1') return true;
      if (!status.request_id || !status.plan_id) return false;
      const matches=intent=>intent?.phase==='confirm' && intent.snapshot?.delivery_intent==='start_v1' &&
        intent.requestId===status.request_id && intent.plan?.plan_id===status.plan_id;
      return matches(saved('wizard-confirm.'+status.plan_id)) ||
        [...wizardSessions.entries()].some(([key,item])=>key.startsWith(userKey('wizard')) && matches(item.pending));
    }

    function expiredPartialCreation(status) {
      const { batch, created_campaigns: created, not_submitted_campaigns: unsent, total_campaigns: total } = status;
      return status.confirmed === true && status.confirm_version === 1 && status.launch_state === 'expired' &&
        status.can_resume === false && status.can_activate === false && batch?.plan_id === status.plan_id &&
        Number.isInteger(created) && created > 0 && Number.isInteger(unsent) && unsent > 0 &&
        created + unsent === total && Array.isArray(batch.jobs) && batch.jobs.length === total &&
        batch.jobs.filter(job => job?.creation_status === 'created').length === created &&
        batch.jobs.filter(job => job?.creation_status === 'not_submitted').length === unsent;
    }

    function settleWizard(status, {newLaunch=false}={}) {
      if (status?.provider!=='bulka' || !status.plan_id) return;
      const paid=isPaidReceipt(status);
      const activated=paid && status.confirmed===true && ['active','scheduled'].includes(status.launch_state) && status.delivery_status==='ACTIVE';
      const unsent=paid && status.confirmed===false && status.can_discard_preview===true &&
        ['failed','expired'].includes(status.status) && status.delivery_status==='PAUSED';
      const closedPartial=paid && expiredPartialCreation(status);
      const stopped=paid && ((['blocked','expired'].includes(status.launch_state) && status.delivery_status==='PAUSED') || unsent || closedPartial);
      const accepted = newLaunch && paid && status.confirmed === true && status.confirm_version === 1 &&
        ['queued','creating','verifying','activating','partial'].includes(status.launch_state);
      if (paid ? !activated && !stopped && !accepted : status.can_resume || !['done','expired','cancelled','failed'].includes(status.status)) return;
      const name='wizard-confirm.'+status.plan_id, backup=saved(name);
      const matches=item=>(item?.phase==='confirm' || closedPartial && isPreviewIntent(item)) &&
        item.requestId===status.request_id && item.plan?.plan_id===status.plan_id;
      for (const [key,item] of wizardSessions) {
        if (!key.startsWith(userKey('wizard')) || !matches(item.pending)) continue;
        const unchanged=(!paid || activated || accepted) && item.pending.draftAtConfirm===JSON.stringify(item.draft);
        item.pending=null;item.save(unchanged);
      }
      if (matches(backup) && backup.storageKey?.startsWith(userKey('wizard')) && !wizardSessions.has(backup.storageKey)) {
        try {
          const entry=JSON.parse(localStorage.getItem(backup.storageKey));
          if (matches(entry?.pending)) {
            const unchanged=(!paid || activated || accepted) && backup.draftAtConfirm===JSON.stringify(entry.draft);
            localStorage.setItem(backup.storageKey,JSON.stringify(unchanged?{reset:true,pending:null}:{draft:entry.draft,pending:null}));
          }
        } catch {}
      }
      if (matches(backup)) save(name,null);
    }

    const resumeFlights = new Set();
    async function continueWizard(status, local, alive) {
      const original=resumeIntent(status,local);
      if (!original) throw new Error('Параметры прежнего запроса не подтверждены квитанцией Булки.');
      const id=original.plan.plan_id, actor=userKey(''), remaining=status.remaining_pairs;
      const flight=actor+':'+id;
      if (resumeFlights.has(flight)) return null;
      resumeFlights.add(flight);
      try {
      const accepted=await confirmBox(`Продолжить прежний запрос? Осталось отправить пар: ${remaining}.`,'','Продолжить отправку');
      if (!accepted || !alive() || userKey('')!==actor) return null;
      const fresh=await get('/wizard/launch-plan/'+encodeURIComponent(id));
      if (!alive() || userKey('')!==actor) return null;
      if (!resumeIntent(fresh,original) || fresh.remaining_pairs!==remaining) throw new Error('Состояние прежнего плана изменилось. Проверьте квитанцию ещё раз.');
      const reply=await api(base+'/wizard/launch',{body:{...original.snapshot,preview:false,request_id:original.requestId,plan_id:id}});
      const result=reply?.progress || reply;
      if (result?.provider!=='bulka' || result.plan_id!==id || result.request_id!==original.requestId || result.delivery_status!=='PAUSED' || !result.batch)
        throw new Error('Булка не подтвердила продолжение прежнего плана. Проверьте его состояние.');
      return result;
      } finally { resumeFlights.delete(flight); }
    }

    function launchReview(plan, snapshot) {
      const review=plan?.launch_review;
      const aware=time=>typeof time==='string' && /(?:Z|[+-]\d{2}:\d{2})$/i.test(time) && Number.isFinite(Date.parse(time));
      if (!review || review.version!==1 || !/^[a-f0-9]{64}$/.test(review.review_hash) ||
          typeof review.amount!=='string' || !/^\d+(?:\.\d{1,6})?$/.test(review.amount) || !Number.isFinite(Number(review.amount)) || !(Number(review.amount)>0) ||
          !/^[A-Z]{3}$/.test(review.currency) || review.currency!==plan.budget_currency || Number(review.amount)!==Number(plan.estimated_total_budget) ||
          review.campaign_count!==plan.pairs.length || review.adsets_per_campaign!==snapshot.adsets || review.start!==snapshot.start ||
          (review.start==='now' ? review.start_at!==null : review.start!=='tonight' || !aware(review.start_at)) ||
          !Number.isFinite(review.expires_at)) throw new Error('Булка не подтвердила сумму, время и состав запуска. Обновите предпросмотр.');
      if (review.expires_at*1000<=Date.now() || (review.start==='tonight' && Date.parse(review.start_at)<=Date.now()))
        throw new Error('Время подтверждения истекло. Подготовьте новый предпросмотр.');
      return review;
    }

    function wizardReceiptPath(intent) {
      return '/api/fb/' + (intent.plan?.plan_id
        ? 'launch-plan/' + encodeURIComponent(intent.plan.plan_id)
        : 'launch-by-request/' + encodeURIComponent(intent.requestId));
    }

    function matchedWizardReceipt(result, intent) {
      const status = result?.progress || result;
      if (!status || status.provider !== 'bulka' || status.request_id !== intent.requestId || !status.plan_id ||
          intent.plan?.plan_id && status.plan_id !== intent.plan.plan_id) return null;
      return status;
    }

    const isPreviewIntent = intent => intent?.phase === 'preview' && intent.snapshot?.delivery_intent === 'start_v1';
    const transientPreviewError = (error, missingReceipt = false) => !error.retryAfter && (
      !error.status || [408, 409, 499].includes(error.status) || error.status >= 500 || missingReceipt && error.status === 404
    );
    const discardablePreview = status => status.confirmed === false && status.can_discard_preview === true &&
      status.delivery_status === 'PAUSED' && ['failed', 'expired'].includes(status.status);

    function adoptConfirmedReceipt(session,intent,status,snapshot) {
      if (intent.snapshot?.delivery_intent!=='start_v1' || status.confirmed!==true) return false;
      intent.plan={plan_id:status.plan_id};
      intent.phase='confirm';
      intent.storageKey=session.storageKey;
      if (snapshot && sameSnapshot(intent.snapshot,snapshot)) intent.draftAtConfirm=JSON.stringify(session.draft);
      session.save();
      save('wizard-confirm.'+status.plan_id,intent);
      return true;
    }

    const previewReadBackoff = [0, 750, 1500, 3000, 6000];

    async function recoverWizardPreview({session, request, alive, currentSnapshot}) {
      const intent = session.pending;
      if (!isPreviewIntent(intent)) return null;
      const actor = userKey('');
      const current = () => alive() && userKey('') === actor && session.pending === intent && isPreviewIntent(intent);
      for (const delay of previewReadBackoff) {
        if (delay) await new Promise(resolve => setTimeout(resolve, delay));
        if (!current()) return null;

        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 8000);
        let status;
        try {
          status = matchedWizardReceipt(await request(wizardReceiptPath(intent), {signal: controller.signal}), intent);
        } catch (error) {
          if (transientPreviewError(error, !intent.plan?.plan_id)) continue;
          return null;
        } finally {
          clearTimeout(timer);
        }
        if (!current() || !status) return null;
        if (expiredPartialCreation(status)) {
          session.pending = null;
          session.save();
          return 'closed';
        }
        if (adoptConfirmedReceipt(session,intent,status,currentSnapshot?.())) return 'confirmed';
        if (discardablePreview(status)) {
          session.pending = null;
          session.save();
          return 'discarded';
        }
        if (status.confirmed !== false || status.delivery_status !== 'PAUSED') return null;
        if (status.status === 'prepared') {
          const preview = status.preview;
          if (!preview || preview.provider !== 'bulka' || preview.request_id !== intent.requestId ||
              preview.plan_id !== status.plan_id || preview.delivery_status !== 'PAUSED' || !Array.isArray(preview.pairs) ||
              !preview.pairs.length) return null;
          try { launchReview(preview, intent.snapshot); } catch { return null; }
          intent.plan = {plan_id: status.plan_id};
          intent.recoveryState = 'prepared';
          session.save();
          return 'prepared';
        }
        if (!['preparing', 'reviewing', 'running'].includes(status.status)) return null;
      }
      return null;
    }

    function hasRecoveredPreview(session, snapshot) {
      const intent = session.pending;
      return isPreviewIntent(intent) && intent.recoveryState === 'prepared' && sameSnapshot(intent.snapshot, snapshot);
    }

    async function reviewWizard({session,request,snapshot,alive,button,onStage,renderPlan,confirmStart,openReceipt,complete}) {
      const actor=userKey('');
      const stage=(title, detail='')=>{ if (onStage) onStage(title, detail); else if (button && title) button.textContent=title; };
      let intent=session.pending, plan;
      const checked=result=>{
        const status=matchedWizardReceipt(result,intent);
        if (!status) throw new Error('Квитанция не соответствует запросу в Булку.');
        return status;
      };
      if (intent) {
        if (intent.phase==='confirm' && intent.snapshot?.delivery_intent==='start_v1' && intent.plan?.plan_id) {
          openReceipt(intent.plan.plan_id);
          return;
        }
        if (!intent.snapshot?.delivery_intent && snapshot.delivery_intent==='start_v1') {
          const legacy={...snapshot};
          delete legacy.delivery_intent;
          if (sameSnapshot(legacy,intent.snapshot)) snapshot=legacy;
        }
        stage('Проверяю состояние запуска…', 'Сверяем квитанцию в Булке, чтобы не создать дубль.');
        let status;
        try {
          status=checked(await request(wizardReceiptPath(intent)));
        } catch(error) {
          if (error.status!==404 || intent.phase!=='preview' || intent.plan?.plan_id) throw error;
        }
        if (!alive()) return;
        if (status && adoptConfirmedReceipt(session,intent,status,snapshot)) {
          openReceipt(status.plan_id);
          return;
        }
        if (status?.can_resume===true) {
          if (!resumeIntent(status,intent)) throw new Error('Квитанция не подтверждает параметры прежнего запроса.');
          if (!sameSnapshot(intent.snapshot,snapshot)) throw new Error('Параметры черновика изменились. Откройте квитанцию прежнего плана, чтобы продолжить его отдельно.');
          if (intent.remainingPairs!==status.remaining_pairs) {intent.remainingPairs=status.remaining_pairs;session.save();return;}
          const next=await continueWizard(status,intent,alive);
          if (next?.can_resume===true) {if(!resumeIntent(next,intent))throw new Error('Не удалось проверить остаток плана.');intent.remainingPairs=next.remaining_pairs;session.save();}
          else if (next) complete(next.batch,intent.snapshot,next);
          return;
        }
        if (status && intent.phase==='preview' && discardablePreview(status)) {
          session.pending=null;session.save();intent=null;status=null;
        }
        if (status && status.status!=='prepared') {
          if (intent.phase!=='confirm') {
            intent.plan={plan_id:status.plan_id};intent.recoveryState=status.status;session.save();
            const label=receiptLabels[status.status] || ({requires_verification:'Требуется проверка',failed:'Ошибка',partial:'Частично',running:'Обрабатывается',done:'Обработано'})[status.status] || 'Состояние не подтверждено';
            throw new Error(`Состояние предпросмотра в Булке: ${label}. Отправка на создание в этом мастере не подтверждалась.`);
          }
          if (status.batch && !['preparing','reviewing'].includes(status.status)) {complete(status.batch,intent.snapshot,status);return;}
          throw new Error('Булка обрабатывает запрос. Проверьте прежний запуск позднее.');
        }
        if (intent?.phase==='confirm' && status?.status==='prepared' && !sameSnapshot(intent.snapshot,snapshot))
          throw new Error('Параметры черновика изменились. Вернитесь к подтверждённому плану.');
        if (intent && !sameSnapshot(intent.snapshot,snapshot)) {
          session.pending=null;session.save();intent=null;
        } else if (status?.status==='prepared') {
          intent.plan={plan_id:status.plan_id};
          plan=status.preview;
        }
      }
      if (!intent) {
        intent={requestId:crypto.randomUUID(),snapshot,phase:'preview',draftAtConfirm:JSON.stringify(session.draft)};
        session.pending=intent;session.save();
      }
      if (!plan) {
        stage('Готовлю план запуска…', 'Проверяем кабинеты, связку и бюджет в Булке. Обычно занимает 5-20 секунд.');
        try { plan=await request('/api/fb/launch',{body:{...intent.snapshot,request_id:intent.requestId,preview:true}}); }
        catch(error) {
          if (intent.phase==='preview' && !intent.plan && [400,403,404,422].includes(error.status)) {session.pending=null;session.save();}
          else if (isPreviewIntent(intent) && transientPreviewError(error)) {
            stage('Проверяю состояние плана…', 'Связь с Булкой прервалась, проверяем готовность плана.');
            if (await recoverWizardPreview({session, request, alive})) return;
          }
          throw error;
        }
      }
      if (plan?.provider!=='bulka' || plan.request_id!==intent.requestId || !plan.plan_id || plan.delivery_status!=='PAUSED' || !Array.isArray(plan.pairs) || !plan.pairs.length) {
        throw new Error('Булка не подтвердила состав плана и создание на паузе.');
      }
      intent.plan={plan_id:plan.plan_id};session.pending=intent;session.save();
      if (!alive()) return;
      const conflicts=(plan.conflicts || []).filter(c=>c.severity==='error');
      if (conflicts.length) {const error=new Error('План содержит ошибки');error.conflicts=conflicts;session.pending=null;session.save();throw error;}
      const paid=intent.snapshot.delivery_intent==='start_v1';
      let review=null;
      if (paid) {
        try { review=launchReview(plan,intent.snapshot); }
        catch(error) { if (intent.phase==='preview') {session.pending=null;session.save();} throw error; }
      }
      stage('');
      const accepted=paid
        ? await confirmStart(plan,intent.snapshot,review)
        : await confirmBox('Создать кампании в Булке на паузе?',renderPlan(plan),'Подтвердить создание на паузе');
      if (!alive() || userKey('')!==actor) return;
      if (!accepted) {session.pending=null;session.save();return;}
      if (paid) {
        try { launchReview(plan,intent.snapshot); }
        catch(error) {session.pending=null;session.save();throw error;}
      }
      intent.phase='confirm';intent.storageKey=session.storageKey;intent.draftAtConfirm=JSON.stringify(session.draft);
      session.save();save('wizard-confirm.'+plan.plan_id,intent);
      stage('Создаю кампании в Булке…', 'Отправляем подтверждение и ждём квитанцию. Это может занять до минуты, не закрывайте экран и не нажимайте повторно.');
      const body={...intent.snapshot,request_id:intent.requestId,preview:false,plan_id:plan.plan_id};
      if (paid) body.launch_consent={version:1,confirm:true,review_hash:review.review_hash};
      let reply;
      try { reply=await request('/api/fb/launch',{body}); }
      catch(error) {
        if (!paid) throw error;
        if (alive()) openReceipt(plan.plan_id);
        return;
      }
      if (paid) {
        if (!alive()) return;
        const status=reply?.progress || reply;
        if (status?.provider==='bulka' && status.plan_id===plan.plan_id && status.request_id===intent.requestId && status.confirmed===true && status.launch_state) {
          complete(status.batch,intent.snapshot,status);
        } else openReceipt(plan.plan_id);
        return;
      }
      const status=checked(reply);
      if (status.plan_id!==plan.plan_id || status.delivery_status!=='PAUSED' || !status.batch) throw new Error('Булка не подтвердила результат. Проверьте сохранённый план.');
      if (status.can_resume===true) {
        if (!resumeIntent(status,intent)) throw new Error('Не удалось проверить остаток подтверждённого плана.');
        intent.remainingPairs=status.remaining_pairs;session.save();return;
      }
      complete(status.batch,intent.snapshot,status);
    }

    async function legacyReceipt(box, legacy, alive, resume) {
      const pending=legacy.pending;
      const current=()=>alive() && box.isConnected && userKey('')===legacy.actorKey;
      async function load() {
        message(box,'Проверяем сохранённый план Булки…');
        try {
          const result=pending.planId ? await get('/launch/'+encodeURIComponent(pending.planId)) : await get('/launch/by-request/'+encodeURIComponent(pending.body.request_id));
          if (!current()) return;
          if (!result?.plan_id || result.request_id && result.request_id!==pending.body.request_id) throw new Error('Квитанция не соответствует сохранённому запросу.');
          const status=result.status;
          box.innerHTML=`<b>Сохранённый план Булки</b><span role="status">${esc(receiptLabels[status] || status || 'Состояние не подтверждено')}</span>
            <div class="btns"><button type="button" class="btn line" data-read>Проверить состояние</button>
            ${status==='prepared' && result.can_confirm && result.delivery_status==='PAUSED' ? '<button type="button" class="btn" data-confirm>Подтвердить создание на паузе</button>':''}
            ${['expired','rejected','submitted','completed','failed'].includes(status) && !result.unknown_outcome ? '<button type="button" class="btn line" data-finish>К мастеру</button>':''}</div>`;
          box.querySelector('[data-read]').onclick=load;
          const finish=box.querySelector('[data-finish]');
          if (finish) finish.onclick=()=>{save(legacy.key,null);resume();};
          const confirm=box.querySelector('[data-confirm]');
          if (confirm) confirm.onclick=async()=>{
            if (!await confirmBox('Подтвердить создание кампаний на паузе?', '', 'Подтвердить') || !alive()) return;
            confirm.disabled=true;
            try { await api(base+'/launch/confirm',{body:{plan_id:result.plan_id}}); }
            catch(error) { if (alive()) return failure(box,'Проверьте состояние отправки',error,load,'Проверить состояние'); }
            if (alive()) load();
          };
        } catch(error) {
          if (!current()) return;
          if (error.status===404 && !pending.planId) {
            if (pending.refused) {save(legacy.key,null);resume();return;}
            if (pending.body.account && Array.isArray(pending.body.ad_accounts) && pending.body.preset_id) {
              failure(box,'KT Pilot ещё не зарегистрировал этот запрос',error,async()=>{
                if (!current()) return;
                try {
                  const restored=await api(base+'/launch/plan',{body:pending.body});
                  if (!current()) return;
                  if (!restored?.plan_id || restored.request_id!==pending.body.request_id) throw new Error('План не соответствует исходному запросу.');
                  pending.planId=restored.plan_id;save(legacy.key,pending);await load();
                } catch(problem) {
                  if (!current()) return;
                  if ([400,403,404,409,422].includes(problem.status)) {pending.refused=true;save(legacy.key,pending);}
                  failure(box,'Не удалось подготовить прежний план',problem,load,'Проверить состояние');
                }
              },'Повторить подготовку с теми же параметрами');
              return;
            }
          }
          failure(box,'Не удалось получить квитанцию',error,load);
        }
      }
      await load();
    }

    return {report, wizard, reviewWizard, recoverWizardPreview, hasRecoveredPreview,
            resumeIntent, continueWizard, settleWizard, isPaidReceipt, legacyReceipt};
  };
})();

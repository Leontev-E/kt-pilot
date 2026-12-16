(() => {
  'use strict';
  window.KTPAutorules = ({api, esc, $, $$, empty, technical, errorBanner, getMe, getHandlers, setTitle, sheet, mainBtn}) => {
    const base = '/api/fb/autorules';
    const text = (value, fallback = 'Не указано') => esc(value == null || value === '' ? fallback : value);
    const pairKey = ({account, ad_account_id}) => JSON.stringify([String(account), String(ad_account_id)]);
    const list = (items) => items?.length ? `<ul class="flow-list">${items.map((item) => `<li>${item}</li>`).join('')}</ul>` : '';
    const cabinetName = (c) => c.name && String(c.name) !== String(c.ad_account_id) ? c.name : 'Кабинет без названия';
    const profileName = (c) => c.account_name && String(c.account_name) !== String(c.account) ? c.account_name : 'Профиль без названия';
    const ACTION = {PAUSE:'Пауза', UNPAUSE:'Возобновление', CHANGE_BUDGET:'Изменение бюджета', CHANGE_BID:'Изменение ставки', DELETE:'Удаление'};
    const actionName = (a) => text(ACTION[a.action] || a.action, 'Действие неизвестно');
    const synced = (value) => {
      const date = new Date(value || '');
      return Number.isNaN(date.getTime()) ? 'Время обновления неизвестно' : `Обновлено: ${date.toLocaleString('ru-RU', {dateStyle:'short',timeStyle:'short'})}`;
    };
    const condition = (c) => [c.field, c.operator, c.value].filter((v) => v != null && v !== '').map(esc).join(' ') || 'Условие не указано';
    function describeRule(a) {
      const d = a.details;
      return `<div class="autorule-rule"><b>${text(a.name, 'Правило без названия')}</b><dl class="autorule-kv">
        <dt>Действие</dt><dd>${actionName(a)}${d?.budget_action ? `: ${esc(d.budget_action)}` : ''}${d?.amount != null ? `, ${esc(d.amount)}` : ''}${d?.limit != null ? `, до ${esc(d.limit)}` : ''}</dd>
        <dt>Объект</dt><dd>${text(a.scope)}</dd><dt>Фильтр статуса</dt><dd>${text(a.status, 'Не указан')}</dd>
        <dt>Часовой пояс</dt><dd>${text(a.timezone, 'Не указан')}</dd>
        <dt>Условия</dt><dd>${d?.no_conditions ? 'Без условий' : list(d?.conditions?.map(condition)) || 'Неизвестны'}${d?.trigger ? `<p>Триггер: ${condition(d.trigger)}</p>` : ''}</dd>
        ${d?.schedule_type || d?.time_preset ? `<dt>Расписание</dt><dd>${[d.schedule_type,d.time_preset].filter(Boolean).map(esc).join(', ')}</dd>` : ''}</dl>
        ${technical(a.template_id, a.instance_id, a.summary)}</div>`;
    }
    function identity(c) {
      if (c.identity_status === 'unknown') return '<span class="pill warn flow-pill">Внешние правила неизвестны</span>';
      if (c.identity_status === 'error') return '<span class="pill bad flow-pill">Ошибка источника</span>';
      return '<span class="pill acc flow-pill">Кабинет подтверждён</span>';
    }
    const conflicts = (items, nameOf = () => '') => items?.length ? `<div class="banner autorule-notice"><b>Возможные конфликты с местным автопилотом</b>${list(items.map((c) => {
      const name = nameOf(c);
      return `${name ? `${esc(name)}: ` : ''}${esc(c.message)}${technical(c.template_id,c.instance_id,c.ad_account_id)}`;
    }))}</div>` : '';
    function mappings(items, presets, nameOf) {
      return list(items?.map((m) => {
        const preset = presets.find((p) => p.local_preset_version === m.local_preset_version);
        return `${nameOf ? `${esc(nameOf(m))}: ` : ''}${preset?.name ? esc(preset.name) : 'Версия пресета связана'}${preset?.version_number != null ? ` · v${esc(preset.version_number)}` : ''}
          ${technical(`Версия: ${m.local_preset_version}`, m.template_id, m.instance_id, m.ad_account_id)}`;
      })) || '<p class="small muted">Подтверждённых связей с версиями пресетов нет.</p>';
    }
    function cabinetDetails(c, presets) {
      const assignments = c.local_preset?.assignments || [];
      const known = c.identity_status === 'confirmed';
      const rules = c.effective_rules || [];
      return `<div class="stack flow-panel">${identity(c)}
        ${c.error ? errorBanner('FBTool не вернул правила кабинета', c.error, 'ardetailretry') : ''}
        ${known ? `<h3>Привязанные правила</h3>${list(c.attached_instances?.map((r) => `${text(r.name, 'Правило без названия')}${technical(r.id,r.summary)}`)) || '<p>FBTool не вернул привязанных правил.</p>'}
          ${rules.length ? `<h3>Действия и условия</h3>${rules.map(describeRule).join('')}` : ''}
          ${rules.some((r) => !r.action) ? '<p class="small muted">Неизвестное действие нельзя проверить на конфликт.</p>' : ''}` : ''}
        <h3>Локальный автопилот</h3>${list(assignments.map((a) => `${text(a.name, 'Пресет по умолчанию')}${a.version_number != null ? ` · v${esc(a.version_number)}` : ''} · ${a.managed ? 'под управлением' : 'без управления'}${technical(a.mode,a.campaign_id,a.local_preset_version)}`)) || '<p>Нет локальных назначений.</p>'}
        <h3>Связи с версиями пресетов</h3>${mappings(c.local_preset?.mappings, presets)}${conflicts(c.conflicts)}
        <span class="small muted">${esc(synced(c.synced_at))}</span>${technical(c.account,c.ad_account_id)}</div>`;
    }
    return async (_, mount, alive) => {
      setTitle('Автоправила', 'FBTool');
      if (!getMe()?.fb_launch) { mount(empty('Автоправила FBTool недоступны')); return; }
      let overview, busy = false, request = 0;
      const selected = new Set();
      let selector = '';
      const handlers = getHandlers();
      const showOverview = async (refresh = false) => {
        const version = ++request;
        mainBtn.hide();
        if (!mount('<div class="card" role="status">Загружаю шаблоны и правила кабинетов…</div>')) return;
        try { overview = await api(`${base}/overview?refresh=${refresh}`); }
        catch (error) { if (alive() && version === request) mount(errorBanner('Не удалось загрузить правила FBTool', error, 'arretry')); return; }
        if (!alive() || version !== request) return;
        draw();
      };
      handlers.arretry = () => showOverview(false);
      handlers.arrefresh = () => showOverview(true);
      function lookup(c) { return (overview.cabinets || []).find((row) => pairKey(row) === pairKey(c)) || c; }
      function draw() {
        const {templates = [], groups = [], cabinets = [], profile_errors: errors = []} = overview;
        const profiles = new Map();
        cabinets.forEach((c, i) => {
          const key = String(c.account);
          if (!profiles.has(key)) profiles.set(key, {name:profileName(c), rows:[]});
          profiles.get(key).rows.push({data:c, i});
        });
        for (const key of selected) if (!cabinets.some((c) => pairKey(c) === key)) selected.delete(key);
        const options = [...templates.map((t) => [`rule:${t.id}`, t.name || 'Шаблон без названия']), ...groups.map((g) => [`group:${g.id}`, `Группа: ${g.name || 'Без названия'}`])];
        if (!options.some(([id]) => id === selector)) selector = '';
        const ready = options.length > 0 && cabinets.length > 0 && overview.read_only === true;
        if (!mount(`<div class="autorules flow-panel">
          <section class="card autorule-intro"><div class="flow-bar"><b>Только чтение и предпросмотр: запись автоправил отключена</b>
            <button class="btn line sm" data-act="arrefresh">Обновить данные</button></div>
            <span>${text(overview.write_disabled_reason, 'Изменения не отправляются в FBTool.')}</span><span class="small muted">${esc(synced(overview.synced_at))}</span></section>
          ${errors.length ? `<section class="card" aria-label="Ошибки профилей">${errorBanner('FBTool вернул неполные данные', null, 'arrefresh')}
            ${list(errors.map((p) => `<b>${esc(p.account == null ? 'Общий каталог' : profiles.get(String(p.account))?.name || 'Профиль FBTool')}</b>: ${text(p.error?.message, 'Ошибка источника')}${technical(p.account,p.error?.code)}`))}</section>` : ''}
          <section class="card"><h2>Шаблоны и группы FBTool</h2><div class="autorule-catalog">
            <div class="stack"><h3>Шаблоны</h3>${templates.length ? templates.map((t,i) => `<button class="preset" data-act="artemplate" data-i="${i}"><b>${text(t.name,'Шаблон без названия')}</b>
              <span>${[t.group_name,t.conditions_summary,t.action_summary].filter(Boolean).map(esc).join(' · ') || 'Действия и условия в карточке'}</span></button>`).join('') : `<p>${errors.some((p) => p.account == null) ? 'Не удалось прочитать шаблоны из каталога.' : 'Шаблонов нет.'}</p>`}</div>
            <div class="stack"><h3>Группы</h3>${list(groups.map((g) => text(g.name,'Группа без названия'))) || `<p>${errors.some((p) => p.account == null) ? 'Не удалось прочитать группы из каталога.' : 'Групп нет.'}</p>`}</div></div></section>
          <section class="card"><h2>Кабинеты и привязанные правила</h2>
            ${[...profiles.values()].map((p) => `<div class="stack"><h3>${esc(p.name)}</h3><div class="autorule-cabinets">${p.rows.map(({data:c,i}) => `<article class="autorule-cabinet">
              <button class="preset" data-act="arcabinet" data-i="${i}"><b>${esc(cabinetName(c))}</b>${identity(c)}</button>
              ${c.error ? `<span class="small bad-t">${esc(c.error.message)}</span>${technical(c.error.code,c.ad_account_id)}` : ''}
              ${c.identity_status === 'confirmed' ? `<span class="small muted">Привязано правил: ${c.attached_instances?.length || 0}</span>` : ''}
              </article>`).join('')}</div></div>`).join('') || '<p>Нет доступных кабинетов FBTool. Добавьте свой кабинет в разделе «Запуск».</p>'}
            ${conflicts(overview.conflicts, (c) => cabinetName(lookup(c)))}</section>
          <section class="card" aria-label="Предпросмотр применения"><h2>Предпросмотр применения</h2>
            <p>Выберите шаблон или группу и кабинеты. FBTool рассчитает действия без записи.</p>
            ${ready ? `<label class="stack small">Шаблон или группа<select class="inp" id="ar-selector" data-change="arselect"><option value="">Выберите шаблон или группу</option>${options.map(([id,l]) => `<option value="${esc(id)}" ${selector === id ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select></label>
              <fieldset class="autorule-targets"><legend>Кабинеты</legend>${[...profiles.values()].map((p) => `<div class="ar-target-group"><b>${esc(p.name)}</b>${p.rows.map(({data:c,i}) => `<label class="flow-check"><input type="checkbox" data-change="artarget" value="${i}" ${selected.has(pairKey(c)) ? 'checked' : ''}>${esc(cabinetName(c))}</label>`).join('')}</div>`).join('')}</fieldset>
              <span class="small muted" id="ar-count" role="status"></span><button class="btn flow-primary" id="ar-preview" data-act="arpreview">Предпросмотр</button>
              <div id="ar-result" class="stack"></div>` : '<p class="muted">Для предпросмотра нужны доступные кабинеты и шаблон или группа.</p>'}</section></div>`)) return;
        if (ready) refreshCTA(); else mainBtn.hide();
      }
      function refreshCTA() {
        const button = $('#ar-preview');
        button.disabled = !selector || !selected.size || selected.size > 50 || busy;
        button.hidden = mainBtn.primary('Предпросмотр', preview, !button.disabled);
        $('#ar-count').textContent = busy ? 'Запрашиваю предпросмотр…' : `Выбрано кабинетов: ${selected.size}${selected.size > 50 ? '. Можно выбрать не больше 50.' : ''}`;
      }
      const resetPreview = () => { $('#ar-result').innerHTML = ''; refreshCTA(); };
      handlers.arselect = (v) => { selector = v; resetPreview(); };
      handlers.artarget = (v,input) => {
        const key = pairKey(overview.cabinets[Number(v)]);
        if (input.checked) selected.add(key); else selected.delete(key);
        resetPreview();
      };
      handlers.arpreview = preview;
      async function preview() {
        if (!alive() || busy || !selector || !selected.size || selected.size > 50) return;
        const version = request, choice = selector, chosen = [...selected].join('\n');
        const [type, id] = choice.split(':');
        const byProfile = new Map();
        for (const key of selected) {
          const [account, cabinet] = JSON.parse(key);
          if (!byProfile.has(account)) byProfile.set(account, []);
          byProfile.get(account).push(cabinet);
        }
        const targets = [...byProfile].map(([account, ad_accounts]) => ({account, ad_accounts}));
        const fresh = () => alive() && version === request;
        const stillSelected = () => fresh() && choice === selector && chosen === [...selected].join('\n');
        busy = true; refreshCTA();
        const result = $('#ar-result'); result.innerHTML = '';
        try {
          const data = await api(`${base}/preview`, {body:{action:'attach', targets, type, [type === 'group' ? 'rule_group' : 'rule']:id}});
          if (!stillSelected()) return;
          result.innerHTML = `<h3>Результат предпросмотра</h3>
            ${data.ok && data.read_only ? '<p class="small muted" role="status">Предпросмотр готов. Правила не изменены.</p>' : errorBanner('FBTool не подтвердил предпросмотр', null, 'arpreview')}
            <b>Целевые кабинеты</b>${list(data.target_cabinets?.map((c) => `${esc(cabinetName(lookup(c)))} · ${esc(profileName(lookup(c)))}${technical(c.account,c.ad_account_id)}`)) || '<p>Подтверждённых целей нет.</p>'}
            <b>Расчётные действия</b>${data.effective_actions?.map(describeRule).join('') || '<p>Нет подтверждённых действий.</p>'}
            ${conflicts(data.conflicts, (c) => cabinetName(lookup(c)))}${data.warnings?.length ? `<div class="banner autorule-notice"><b>Предупреждения</b>${list(data.warnings.map(esc))}</div>` : ''}`;
        } catch (error) { if (stillSelected()) result.innerHTML = errorBanner('Не удалось получить предпросмотр', error, 'arpreview'); }
        finally { busy = false; if (alive() && $('#ar-preview')) refreshCTA(); }
      }
      function showDetail(title, endpoint, present) {
        const bind = (body) => { const retry = $('[data-act="ardetailretry"]', body); if (retry) retry.onclick = () => showDetail(title, endpoint, present); };
        const open = (html) => sheet.open(`<b>${esc(title)}</b>${html}`, bind);
        open('<span role="status">Загружаю данные FBTool…</span>');
        const version = sheet.version;
        api(endpoint).then((value) => {
          if (alive() && version === sheet.version) open(present(value));
        }).catch((error) => {
          if (alive() && version === sheet.version) open(errorBanner('Не удалось прочитать данные FBTool', error, 'ardetailretry'));
        });
      }
      handlers.artemplate = ({i}) => {
        const t = overview.templates[Number(i)];
        showDetail(t.name || 'Шаблон FBTool', `${base}/template/${encodeURIComponent(t.id)}`, (d) => `<div class="stack flow-panel">
          ${(d.effective_rules || [{name:d.template?.name, action:d.details?.execution_type, scope:d.scope, status:d.status, timezone:d.timezone, details:d.details}]).map(describeRule).join('')}
          <h3>Связи с локальными пресетами</h3>${mappings(d.mappings, overview.local_presets || [], (c) => cabinetName(lookup(c)))}
          <span class="small muted">${esc(synced(d.synced_at))}</span></div>`);
      };
      handlers.arcabinet = ({i}) => {
        const c = overview.cabinets[Number(i)];
        const params = new URLSearchParams({account:c.account,ad_account_id:c.ad_account_id});
        showDetail(cabinetName(c), `${base}/cabinet?${params}`, (d) => cabinetDetails(d, overview.local_presets || []));
      };
      await showOverview();
    };
  };
})();

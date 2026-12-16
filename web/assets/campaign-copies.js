/* Private progress for campaign copies explicitly requested in the AI chat. */
(() => {
  'use strict';
  window.KTPCampaignCopies = function (ui) {
    const {api, esc, SCREENS, getHandlers, setTitle, confirmBox, getMe, F} = ui;
    const pending = new Set(['queued', 'preparing']);
    const labels = {queued:'Задание сохранено', preparing:'Копирую кампанию', needs_input:'Нужно уточнение',
      done:'Копия создана · кампания включена', created:'Копия создана', paused:'Копия создана на паузе',
      partial:'Создана часть объектов', needs_attention:'Нужна проверка результата',
      failed:'Не удалось завершить копирование', cancelled:'Копирование отменено'};
    let timer = null, generation = 0, activeHash = '';
    function pause() {if (timer !== null) clearTimeout(timer); timer = null;}
    function stop() {pause(); generation++;}
    window.addEventListener('hashchange', () => {if (location.hash !== activeHash) stop();});
    window.addEventListener('pagehide', stop);
    const jobPath = id => '/api/fb/campaign-copies/' + encodeURIComponent(id);
    const jobLink = id => '#campaigncopy/' + encodeURIComponent(id);
    const integer = value => Number.isFinite(Number(value)) ? F.int(Number(value)) : '-';

    SCREENS.campaigncopy = async (id, mount, alive) => {
      stop(); activeHash = location.hash;
      const mine = generation, current = () => mine === generation && alive();
      setTitle('Копирование из ИИ', 'кампания, адсеты и объявления');
      if (!id) {
        const result = await api('/api/fb/campaign-copies');
        if (!current()) return;
        mount(`<div class="rp-shell"><a class="rp-link" href="#ai">← ИИ-помощник</a><h1>Копирование кампаний</h1>
          ${(result.jobs || []).map(job => `<a class="card" href="${esc(jobLink(job.id))}"><b>${esc(job.source_campaign_name || 'Кампания #' + job.source_campaign_id)}</b><p class="small">${esc(labels[job.status] || job.status)}</p></a>`).join('') || '<div class="card"><b>Заданий пока нет</b><p class="small muted">Напишите ИИ: «Скопируй кампанию с ID …». Для копии без запуска добавьте «на паузе».</p></div>'}</div>`);
        return;
      }
      let job = null, reads = 0, loading = false, busy = false, cancelUnknown = false, warning = '', request = 0;
      const budget = () => {
        const value = job?.budget_total;
        if (value === null || value === undefined || !Number.isFinite(Number(value))) return 'Не определён';
        if (!job.currency || job.currency === 'USD') return F.money(Number(value));
        try {return new Intl.NumberFormat('ru-RU', {style:'currency', currency:job.currency}).format(Number(value));}
        catch (_) {return String(value) + ' ' + job.currency;}
      };
      function draw() {
        if (!current() || !job) return;
        const active = pending.has(job.status), canCancel = (active || job.status === 'needs_input') && getMe?.()?.can?.write !== false;
        const bad = ['failed', 'partial', 'needs_attention'].includes(job.status);
        const ids = job.created_ids || {}, counts = job.counts || {}, expected = job.expected_counts || {};
        const total = name => `${integer(counts[name] ?? (ids[name] || []).length)}${Number.isInteger(expected[name]) ? ' из ' + integer(expected[name]) : ''}`;
        const choices = job.choices || {};
        const explanation = job.status === 'done'
          ? 'Кампания включена в Meta. Модерация и фактические показы проверяются отдельно. Состояние исходных объявлений сохранено; часть из них может оставаться на паузе.'
          : job.status === 'paused' ? 'Кампания и её копии сохранены на паузе. Бюджет начнёт расходоваться после включения и прохождения модерации.'
          : active ? 'Задание сохранено на сервере. Можно закрыть экран и вернуться к результату позже.'
          : ['partial', 'needs_attention'].includes(job.status) ? 'Проверьте уже созданные объекты и сообщение ниже. Автоматическая повторная отправка отключена: повторная команда может создать дубли.'
          : job.status === 'cancelled' ? 'Новые объекты по этому заданию больше не отправляются. Уже созданные объекты сохранены; их состояние проверяется отдельно.'
          : job.status === 'needs_input' ? 'Передайте недостающие данные в исходном диалоге ИИ.'
          : 'Посмотрите результат и причину остановки ниже.';
        setTitle('Копирование из ИИ', job.source_campaign_name || 'Кампания #' + job.source_campaign_id);
        mount(`<div class="rp-shell"><a class="rp-link" href="#campaigncopy">← Все копирования из ИИ</a>
          <section class="card ${bad ? 'sev-bad' : ''}" aria-live="polite"><h1>${esc(labels[job.status] || job.status)}</h1>
            <p>${esc(job.source_campaign_name || '')}</p><p class="small">${esc(explanation)}</p>
            <div class="rp-summary-row"><span>Исходная кампания</span><b><code>${esc(job.source_campaign_id || '-')}</code></b></div>
            <div class="rp-summary-row"><span>Новая кампания</span><b><code>${esc(job.campaign_id || (ids.campaigns || [])[0] || 'Ожидается')}</code></b></div>
            ${job.campaign_name ? `<p class="small">${esc(job.campaign_name)}</p>` : ''}
            <div class="rp-summary-row"><span>Кабинет</span><b><code>${esc(job.ad_account || '-')}</code></b></div>
            <div class="rp-summary-row"><span>${job.budget_kind === 'lifetime' ? 'Бюджет на весь срок' : 'Дневной бюджет, всего'}</span><b>${esc(budget())}</b></div>
            <p class="small">Адсетов создано: ${total('adsets')} · Объявлений создано: ${total('ads')}</p>
            ${job.policy_name ? `<p class="small muted">Правила: ${esc(job.policy_name)}</p>` : ''}</section>
          ${job.error ? `<div class="rp-notice bad" role="alert"><b>Что требует внимания</b><p>${esc(job.error)}</p></div>` : ''}
          ${job.warning ? `<div class="rp-notice warn" role="status">${esc(job.warning)}</div>` : ''}
          ${(job.missing || []).length ? `<section class="card"><h2>Что нужно уточнить</h2><ul>${job.missing.map(value => `<li>${esc(value)}</li>`).join('')}</ul><a class="btn line" href="${job.conv_id ? '#ai/' + encodeURIComponent(job.conv_id) : '#ai'}">Уточнить в ИИ</a></section>` : ''}
          ${['campaigns', 'cabinets', 'rules'].some(name => (choices[name] || []).length) ? `<section class="card"><h2>Доступные варианты</h2><p class="small muted">Напишите выбранный вариант в исходном диалоге ИИ.</p>${[['campaigns','Кампании'],['cabinets','Кабинеты'],['rules','Правила']].filter(([name]) => (choices[name] || []).length).map(([name,title]) => `<b>${title}</b><ul>${choices[name].map(choice => `<li>${esc(choice.name)} · <code>${esc(choice.id)}</code></li>`).join('')}</ul>`).join('')}</section>` : ''}
          ${(ids.adsets || []).length || (ids.ads || []).length ? `<section class="card"><h2>Созданные объекты</h2>${[['adsets','Адсеты'],['ads','Объявления']].filter(([name]) => (ids[name] || []).length).map(([name,title]) => `<h3>${title}</h3><ul>${ids[name].map(value => `<li><code>${esc(value)}</code></li>`).join('')}</ul>`).join('')}<a class="btn line" href="#autopilot">Проверить в автопилоте</a></section>` : ''}
          ${warning ? `<div class="rp-notice warn" role="status">${esc(warning)}</div>` : ''}
          <div class="rp-actions"><button class="btn line" data-act="copyrefresh" ${loading || busy ? 'disabled' : ''}>Обновить статус</button>${canCancel ? `<button class="btn line" data-act="copycancel" ${busy || cancelUnknown ? 'disabled' : ''}>${busy ? 'Отменяю…' : 'Отменить копирование'}</button>` : ''}<a class="btn line" href="${job.conv_id ? '#ai/' + encodeURIComponent(job.conv_id) : '#ai'}">Исходный диалог ИИ</a></div>
          ${canCancel ? '<p class="tiny muted">Отмена прекращает отправку оставшихся объектов. Уже созданные объекты не удаляются.</p>' : ''}</div>`);
        getHandlers().copyrefresh = () => refresh(true);
        getHandlers().copycancel = cancel;
      }
      function schedule() {
        pause();
        if (!current() || busy || cancelUnknown || !pending.has(job?.status)) return;
        if (reads >= 60) {warning = 'Автообновление приостановлено. Нажмите «Обновить статус», чтобы продолжить.'; draw(); return;}
        timer = setTimeout(() => {timer = null; return refresh();}, 5000);
      }
      async function refresh(manual = false) {
        if (!current() || loading || busy) return;
        pause(); loading = true;
        const serial = ++request;
        if (manual) reads = 0;
        try {
          const result = await api(jobPath(id));
          if (!current() || serial !== request) return;
          job = result; reads++; warning = ''; cancelUnknown = false;
        } catch (error) {
          if (!current() || serial !== request) return;
          if (!job) throw error;
          warning = 'Не удалось обновить статус: ' + error.message + '. Нажмите «Обновить статус».';
          return;
        } finally {if (current() && serial === request) {loading = false; draw();}}
        schedule();
      }
      async function cancel(_, button) {
        if (!current() || busy || cancelUnknown || !(pending.has(job?.status) || job?.status === 'needs_input') || getMe?.()?.can?.write === false) return;
        busy = true; pause(); if (button) button.disabled = true;
        const confirmed = await confirmBox('Отменить копирование? Оставшиеся объекты не будут отправлены. Уже созданные объекты сохранятся.');
        if (!current()) return;
        if (!confirmed) {busy = false; draw(); schedule(); return;}
        const serial = ++request;
        try {
          const result = await api(jobPath(id) + '/cancel', {method:'POST'});
          if (!current()) return;
          job = result; warning = '';
        } catch (_) {
          if (!current()) return;
          cancelUnknown = true; warning = 'Не удалось получить результат отмены. Обновите статус перед дальнейшими действиями.';
        } finally {if (current() && serial === request) {loading = false; busy = false; draw();}}
        if (!cancelUnknown) schedule();
      }
      await refresh();
    };
    return {stop};
  };
})();

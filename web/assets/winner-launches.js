/* Private, read-only progress screen for launches explicitly requested in AI. */
(() => {
  'use strict';
  window.KTPWinnerLaunches = function (ui) {
    const {api, esc, SCREENS, getHandlers, setTitle, confirmBox, getMe, F} = ui;
    const activeStatuses = new Set(['queued', 'analyzing', 'preparing']);
    const labels = {queued:'Задание сохранено', analyzing:'Собираю статистику', preparing:'Готовлю запуск',
      needs_input:'Нужно уточнение', scheduled:'Кампании созданы по расписанию',
      partial:'Создана часть кампаний', needs_attention:'Результат требует проверки',
      cancelled:'Задание отменено', failed:'Не удалось завершить запуск'};
    let timer = null, generation = 0, activeHash = '';
    const pause = () => {if (timer !== null) clearTimeout(timer); timer = null;};
    const stop = () => {pause(); generation++;};
    window.addEventListener('hashchange', () => {if (location.hash !== activeHash) stop();});
    window.addEventListener('pagehide', stop);
    const money = value => value === null || value === undefined || !Number.isFinite(Number(value))
      ? 'не определён' : F.money(Number(value));
    const integer = value => Number.isFinite(Number(value)) ? F.int(Number(value)) : '-';
    const date = value => {
      if (!value) return 'Не определено';
      try {
        const parsed = new Date(value);
        if (!Number.isFinite(parsed.getTime())) return esc(value);
        return esc(new Intl.DateTimeFormat('ru-RU', {timeZone:'Europe/Samara', dateStyle:'long', timeStyle:'short'}).format(parsed));
      } catch (_) {return esc(value);}
    };
    const path = id => '/api/fb/winner-launches/' + encodeURIComponent(id);
    const link = id => '#winnerlaunch/' + encodeURIComponent(id);
    // Old jobs contain a single pair of IDs. Never infer three from a new UI default.
    const adsetsFor = campaign => Array.isArray(campaign.adsets) ? campaign.adsets
      : campaign.adset_id || campaign.ad_id ? [{slot:1, adset_id:campaign.adset_id, ad_id:campaign.ad_id,
        budget:campaign.budget, status:campaign.status}] : [];

    SCREENS.winnerlaunch = async (id, mount, alive) => {
      stop();
      activeHash = location.hash;
      const mine = generation, current = () => mine === generation && alive();
      setTitle('Запуск из ИИ', 'исторические прибыльные креативы');
      if (!id) {
        const result = await api('/api/fb/winner-launches');
        if (!current()) return;
        mount(`<div class="rp-shell"><a class="rp-link" href="#ai">← ИИ-помощник</a><h1>Запуски из ИИ</h1>
          ${(result.jobs || []).map(job => `<a class="card" href="${esc(link(job.id))}"><b>${esc(job.campaign_name || 'Keitaro #' + job.campaign_id)}</b><p class="small">${esc(labels[job.status] || job.status)}</p><span class="tiny muted">${date(job.due_samara)} · Самара</span></a>`).join('') || '<div class="card"><b>Заданий пока нет</b><p class="small muted">Попросите ИИ найти прибыльные креативы и запустить нужное количество кампаний.</p></div>'}</div>`);
        return;
      }
      let job = null, reads = 0, loading = false, busy = false, cancelUnknown = false, warning = '';
      let request = 0;
      function draw() {
        if (!current() || !job) return;
        const active = activeStatuses.has(job.status);
        const candidates = job.candidates || [], campaigns = job.campaigns || [];
        const perCampaign = job.structure === '1-3-1' ? 3 : 1;
        const expectedCampaigns = Math.max(candidates.length, campaigns.length);
        const expected = expectedCampaigns * perCampaign;
        const children = campaigns.flatMap(adsetsFor);
        const adsetCount = children.filter(child => child.adset_id).length;
        const adCount = children.filter(child => child.ad_id).length;
        const incomplete = job.status === 'scheduled' && (campaigns.filter(item => item.campaign_id).length !== expectedCampaigns
          || adsetCount !== expected || adCount !== expected);
        const canCancel = active && getMe?.()?.can?.write !== false;
        const choices = job.choices || {};
        const statusClass = incomplete || ['failed', 'needs_attention'].includes(job.status) ? 'sev-bad' : '';
        const scheduledText = job.source_guarded
          ? 'Время старта адсетов сохранено в Meta. Кампании пока на паузе: перед стартом проверяется свежий ROI. Для проверки сервер должен работать; пауза на 72 часа сохраняется.'
          : 'Время запуска сохранено в Meta. Модерация и фактические показы проверяются отдельно.';
        const title = incomplete ? 'Результат требует проверки' : job.status === 'scheduled' && job.source_guarded
          ? 'Кампании созданы · ожидают проверки ROI' : labels[job.status] || job.status;
        setTitle('Запуск из ИИ', job.campaign_name || 'Keitaro #' + job.campaign_id);
        mount(`<div class="rp-shell"><a class="rp-link" href="#winnerlaunch">← Все запуски из ИИ</a>
          <section class="card ${statusClass}" aria-live="polite"><span class="tiny muted">Keitaro #${esc(job.campaign_id)}</span>
            <h1>${esc(title)}</h1><p>${esc(job.campaign_name || '')}</p>
            <p class="small">${job.status === 'scheduled' ? scheduledText : active ? 'Можно закрыть экран: задание сохранено на сервере. Готовые кампании появятся здесь.' : job.status === 'needs_attention' ? 'Сначала проверьте уже созданные объекты в автопилоте. Повторный запуск может создать дубли.' : job.status === 'partial' ? 'Проверьте созданные кампании и причину остановки. Автоматическая повторная отправка отключена.' : job.status === 'cancelled' ? 'Новые объекты по этому заданию больше не отправляются. Уже созданные кампании доступны в автопилоте.' : job.status === 'needs_input' ? 'Передайте недостающие данные ИИ, чтобы подготовить точный запуск.' : 'Посмотрите результат и сообщения ниже.'}</p>
            <div class="rp-summary-row"><span>Начало · Самара (UTC+4)</span><b>${date(job.due_samara)}</b></div>
            <div class="rp-summary-row"><span>Дневной бюджет, всего</span><b>${esc(money(job.budget_total))}</b></div>
            <p class="small"><b>${perCampaign === 3 ? 'Схема 1–3–1' : 'Прежняя схема 1–1–1'}</b> · 1 кампания → ${integer(perCampaign)} ${perCampaign === 3 ? 'адсета' : 'адсет'} → по 1 объявлению</p>
            <p class="tiny muted">Кампаний создано: ${integer(campaigns.filter(item => item.campaign_id).length)} из ${integer(expectedCampaigns)} · Адсетов создано: ${integer(adsetCount)} из ${integer(expected)} · Объявлений создано: ${integer(adCount)} из ${integer(expected)} · Разных креативов: ${integer(job.unique_creative_count ?? candidates.length)}</p>
            ${incomplete ? '<p class="small" role="alert">Структура создана не полностью. Проверьте ID ниже; повторная отправка может создать дубли.</p>' : ''}
          </section>
          ${job.error ? `<div class="rp-notice bad" role="alert"><b>Что требует внимания</b><p>${esc(job.error)}</p></div>` : ''}
          ${job.source_guarded && job.status !== 'scheduled' ? `<div class="rp-notice warn" role="status">${esc(scheduledText)}</div>` : ''}
          ${(job.missing || []).length ? `<section class="card"><h2>Что нужно уточнить</h2><ul>${job.missing.map(value => `<li>${esc(value)}</li>`).join('')}</ul><a class="btn line" href="${job.conv_id ? '#ai/' + encodeURIComponent(job.conv_id) : '#ai'}">Уточнить в ИИ</a></section>` : ''}
          ${(choices.cabinets || []).length || (choices.rules || []).length || (choices.creative_counts || []).length || choices.budget_range ? `<section class="card"><h2>Доступные варианты</h2><p class="small muted">Напишите выбранный вариант в исходном диалоге ИИ.</p>${(choices.cabinets || []).length ? `<div><b>Кабинеты</b><ul>${choices.cabinets.map(choice => `<li>${esc(choice.name)} · ID <code>${esc(choice.id)}</code></li>`).join('')}</ul></div>` : ''}${(choices.rules || []).length ? `<div><b>Правила</b><ul>${choices.rules.map(choice => `<li>${esc(choice.name)} · ID <code>${esc(choice.id)}</code></li>`).join('')}</ul></div>` : ''}${(choices.creative_counts || []).length ? `<div><b>Состав запуска</b><ul>${choices.creative_counts.map(choice => `<li>${esc(choice.name)}</li>`).join('')}</ul></div>` : ''}${choices.budget_range ? `<p class="small">Дневной бюджет на адсет: ${esc(money(choices.budget_range[0]))} – ${esc(money(choices.budget_range[1]))}</p>` : ''}</section>` : ''}
          ${warning ? `<div class="rp-notice warn" role="status">${esc(warning)}</div>` : ''}
          ${candidates.length ? `<section class="card"><h2>Выбранные креативы</h2><p class="small muted">Статистика за период анализа. Бюджет указан на один адсет в день.</p>${candidates.map(candidate => `<article class="rp-detail"><b>${esc(candidate.filename)}</b><p class="small">Прибыль ${esc(money(candidate.profit))} · Лидов ${integer(candidate.leads)} · Апрувов ${integer(candidate.sales)}</p><span class="small muted">На адсет: ${esc(money(candidate.budget))} / день${candidate.small_sample || Number(candidate.sales) < 2 || Number(candidate.leads) < 10 ? ' · Небольшая выборка' : ''}</span></article>`).join('')}</section>` : ''}
          ${campaigns.length ? `<section class="card"><h2>Созданные кампании</h2>${campaigns.map(campaign => {
            const rows = adsetsFor(campaign);
            const total = rows.length && rows.every(row => row.budget !== null && row.budget !== undefined && Number.isFinite(Number(row.budget)))
              ? rows.reduce((sum, row) => sum + Number(row.budget), 0) : null;
            return `<article class="rp-detail"><b>${esc(campaign.filename)}</b><p class="small">Campaign ${esc(campaign.campaign_id || 'ожидается')}</p><p class="small"><b>На кампанию: ${esc(money(total))} / день</b></p>${rows.map((row, index) => `<div class="small"><p><b>Адсет ${esc(row.slot ?? index + 1)}</b> · Adset <code>${esc(row.adset_id || 'ожидается')}</code> · Ad <code>${esc(row.ad_id || 'ожидается')}</code></p><p class="tiny muted">На адсет: ${esc(money(row.budget))} / день · ${esc(row.status === 'guarded' ? 'Ожидает проверки ROI перед стартом' : row.status || '')}</p></div>`).join('')}</article>`;
          }).join('')}<a class="btn line" href="#autopilot">Проверить в автопилоте</a></section>` : ''}
          <div class="rp-actions"><button class="btn line" data-act="winnerrefresh" ${loading || busy ? 'disabled' : ''}>Обновить статус</button>${canCancel ? `<button class="btn line" data-act="winnercancel" ${busy || cancelUnknown ? 'disabled' : ''}>${busy ? 'Отменяю…' : 'Отменить оставшуюся подготовку'}</button>` : ''}<a class="btn line" href="#ai">ИИ-помощник</a></div>
          ${canCancel ? '<p class="tiny muted">Отмена прекращает отправку оставшихся объектов. Созданные кампании останавливаются отдельно в автопилоте.</p>' : ''}</div>`);
        getHandlers().winnerrefresh = () => refresh(true);
        getHandlers().winnercancel = cancel;
      }
      function schedule() {
        pause();
        if (!current() || cancelUnknown || busy || !activeStatuses.has(job?.status)) return;
        if (reads >= 60) {warning = 'Автообновление приостановлено. Нажмите «Обновить статус», чтобы продолжить.'; draw(); return;}
        timer = setTimeout(() => {timer = null; return refresh(false);}, 5000);
      }
      async function refresh(manual = false) {
        if (!current() || loading || busy) return;
        pause();
        loading = true;
        const serial = ++request;
        if (manual) reads = 0;
        try {
          const result = await api(path(id));
          if (!current() || serial !== request) return;
          job = result; reads++; warning = ''; cancelUnknown = false;
        } catch (error) {
          if (!current() || serial !== request) return;
          if (!job) throw error;
          warning = 'Не удалось обновить статус: ' + error.message + '. Нажмите «Обновить статус».';
          return;
        } finally {
          if (current() && serial === request) {loading = false; draw();}
        }
        schedule();
      }
      async function cancel(_, button) {
        if (!current() || busy || cancelUnknown || !activeStatuses.has(job?.status)) return;
        busy = true; pause(); button.disabled = true;
        const confirmed = await confirmBox('Отменить оставшуюся подготовку? Уже созданные кампании продолжат работать по своему расписанию.');
        if (!current()) return;
        if (!confirmed) {busy = false; draw(); schedule(); return;}
        const serial = ++request;
        try {
          job = await api(path(id) + '/cancel', {method:'POST'});
          if (!current()) return;
          warning = '';
        } catch (_) {
          if (!current()) return;
          cancelUnknown = true;
          warning = 'Не удалось получить результат отмены. Обновите статус перед дальнейшими действиями.';
        } finally {
          if (current() && serial === request) {loading = false; busy = false; draw();}
        }
        if (!cancelUnknown) schedule();
      }
      await refresh();
    };
    return {stop};
  };
})();

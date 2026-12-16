/* KT Pilot Mini App. Vanilla JS, no build step. Adaptive Light + Dark theme. */
(() => {
  'use strict';
  const tg = window.Telegram && window.Telegram.WebApp;
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const view = $('#view');
  const qs = new URLSearchParams(location.search);
  const DEV = qs.get('dev') || '';
  const MY_VERSION = (() => { try { return new URL(document.currentScript.src).searchParams.get('v') || ''; } catch (e) { return ''; } })();

  // ------------------------------------------------------------------ utils
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const nf = (d) => new Intl.NumberFormat('ru-RU', { minimumFractionDigits: d, maximumFractionDigits: d });
  const F = {
    int: (v) => (v == null || isNaN(v) ? '·' : nf(0).format(Math.round(+v))),
    num: (v, d = 2) => (v == null || isNaN(v) ? '·' : nf(d).format(+v)),
    reportMoney: (value, currency, amounts = {}) => {
      const amount = (n, code) => `${F.num(n)}${code ? ' ' + code : ''}`;
      if (Number.isFinite(value)) return amount(value, currency);
      return Object.entries(amounts || {}).filter(([, n]) => Number.isFinite(n))
        .map(([code, n]) => amount(n, code)).join(' / ') || '·';
    },
    money: (v) => {
      if (v == null || isNaN(v)) return '·';
      const a = Math.abs(+v), s = +v < 0 ? '-' : '';
      if (a < 0.0005) return '$0';
      if (a >= 100) return `${s}$${nf(0).format(Math.round(a))}`;
      if (a >= 1) return `${s}$${nf(2).format(a)}`;
      return `${s}$${nf(3).format(a)}`;
    },
    pct: (v, d = 1) => (v == null || isNaN(v) ? '·' : `${nf(d).format(+v)}%`),
    moneyShort: (v) => {
      if (v == null || isNaN(v)) return '·';
      const a = Math.abs(+v), s = +v < 0 ? '-' : '';
      if (a < 0.0005) return '$0';
      if (a >= 10) return `${s}$${nf(0).format(Math.round(a))}`;
      return `${s}$${nf(2).format(a)}`;
    },
    short: (v) => {
      if (v == null || isNaN(v)) return '·';
      const a = Math.abs(+v);
      if (a >= 1e6) return `${nf(1).format(v / 1e6)} млн`;
      if (a >= 1e4) return `${nf(1).format(v / 1e3)}k`;
      return nf(0).format(Math.round(v));
    },
  };
  let META = { metrics: [], dimensions: [], default_metrics: [], min_clicks: 300 };
  let ME = null;
  const mkind = (k) => (META.metrics.find((m) => m.key === k) || {}).kind || 'int';
  const mlabel = (k) => (META.metrics.find((m) => m.key === k) || {}).label || k;
  const dlabel = (k) => (META.dimensions.find((d) => d.key === k) || {}).label || k;
  function fm(k, v) {
    const kind = mkind(k);
    if (v == null) return '·';
    if (kind === 'money') return F.money(v);
    if (kind === 'pct') return F.pct(v, k === 'roi' ? 0 : (k === 'cr' ? 2 : 1));
    return F.int(v);
  }
  const pref = (k, d) => { try { return localStorage.getItem('ktp.' + k) ?? d; } catch (e) { return d; } };
  const setPref = (k, v) => { try { localStorage.setItem('ktp.' + k, v); } catch (e) { /* private mode */ } };
  const hap = (t) => { try { if (t === 'light') tg.HapticFeedback.impactOccurred('light'); else tg.HapticFeedback.notificationOccurred(t); } catch (e) { /* not in TG */ } };
  function resolvedTheme() {
    const saved = pref('theme', 'auto');
    if (saved === 'light' || saved === 'dark') return saved;
    if (tg && tg.initData && (tg.colorScheme === 'dark' || tg.colorScheme === 'light')) return tg.colorScheme;
    try { if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) return 'dark'; } catch (e) { /* no matchMedia */ }
    return 'light';
  }
  function applyTheme() {
    const t = resolvedTheme();
    const root = document.documentElement;
    if (root && root.dataset) root.dataset.theme = t;
    const tb = $('#btn-theme');
    if (tb) {
      const mode = pref('theme', 'auto');
      tb.textContent = t === 'dark' ? '☾' : '☀';
      tb.title = mode === 'auto' ? `Тема: авто (${t === 'dark' ? 'тёмная' : 'светлая'})` : `Тема: ${t === 'dark' ? 'тёмная' : 'светлая'}`;
      tb.setAttribute('aria-label', tb.title);
    }
    if (tg) {
      const bg = t === 'dark' ? '#0D1117' : '#F3F5F8';
      const bar = t === 'dark' ? '#161B22' : '#FFFFFF';
      try { tg.setHeaderColor(bg); tg.setBackgroundColor(bg); tg.setBottomBarColor && tg.setBottomBarColor(bar); } catch (e) { /* old clients */ }
    }
  }
  function toggleTheme() {
    const next = resolvedTheme() === 'dark' ? 'light' : 'dark';
    setPref('theme', next);
    applyTheme();
    hap('light');
  }
  const periodLabel = { today: 'Сегодня', yesterday: 'Вчера', '3d': '3 дня', '7d': '7 дней', '10d': '10 дней', '14d': '14 дней', '30d': '30 дней' };

  // ------------------------------------------------------------------ api
  async function api(path, opts = {}) {
    const headers = { 'X-Init-Data': (tg && tg.initData) || '' };
    if (DEV) headers['X-Dev-User'] = DEV;
    if (opts.body) headers['Content-Type'] = 'application/json';   // files go as `form`, which sets its own
    const body = opts.form || (opts.body ? JSON.stringify(opts.body) : undefined);
    const r = await fetch(path, { method: opts.method || (body ? 'POST' : 'GET'), headers, body, cache: opts.cache, signal: opts.signal });
    let js = null;
    try { js = await r.json(); } catch (e) { /* empty */ }
    if (!r.ok) { const err = new Error((js && js.error) || `Ошибка ${r.status}`); err.status = r.status; err.field = js && js.field; err.code = js && js.code; err.conflicts = js?.conflicts; err.retryAfter = r.headers?.get?.('Retry-After'); throw err; }
    return js;
  }

  // ------------------------------------------------------------------ ui helpers
  function toast(msg, kind = '', action = null) {
    const t = $('#toast');
    t.textContent = action ? `${msg} · Открыть` : msg; t.className = `toast ${kind}${action ? ' act' : ''}`; t.hidden = false;
    t.onclick = action ? () => { t.hidden = true; action(); } : null;
    clearTimeout(toast._t); toast._t = setTimeout(() => { t.hidden = true; }, action ? 8000 : 3200);
  }

  // AI answers are tracked here, independent of the screen: leaving the chat never loses an answer
  const Jobs = {
    map: new Map(), listeners: new Set(), running: false,
    watch(id, conv, progress) {
      if (!id || this.map.has(id)) return;
      this.map.set(id, { conv, progress: progress || [] });
      setAiDot(true); this.loop();
    },
    pendingFor(conv) { for (const [id, j] of this.map) if (j.conv === conv) return id; return null; },
    on(fn) { this.listeners.add(fn); },
    async loop() {
      if (this.running) return;
      this.running = true;
      while (this.map.size) {
        await new Promise((r) => setTimeout(r, 1000));
        for (const [id, info] of [...this.map]) {
          let j;
          try { j = await api(`/api/ask/${id}`); } catch (e) { if (e.status === 404) this.map.delete(id); continue; }
          info.progress = j.progress || [];
          if (j.status !== 'running') this.map.delete(id);
          this.listeners.forEach((fn) => { try { fn({ id, conv: info.conv, job: j }); } catch (e) { /* screen gone */ } });
          if (j.status !== 'running' && !(current.name === 'ai' && current.arg === info.conv)) {
            toast(j.status === 'done' ? 'Ответ ИИ готов' : 'ИИ не смог ответить', j.status === 'done' ? 'good' : 'bad', () => go(`ai/${info.conv}`));
            hap(j.status === 'done' ? 'success' : 'error');
          }
        }
      }
      this.running = false; setAiDot(false);
    },
  };
  function setAiDot(on) { const d = $('#ai-dot'); if (d) d.hidden = !on; }
  const sheet = {
    opener: null, onClose: null, version: 0,
    open(html, bind, onClose = null) {
      const wasHidden = $('#sheet').hidden;
      const previousClose = sheet.onClose; sheet.onClose = null;
      if (previousClose) previousClose();
      if (wasHidden) {
        sheet.opener = document.activeElement;
        if (!mainBtn.saved) mainBtn.remember();
        mainBtn.hide();
      }
      sheet.version++;
      const b = $('#sheet-body');
      b.innerHTML = html; $('#sheet').hidden = false; $('#app').inert = true;
      sheet.onClose = onClose;
      if (bind) bind(b);
      // Every sheet, including menus and pickers, has a keyboard-accessible exit.
      b.insertAdjacentHTML('afterbegin', '<button class="icon-btn sheet-close" data-close aria-label="Закрыть диалог">✕</button>');
      b.setAttribute('aria-label', ($('b', b) || {}).textContent || 'KT Pilot');
      const first = sheet.focusable()[0]; (first || b).focus();
      if (tg && tg.BackButton) tg.BackButton.show();
    },
    focusable() {
      return $$('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])', $('#sheet-body'))
        .filter((el) => !el.disabled && !el.hidden && el.getClientRects().length);
    },
    close(restoreFocus = true) {
      if ($('#sheet').hidden) return;
      const done = sheet.onClose; sheet.onClose = null; sheet.version++;
      $('#sheet').hidden = true; $('#sheet-body').innerHTML = ''; $('#app').inert = false;
      mainBtn.restore();
      if (tg && tg.BackButton) {
        const nested = NESTED.has(current.name) || (current.name === 'ai' && current.arg);
        nested ? tg.BackButton.show() : tg.BackButton.hide();
      }
      if (restoreFocus && sheet.opener && sheet.opener.isConnected) sheet.opener.focus();
      sheet.opener = null;
      if (done) done();
    },
  };
  $('#sheet').addEventListener('click', (e) => { if (e.target.closest('[data-close]')) sheet.close(); });
  window.addEventListener('keydown', (e) => {
    if ($('#sheet').hidden) return;
    if (e.key === 'Escape') { e.preventDefault(); sheet.close(); return; }
    if (e.key !== 'Tab') return;
    const items = sheet.focusable(), first = items[0], last = items[items.length - 1];
    if (!first) { e.preventDefault(); $('#sheet-body').focus(); return; }
    if (e.shiftKey && (document.activeElement === first || !$('#sheet-body').contains(document.activeElement))) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && (document.activeElement === last || !$('#sheet-body').contains(document.activeElement))) { e.preventDefault(); first.focus(); }
  });

  const mainBtn = {
    fn: null, saved: null, active: true,
    set(text, fn, active = true) {
      if (!tg?.initData || !tg.MainButton) return false;
      if (this.fn) tg.MainButton.offClick(this.fn);
      this.fn = fn; this.active = active;
      try { if (tg.MainButton.hideProgress) tg.MainButton.hideProgress(); } catch (e) { /* old clients */ }
      tg.MainButton.setParams({ text, color: '#2255D4', text_color: '#FFFFFF', is_visible: true, is_active: active });
      tg.MainButton.onClick(fn); return true;
    },
    busy(text) {
      if (!tg?.initData || !tg.MainButton) return false;
      if (this.fn) { tg.MainButton.offClick(this.fn); this.fn = null; }
      this.active = false;
      tg.MainButton.setParams({ text, color: '#2255D4', text_color: '#FFFFFF', is_visible: true, is_active: false });
      try { if (tg.MainButton.showProgress) tg.MainButton.showProgress(false); } catch (e) { /* old clients */ }
      return true;
    },
    hide() { if (!tg || !tg.MainButton) return; if (this.fn) tg.MainButton.offClick(this.fn); this.fn = null; try { if (tg.MainButton.hideProgress) tg.MainButton.hideProgress(); } catch (e) { /* old clients */ } tg.MainButton.hide(); },
    primary(text, fn, active) {
      if (!tg?.initData || !tg.MainButton) return false;
      if (!$('#sheet').hidden) { this.saved = {text, fn, active}; return true; }
      return this.set(text, fn, active);
    },
    remember() { this.saved = this.fn ? { text: tg.MainButton.text, fn: this.fn, active: this.active } : null; },
    restore() { this.hide(); if (this.saved) { this.set(this.saved.text, this.saved.fn, this.saved.active); this.saved = null; } },
  };

  function chips(items, active, act, extra = '') {
    return `<div class="chips">${items.map(([v, l]) => `<button class="chip ${String(v) === String(active) ? 'on' : ''}" data-act="${act}" data-v="${esc(v)}" ${extra}>${esc(l)}</button>`).join('')}</div>`;
  }
  const delta = (v, invert = false) => {
    if (v == null || Math.abs(v) < 0.05) return '';
    const good = invert ? v < 0 : v > 0;
    return ` <i class="${v === 0 ? '' : (good ? 'up' : 'down')}">${v > 0 ? '+' : ''}${F.num(v, Math.abs(v) >= 10 ? 0 : 1)}%</i>`;
  };
  const pp = (v) => (v == null ? '' : ` <i class="${v >= 0 ? 'up' : 'down'}">${v > 0 ? '+' : ''}${F.num(v, 1)} п.п.</i>`);
  const skeleton = (n = 3) => Array.from({ length: n }, () => '<div class="skel"></div>').join('');
  const empty = (t, sub = '') => `<div class="empty"><b>${esc(t)}</b>${sub ? `<span class="small">${esc(sub)}</span>` : ''}</div>`;
  const technical = (...values) => {
    const lines = values.flat().filter((v) => v != null && v !== '');
    return lines.length ? `<details class="technical"><summary>Технические детали</summary><pre>${esc(lines.join('\n'))}</pre></details>` : '';
  };
  const errorBanner = (message, error, retry, hint = '') => `<div class="banner bad flow-error"><b role="alert">${esc(message)}</b>${hint}
    ${retry ? `<button type="button" class="btn line sm" data-act="${esc(retry)}">Повторить</button>` : ''}
    ${technical(error?.message || error, error?.code, error?.status, (error?.conflicts || []).map((c) => `${c.code}: ${c.message}`))}</div>`;

  function spark(series, key, h = 64) {
    const vals = series.map((p) => +p[key] || 0);
    if (vals.length < 2) return '<div class="muted small">Мало точек для графика</div>';
    const w = 300, max = Math.max(...vals, 0), min = Math.min(...vals, 0), rng = max - min || 1;
    const x = (i) => (i / (vals.length - 1)) * w, y = (v) => h - 6 - ((v - min) / rng) * (h - 14);
    const line = vals.map((v, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
    const zero = y(0).toFixed(1);
    const last = vals.length - 1;
    const lbl = (p) => (String(p.x).length > 5 ? String(p.x).slice(5).split('-').reverse().join('.') : `${p.x}:00`);
    return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">
      <line x1="0" x2="${w}" y1="${zero}" y2="${zero}" stroke="var(--line)" stroke-width="1"/>
      <path d="${line} L${w},${zero} L0,${zero} Z" fill="var(--accent-soft)"/>
      <path d="${line}" fill="none" stroke="var(--accent)" stroke-width="2" vector-effect="non-scaling-stroke"/>
      <circle cx="${x(last)}" cy="${y(vals[last])}" r="3.5" fill="var(--accent)"/></svg>
      <div class="chart-x"><span>${esc(lbl(series[0]))}</span><span>max ${esc(fm(key, max))}</span><span>${esc(lbl(series[last]))}</span></div>`;
  }

  // ------------------------------------------------------------------ router
  const TAB_OF = { home: 'home', bundles: 'bundles', campaign: 'bundles', reports: 'reports', report: 'reports', builder: 'reports', quality: 'reports', fb: 'reports', launch: 'reports', running: 'reports', autopilot: 'reports', rulepresets: 'reports', rulepreset: 'reports', rulelimits: 'reports', batch: 'reports', ai: 'ai', actions: 'actions', team: 'home', settings: 'home' };
  TAB_OF.winnerlaunch = 'ai';
  TAB_OF.campaigncopy = 'ai';
  const FB_TAB = { launch: 'launch', launchplan: 'launch', batch: 'launch', autopilot: 'autopilot', running: 'autopilot', autorules: 'autorules' };
  TAB_OF.autorules = TAB_OF.launchplan = 'reports';
  const NESTED = new Set(['campaign', 'report', 'builder', 'quality', 'fb', 'launch', 'running', 'autopilot', 'autorules', 'launchplan', 'rulepresets', 'rulepreset', 'rulelimits', 'batch', 'team', 'settings', 'winnerlaunch', 'campaigncopy']);
  let seq = 0, handlers = {}, current = { name: 'home', arg: '' };

  function parse() {
    const h = decodeURIComponent(location.hash.slice(1) || 'home');
    const i = h.indexOf('/');
    return i < 0 ? { name: h, arg: '' } : { name: h.slice(0, i), arg: h.slice(i + 1) };
  }
  function go(hash) { if (location.hash === '#' + hash) render(); else location.hash = hash; }
  function setTitle(t, sub = '') { $('#title').textContent = t; $('#subtitle').textContent = sub; }

  const providerChoices = new Map();
  const lastBulkaSetup = new Map();
  const providerKey = () => `fb.provider.${ME?.team || ''}.${ME?.user?.id ?? ''}`;
  const hasFbTool = (screen) => screen === 'launch' ? ME?.fb_launch : ME?.fb;
  function selectedProvider(screen) {
    if (!ME?.bulka) return 'fbtool';
    if (!hasFbTool(screen)) return 'bulka';
    const explicit = current.arg.split('/')[0];
    if (current.name === screen && ['bulka', 'fbtool'].includes(explicit)) return explicit;
    const key = providerKey();
    const teamDefault = ME.fb_default_provider === 'bulka' ? 'bulka' : 'fbtool';
    return (providerChoices.get(key) || pref(key, teamDefault)) === 'bulka' ? 'bulka' : 'fbtool';
  }
  function showProviderChoice(screen) {
    const field = $('#fb-provider');
    field.hidden = !ME?.bulka || !['fb', 'launch'].includes(screen);
    if (field.hidden) return;
    const tool = $('#fb-source-tool');
    tool.disabled = !hasFbTool(screen);
    tool.checked = selectedProvider(screen) === 'fbtool';
    $('#fb-source-bulka').checked = !tool.checked;
  }
  $('#fb-provider').addEventListener('change', (event) => {
    const {value} = event.target;
    if (!['fbtool', 'bulka'].includes(value) || event.target.disabled) return;
    providerChoices.set(providerKey(), value);
    setPref(providerKey(), value);
    if (current.name==='launch' && value==='bulka' && lastBulkaSetup.get(providerKey())) go('launch/bulka/'+encodeURIComponent(lastBulkaSetup.get(providerKey())));
    else if (['bulka','fbtool'].includes(current.arg.split('/')[0])) go(current.name + '/' + value);
    else render();
  });

  async function render() {
    const my = ++seq;
    current = parse();
    handlers = {};
    Jobs.listeners.clear();
    // a sheet belongs to the screen that opened it: leaving the screen (Back, a link) must not leave it hanging
    if (!$('#sheet').hidden) sheet.close(false);
    mainBtn.hide();
    const markPage = (a, active) => {
      a.classList.toggle('on', active);
      if (active) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    };
    $$('.tabs a').forEach((a) => markPage(a, a.dataset.tab === (TAB_OF[current.name] || 'home')));
    showProviderChoice(current.name);
    $('#fb-nav').hidden = !ME?.fb_launch || !FB_TAB[current.name];
    $$('#fb-nav a').forEach((a) => markPage(a, a.dataset.fbTab === FB_TAB[current.name]));
    const nested = NESTED.has(current.name) || (current.name === 'ai' && current.arg);
    if (tg && tg.BackButton) { nested ? tg.BackButton.show() : tg.BackButton.hide(); }
    document.body.classList.toggle('with-composer', current.name === 'ai' && !!current.arg);
    view.innerHTML = skeleton(4);
    window.scrollTo(0, 0);
    const screen = SCREENS[current.name] || SCREENS.home;
    const mount = (html) => { if (my !== seq) return false; view.innerHTML = html; return true; };
    try { await screen(current.arg, mount, () => my === seq); } catch (e) {
      if (my !== seq) return;
      view.innerHTML = errorBanner('Не удалось загрузить экран', e, 'retry');
      handlers.retry = () => render();
    }
    if (my === seq) decorate();
  }

  // horizontal scrollers get a fade on the right edge while there is more content to the right
  function decorate(root = document) {
    $$('.chips, .tbl-wrap', root).forEach((el) => {
      const upd = () => el.classList.toggle('more', el.scrollWidth - el.clientWidth - el.scrollLeft > 4);
      upd();
      if (!el._deco) { el.addEventListener('scroll', upd, { passive: true }); el._deco = true; }
    });
  }
  window.addEventListener('resize', () => decorate());
  view.addEventListener('keydown', (e) => {
    const cabinet = e.target.closest('input[type=checkbox][data-change=adpick]');
    if (cabinet && e.key === 'Enter') {
      e.preventDefault();
      if (!e.repeat && !cabinet.disabled) cabinet.click();
      return;
    }
    const t = e.target.closest('[role=button][data-act]');
    if (t && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); t.click(); }
  });
  window.addEventListener('hashchange', render);
  view.addEventListener('click', (e) => {
    const t = e.target.closest('[data-act]');
    if (!t || !view.contains(t)) return;
    const fn = handlers[t.dataset.act];
    // a checkbox must keep its own toggle: preventDefault on its click undoes it after the handler has already
    // sent the new state (seen live: duplication switched on nine times while the box kept showing «off»)
    if (fn) { if (t.type !== 'checkbox' && t.type !== 'radio') e.preventDefault(); fn(t.dataset, t, e); }
  });
  view.addEventListener('change', (e) => {
    const t = e.target.closest('[data-change]');
    if (t && handlers[t.dataset.change]) handlers[t.dataset.change](t.value, t, e);
  });
  view.addEventListener('input', (e) => {
    const t = e.target.closest('[data-input]');
    if (t && handlers[t.dataset.input]) handlers[t.dataset.input](t.value, t, e);
  });
  window.addEventListener('scroll', () => $('.top').classList.toggle('scrolled', window.scrollY > 4), { passive: true });

  // ------------------------------------------------------------------ screens
  const SCREENS = {};

  // ---------- Сводка
  SCREENS.home = async (_, mount) => {
    const period = pref('home.period', 'yesterday');
    setTitle('Сводка', ME ? `${ME.team} · ${ME.user.first_name || ''} · ${ME.user.role_label}` : '');
    const s = await api(`/api/summary?period=${encodeURIComponent(period)}`);
    const c = s.current, d = s.delta_pct, p = s.delta_pp;
    const chartKey = pref('home.chart', 'conversions');
    const probs = s.problems || [];
    const prevLabel = s.previous.from === s.previous.to ? shortDate(s.previous.from) : `${shortDate(s.previous.from)}-${shortDate(s.previous.to)}`;
    const profitDelta = c.profit != null && s.before.profit != null ? c.profit - s.before.profit : null;
    const roiCls = c.roi == null ? 'gray' : c.roi >= 0 ? 'good' : 'bad';
    const onboarded = pref('onboarded', '') === '1';
    const botLabel = ME.bot ? `@${esc(ME.bot)}` : 'бота в Telegram';
    const tzLabel = esc(ME.timezone || 'UTC');
    const html = `
      ${chips([['today', 'Сегодня'], ['yesterday', 'Вчера'], ['7d', '7 дней'], ['30d', '30 дней']], period, 'period')}
      ${ME.capabilities && ME.capabilities.tracker === false ? '<div class="banner">Трекер ещё не подключён. Задайте <code>KEITARO_URL</code> и <code>KEITARO_API_KEY</code> в настройках сервера, чтобы видеть статистику кампаний и связок.</div>' : ''}
      ${ME.group_mode && ME.can.owner && !ME.group && ME.bot ? `<div class="banner info">Добавьте ${botLabel} в группу команды в Telegram и сделайте администратором: туда пойдут утренние сводки и алерты, а баеры смогут спрашивать прямо в чате.</div>` : ''}
      ${ME.group_mode ? '' : `<div class="card"><div class="row"><div class="stack" style="gap:0"><b class="small">Сводка и алерты в личку</b>
        <span class="tiny muted">Утренняя сводка в ${esc(ME.digest_hour || '10')}:00 (${tzLabel}) и сигналы по вашим кампаниям от ${botLabel}</span></div>
        <label class="switch"><input type="checkbox" id="notify-t" ${ME.notify ? 'checked' : ''} aria-label="Сводка и алерты в личку"><span></span></label></div></div>`}
      ${ME.fb_launch ? `<div class="card fbcard"><div class="row"><b>Facebook · автопилот</b>
          ${ME.fb_pending ? `<span class="pill warn">ждут ответа: ${ME.fb_pending}</span>` : '<a class="pill acc" href="#autopilot">состояние и ошибки ›</a>'}</div>
        <span class="tiny muted">${ME.bulka ? 'В мастере запуска выберите FB Tool или Булку.' : 'Запуск: кабинет → кампания Keitaro → креативы. Дальше автопилот сам следит за расходом и лидами и останавливает плохие адсеты.'}</span>
        <div class="btns"><a class="btn sm" href="#launch">Запустить рекламу</a><a class="btn sm line" href="#autopilot">Кампании и автопилот</a></div></div>` : ME.bulka ? '<div class="card flow-panel"><b>Реклама в Facebook</b><div class="btns"><a class="btn" href="#launch">Запуск через Булку</a><a class="btn line" href="#fb">Отчёт Булки</a></div></div>' : ''}
      ${ME.fb_agent ? `<a class="card fbagent" href="/fb/"><div class="row"><div class="stack" style="gap:2px">
        <b>Facebook: автозалив и автоправила</b><span class="tiny muted">Запуск кампаний 1-3-1, пауза и включение адсетов по правилам, дублирование связок</span></div>
        <span class="go" aria-hidden="true">›</span></div></a>` : ''}
      ${onboarded ? '' : `<div class="card onboard"><b>Как пользоваться KT Pilot</b><ol>
        <li>Здесь главное за период и то, что требует внимания.</li>
        <li>«Связки» показывают, что масштабировать и что выключать. Доли офферов меняются прямо в карточке кампании.</li>
        <li>${ME.group_mode ? 'В группе спросите' : 'В чате с'} ${botLabel}${ME.group_mode ? '' : ' спросите'} что угодно. Изменения применяются только вашей кнопкой, с откатом.</li></ol>
        <button class="btn sm ghost" data-act="onboarded" style="justify-self:start">Понятно</button></div>`}
      <div class="card hero">
        <div class="row"><span class="lbl">Профит · ${esc(s.period.label)}</span><span class="tiny muted">сравнение с ${esc(prevLabel)}</span></div>
        <div class="main"><span class="big ${(c.profit || 0) < 0 ? 'down' : ''}">${F.money(c.profit)}</span>
          <span class="pill ${roiCls}">ROI ${F.pct(c.roi, 0)}</span>
          ${profitDelta ? `<span class="small ${profitDelta > 0 ? 'up' : 'down'}">${profitDelta > 0 ? '+' : ''}${F.money(profitDelta)}</span>` : ''}</div>
        <div class="sub"><span>Доход <b>${F.money(c.sale_revenue)}</b>${delta(d.sale_revenue)}</span><span>Расход <b>${F.money(c.cost)}</b>${delta(d.cost, true)}</span>
          <span>Холд <b>${F.money(c.lead_revenue)}</b></span><span>Прогноз <b>${F.money(c.forecast)}</b></span></div>
      </div>
      <div class="kpis kpis4">
        <div class="kpi"><small>Лиды</small><b>${F.int(c.conversions)}</b>${delta(d.conversions)}<div class="sub">CR ${F.pct(c.cr, 2)}</div></div>
        <div class="kpi"><small>Продажи</small><b>${F.int(c.sales)}</b>${delta(d.sales)}<div class="sub">апрув ${F.pct(c.approve)}${pp(p.approve)}</div></div>
        <div class="kpi"><small>Цена лида</small><b>${F.money(c.conversions ? c.cost / c.conversions : null)}</b><div class="sub">${c.sales ? `продажа ${F.money(c.cost / c.sales)}` : 'продаж пока нет'}</div></div>
        <div class="kpi"><small>Клики</small><b>${F.short(c.clicks)}</b>${delta(d.clicks)}<div class="sub">EPC ${F.money(c.epc)}</div></div>
      </div>
      <div class="card">
        <div class="row"><span class="lbl">${s.period.from === s.period.to ? 'По часам' : 'По дням'}</span>
          ${chips([['conversions', 'Лиды'], ['sale_revenue', 'Доход'], ['profit', 'Профит'], ['clicks', 'Клики']], chartKey, 'chart')}</div>
        ${spark(s.series || [], chartKey)}
        <div class="tiny muted">Прогноз = доход + холд × апрув обработанных лидов (${F.pct(c.approve_decided)})</div>
      </div>
      <div class="h2">Требует внимания <span class="pill ${probs.length ? 'bad' : 'good'}">${probs.length || 'всё спокойно'}</span></div>
      ${probs.length ? `<div class="list">${probs.slice(0, 8).map(problemCard).join('')}</div>` : '<div class="card sev-good small">Офферы конвертят, лиды идут, аномалий нет.</div>'}
      ${(s.by_buyer || []).length > 1 ? `<div class="h2">По баерам</div>${buyersTable(s.by_buyer)}` : ''}
      ${s.fb ? `<div class="card click sev-info" data-act="nav" data-to="fb"><div class="row"><b>Аккаунты FB</b><span class="pill ${s.fb.active ? 'good' : 'bad'}">${s.fb.active} из ${s.fb.total} работают</span></div>
        <span class="small muted">${s.fb.ad_issues ? `Объявлений с проблемами модерации: ${s.fb.ad_issues}. ` : ''}Расход, CPM, CTR и ROI по объявлениям →</span></div>` : ''}
      <div class="grid2">
        <button class="preset" data-act="nav" data-to="quality"><b>Качество данных</b><span>Макросы, пиксели, плейсменты</span></button>
        <button class="preset" data-act="nav" data-to="ai/new"><b>Спросить ИИ</b><span>Любой вопрос о трафике</span></button>
      </div>`;
    if (!mount(html)) return;
    handlers.period = (ds) => { setPref('home.period', ds.v); render(); };
    handlers.chart = (ds) => { setPref('home.chart', ds.v); render(); };
    handlers.nav = (ds) => go(ds.to);
    handlers.onboarded = (ds, el) => { setPref('onboarded', '1'); el.closest('.card').remove(); };
    const nt = $('#notify-t');
    if (nt) nt.onchange = async () => {
      try { const r = await api('/api/me/notify', { body: { on: nt.checked } }); ME.notify = r.notify; hap('light');
        toast(r.notify ? 'Буду присылать сводку и алерты в личку' : 'Сводку и алерты больше не присылаю'); } catch (e) { nt.checked = !nt.checked; toast(e.message, 'bad'); }
    };
    bindProblemHandlers(probs);
  };
  const shortDate = (iso) => (iso ? `${iso.slice(8, 10)}.${iso.slice(5, 7)}` : '');

  function problemCard(p, i) {
    const sev = { bad: 'sev-bad', warn: 'sev-warn' }[p.severity] || 'sev-info';
    const sug = p.suggestion && p.suggestion.type === 'disable_offer' && ME.can.write;
    return `<div class="card ${sev}"><b>${esc(p.title)}</b><span class="small">${esc(p.text)}</span>
      <div class="btns">${sug ? `<button class="btn sm danger" data-act="p_disable" data-i="${i}">Выключить оффер</button>` : ''}
      ${p.campaign_id ? `<button class="btn sm line" data-act="nav" data-to="campaign/${p.campaign_id}">Кампания</button>` : ''}
      <button class="btn sm ghost" data-act="p_ask" data-i="${i}">Разобрать с ИИ</button></div></div>`;
  }
  function bindProblemHandlers(probs) {
    handlers.p_ask = (ds) => { const p = probs[+ds.i]; askAI(`Разбери сигнал и предложи, что сделать: ${p.title}. ${p.text}${p.campaign_id ? ` (кампания #${p.campaign_id})` : ''}`); };
    handlers.p_disable = async (ds) => {
      const p = probs[+ds.i];
      try {
        const a = await api('/api/plan/offers', { body: { stream_id: p.suggestion.stream_id, changes: [{ offer_id: p.suggestion.offer_id, enabled: false }], reason: p.text } });
        actionSheet(a);
      } catch (e) { toast(e.message, 'bad'); hap('error'); }
    };
  }
  function buyersTable(rows) {
    return `<div class="tbl-wrap"><table class="t"><thead><tr><th>Баер</th><th>Клики</th><th>Лиды</th><th>CR</th><th>Прод.</th><th>Доход</th><th>ROI</th></tr></thead><tbody>
      ${rows.map((b) => `<tr><td>${esc(b.buyer)}</td><td class="n">${F.short(b.clicks)}</td><td class="n">${F.int(b.conversions)}</td><td class="n">${F.pct(b.cr, 2)}</td><td class="n">${F.int(b.sales)}</td><td class="n">${F.money(b.sale_revenue)}</td><td class="n ${(b.roi || 0) < 0 ? 'down' : ''}">${F.pct(b.roi, 0)}</td></tr>`).join('')}
      </tbody></table></div>`;
  }

  // ---------- Связки
  const STATUS = { up: ['good', 'растёт'], scale: ['good', 'масштабировать'], ok: ['acc', 'стабильно'], down: ['warn', 'падает'], loss: ['bad', 'в минусе'], dead: ['bad', 'не конвертит'], low: ['gray', 'мало данных'] };
  const SORTS = [['profit', 'Профит'], ['sale_revenue', 'Доход'], ['conversions', 'Лиды'], ['sales', 'Продажи'], ['clicks', 'Клики'], ['roi', 'ROI'], ['epc', 'EPC'], ['cr', 'CR']];
  const STATUS_FILTERS = [['', 'Все'], ['dead', 'Не конвертят'], ['loss', 'В минусе'], ['down', 'Падают'], ['up', 'Растут'], ['scale', 'Масштабировать'], ['ok', 'Стабильно'], ['low', 'Мало данных']];
  SCREENS.bundles = async (_, mount) => {
    setTitle('Связки', 'что масштабировать и что выключать');
    const period = pref('b.period', '7d');
    const data = await api(`/api/bundles?period=${period}`);
    const st = { sort: pref('b.sort', 'profit'), status: pref('b.status', ''), q: '' };
    const hasCost = data.rows.some((r) => (r.cost || 0) > 0);
    const counts = {};
    data.rows.forEach((r) => { counts[r.status] = (counts[r.status] || 0) + 1; });
    if (!STATUS_FILTERS.some(([v]) => v === st.status)) { st.status = ''; setPref('b.status', ''); }
    const statusChips = STATUS_FILTERS.filter(([v]) => !v || counts[v] || v === st.status).map(([v, l]) => {
      const n = v ? (counts[v] || 0) : data.rows.length;
      const bad = ['dead', 'loss', 'down'].includes(v);
      return `<button class="chip ${v === st.status ? 'on' : ''}" data-act="status" data-v="${v}">${esc(l)}<span class="cnt ${bad ? 'bad' : ''}">${n}</span></button>`;
    }).join('');
    const html = `
      ${chips([['today', 'Сегодня'], ['yesterday', 'Вчера'], ['7d', '7 дней'], ['14d', '14 дней'], ['30d', '30 дней']], period, 'period')}
      <div class="toolbar"><input class="inp" type="search" placeholder="Оффер, кампания, баер" data-input="search" id="b-search" aria-label="Поиск связок">
        <button class="chip select-chip" data-act="sortpick" id="b-sort">↓ ${esc((SORTS.find((x) => x[0] === st.sort) || SORTS[0])[1])}</button></div>
      <div class="chips">${statusChips}</div>
      <div class="lbl" id="b-count"></div>
      <div class="list cols" id="b-list"></div>`;
    if (!mount(html)) return;
    const draw = () => {
      let rows = data.rows.filter((r) => (!st.status || r.status === st.status) &&
        (!st.q || `${r.campaign} ${r.offer} ${r.country} ${r.buyer}`.toLowerCase().includes(st.q)));
      rows = rows.sort((a, b) => ((b[st.sort] ?? -1e9) - (a[st.sort] ?? -1e9)));
      $('#b-count').textContent = `${rows.length} из ${data.count} · ${data.period.label}`;
      $('#b-list').innerHTML = rows.length ? rows.slice(0, 150).map((r) => {
        const [cls, label] = STATUS[r.status] || ['gray', r.status_label];
        const pcls = (r.profit || 0) < 0 ? 'down' : (r.profit || 0) > 0 ? 'up' : '';
        const money = hasCost
          ? `<div class="m"><small>Профит</small><b class="${pcls}">${F.money(r.profit)}</b><i>${(r.cost || 0) > 0 ? `ROI ${F.pct(r.roi, 0)}` : 'без расхода'}</i></div>`
          : `<div class="m"><small>EPC</small><b>${F.money(r.epc)}</b><i>&nbsp;</i></div>`;
        return `<div class="card click bundle" data-act="open" data-id="${esc(r.campaign_id)}" data-o="${esc(r.offer_id || '')}" tabindex="0" role="button">
          <div class="row"><b class="ellipsis">${esc(r.offer || 'Без оффера')}</b><span class="pill ${cls}">${esc(label)}</span></div>
          <span class="small muted ellipsis">${esc(r.campaign)} · ${esc(r.buyer)}</span>
          <div class="mgrid"><div class="m"><small>Лиды</small><b>${F.int(r.conversions)}</b><i>CR ${F.pct(r.cr, 2)}</i></div>
            <div class="m"><small>Продажи</small><b>${F.int(r.sales)}</b><i>${F.short(r.clicks)} кл</i></div>
            <div class="m"><small>Доход</small><b>${F.money(r.sale_revenue)}</b><i>расход ${F.moneyShort(r.cost)}</i></div>${money}</div></div>`;
      }).join('') : empty('Нет связок под фильтр', st.q ? 'Попробуйте другой запрос' : '');
      decorate();
    };
    draw();
    handlers.period = (ds) => { setPref('b.period', ds.v); render(); };
    handlers.sortpick = () => pickList('Сортировать по', SORTS, (k) => { st.sort = k; setPref('b.sort', k); $('#b-sort').textContent = `↓ ${(SORTS.find((x) => x[0] === k) || SORTS[0])[1]}`; draw(); });
    handlers.status = (ds, el) => { st.status = ds.v; setPref('b.status', ds.v); $$('[data-act=status]').forEach((x) => x.classList.toggle('on', x === el)); draw(); };
    handlers.search = (v) => { st.q = v.trim().toLowerCase(); draw(); };
    handlers.open = (ds) => go(`campaign/${ds.id}${ds.o ? '?o=' + ds.o : ''}`);
  };

  // ---------- Кампания
  const BREAKDOWNS = [['placement', 'Плейсменты'], ['ad_id', 'Объявления'], ['adset_ad', 'Адсеты'], ['buyer_tag', 'Метки баера'], ['pixel', 'Пиксели'], ['day', 'По дням'], ['os', 'ОС']];
  SCREENS.campaign = async (arg, mount, alive) => {
    const [id, q] = String(arg).split('?');
    const focusOffer = new URLSearchParams(q || '').get('o');
    const period = pref('c.period', '7d');
    const c = await api(`/api/campaign/${encodeURIComponent(id)}?period=${period}`);
    setTitle(c.campaign.name, `${c.campaign.buyer} · ${c.campaign.state === 'active' ? 'активна' : 'выключена'}`);
    const bd = pref('c.bd', 'placement');
    const streams = c.streams.filter((s) => s.offers.some((o) => o.state === 'active' || o.clicks > 0));
    const html = `
      ${chips([['today', 'Сегодня'], ['yesterday', 'Вчера'], ['7d', '7 дней'], ['14d', '14 дней'], ['30d', '30 дней']], period, 'period')}
      <div class="lbl">${esc(c.period.label)} · порог «мало данных» ${F.int(c.min_clicks)} кликов</div>
      ${streams.map((s) => streamCard(s, focusOffer)).join('') || empty('В кампании нет потоков с офферами')}
      <div class="h2">Разрез</div>
      ${chips(BREAKDOWNS, bd, 'bd')}
      <div id="bd-box">${skeleton(1)}</div>
      <button class="btn ghost" data-act="ask">Спросить ИИ про эту кампанию</button>`;
    if (!mount(html)) return;
    handlers.period = (ds) => { setPref('c.period', ds.v); render(); };
    handlers.bd = (ds, el) => { setPref('c.bd', ds.v); $$('[data-act=bd]').forEach((x) => x.classList.toggle('on', x === el)); loadBd(ds.v); };
    handlers.ask = () => askAI(`Разбери кампанию «${c.campaign.name}» (#${c.campaign.id}) за ${c.period.label}: что работает, что выключить, куда направить трафик?`);
    handlers.edit = (ds) => offersEditor(c, c.streams.find((s) => String(s.stream_id) === ds.sid));
    let bdRequest = 0;
    const loadBd = async (dim) => {
      const request = ++bdRequest;
      const box = $('#bd-box'); if (!box) return;
      box.innerHTML = skeleton(1);
      try {
        const res = await api('/api/report', { body: { dims: [dim], period, filters: [{ field: 'campaign_id', op: '=', value: +c.campaign.id }], limit: 40, sort_by: dim === 'day' ? '_dim' : 'clicks', sort_dir: dim === 'day' ? 'asc' : 'desc' } });
        if (!alive() || request !== bdRequest) return;
        box.innerHTML = reportTable(res, [dim], ['clicks', 'conversions', 'cr', 'sales', 'sale_revenue', 'cost', 'roi']);
        decorate();
      } catch (e) { if (alive() && request === bdRequest) box.innerHTML = `<div class="small down">${esc(e.message)}</div>`; }
    };
    loadBd(bd);
    const hl = $('.offer.hl');
    if (hl) setTimeout(() => hl.scrollIntoView({ behavior: 'smooth', block: 'center' }), 150);
  };

  const TYPE_LABEL = { regular: 'обычный', forced: 'перехват', default: 'замыкающий' };
  function streamCard(s, focusOffer) {
    const offers = s.offers.filter((o) => o.state === 'active' || o.clicks > 0);
    const hidden = s.offers.length - offers.length;
    const editable = ME.can.write && ME.write_enabled && offers.length > 1;
    return `<div class="card"><div class="row"><div class="stack" style="gap:0"><b>Поток «${esc(s.name)}»</b><span class="tiny muted">#${s.stream_id} · ${esc(TYPE_LABEL[s.type] || s.type)}${s.state !== 'active' ? ' · выключен' : ''}</span></div>
      ${editable ? `<button class="btn sm ghost" data-act="edit" data-sid="${s.stream_id}">Изменить доли</button>` : ''}</div>
      ${offers.map((o) => `<div class="offer ${String(o.offer_id) === String(focusOffer) ? 'hl' : ''}"><div class="row"><b class="ellipsis">${esc(o.name)}</b><span class="pill ${o.state === 'active' ? 'acc' : 'gray'}">${o.state === 'active' ? o.share + '%' : 'выкл'}</span></div>
        <div class="bar ${o.state === 'active' ? '' : 'dim'}"><i style="width:${o.state === 'active' ? o.share : 0}%"></i></div>
        <div class="mgrid"><div class="m"><small>CR</small><b>${F.pct(o.cr, 2)}</b><i>${o.cr_ci ? `${F.num(o.cr_ci[0], 1)}-${F.num(o.cr_ci[1], 1)}%` : '&nbsp;'}</i></div>
          <div class="m"><small>Апрув</small><b>${F.pct(o.approve_decided)}</b><i>${F.int(o.sales)} прод</i></div>
          <div class="m"><small>EPC</small><b>${F.money(o.epc)}</b><i>${F.int(o.clicks)} кл</i></div>
          <div class="m"><small>ROI</small><b class="${(o.roi || 0) < 0 ? 'down' : o.roi != null ? 'up' : ''}">${F.pct(o.roi, 0)}</b><i>${F.int(o.conversions)} лидов</i></div></div>
        <div class="verdicts">${(o.verdict || []).map((v) => `<span class="pill ${/лучший/.test(v) ? 'good' : /ниже|ноль/.test(v) ? 'bad' : 'gray'}">${esc(v)}</span>`).join('')}<span class="tiny muted">${esc(o.network || '')}</span></div></div>`).join('')}
      ${hidden ? `<span class="tiny muted">Ещё ${hidden} выключенных офферов без трафика за период</span>` : ''}</div>`;
  }

  function offersEditor(c, s) {
    let reason = '';
    const rows = s.offers.filter((o) => o.state === 'active' || o.clicks > 0).map((o) => ({ ...o, on: o.state === 'active', val: o.state === 'active' ? o.share : 0 }));
    const html = () => `<b>Доли офферов · поток «${esc(s.name)}»</b>
      <span class="small muted">Сумма включённых должна быть 100%. Изменение применится только после подтверждения.</span>
      ${rows.map((r, i) => `<div class="card"><div class="row"><b class="ellipsis small">${esc(r.name)}</b>
        <label class="switch"><input type="checkbox" data-i="${i}" class="on-t" ${r.on ? 'checked' : ''} aria-label="Включить оффер ${esc(r.name)}"><span></span></label></div>
        <div class="tiny muted">CR ${F.pct(r.cr, 2)} · апрув ${F.pct(r.approve_decided)} · EPC ${F.money(r.epc)} · ${F.int(r.clicks)} кл</div>
        <div class="share-ed"><input type="range" min="0" max="100" value="${r.val}" data-i="${i}" class="rng" ${r.on ? '' : 'disabled'} aria-label="Доля ${esc(r.name)}">
        <input class="inp pct" inputmode="numeric" value="${r.val}" data-i="${i}" ${r.on ? '' : 'disabled'} aria-label="Доля ${esc(r.name)}, процентов"><span class="small">%</span></div></div>`).join('')}
      <div class="row"><span>Сумма: <span class="sum" id="sum"></span></span><div class="btns"><button class="btn sm line" id="eq">Поровну</button><button class="btn sm line" id="norm">До 100%</button></div></div>
      <label class="lbl" for="reason">Причина изменения</label><input class="inp" id="reason" value="${esc(reason)}" placeholder="Почему (попадёт в журнал)">
      <div class="btns"><button class="btn line" data-close>Отмена</button><button class="btn" id="check">Проверить изменение</button></div>`;
    const redraw = (b) => { const input = $('#reason', b); if (input) reason = input.value; b.innerHTML = html(); bind(b); };
    const sumOf = () => rows.filter((r) => r.on).reduce((a, r) => a + (+r.val || 0), 0);
    const bind = (b) => {
      const upd = () => { const s2 = sumOf(); const el = $('#sum', b); el.textContent = `${s2}%`; el.className = `sum ${s2 === 100 ? 'good' : 'bad'}`; };
      upd();
      $$('.rng, .pct', b).forEach((inp) => inp.addEventListener('input', () => { const i = +inp.dataset.i; rows[i].val = Math.max(0, Math.min(100, parseInt(inp.value || '0', 10) || 0)); $$(`[data-i="${i}"]`, b).forEach((x) => { if (x !== inp && x.type !== 'checkbox') x.value = rows[i].val; }); upd(); }));
      $$('.on-t', b).forEach((inp) => inp.addEventListener('change', () => { const r = rows[+inp.dataset.i]; r.on = inp.checked; if (!r.on) r.val = 0; else if (!r.val) r.val = 10; hap('light'); redraw(b); }));
      $('#eq', b).onclick = () => { const on = rows.filter((r) => r.on); on.forEach((r, i) => { r.val = Math.floor(100 / on.length) + (i < 100 % on.length ? 1 : 0); }); redraw(b); };
      $('#norm', b).onclick = () => { const on = rows.filter((r) => r.on); const s2 = on.reduce((a, r) => a + (+r.val || 0), 0) || 1; let acc = 0; on.forEach((r, i) => { r.val = i === on.length - 1 ? 100 - acc : Math.round(r.val * 100 / s2); acc += r.val; }); redraw(b); };
      $('#check', b).onclick = async () => {
        if (sumOf() !== 100) { toast('Сумма включённых долей должна быть 100%', 'bad'); hap('error'); return; }
        const changes = rows.map((r) => (r.on ? { offer_id: r.offer_id, share: +r.val } : { offer_id: r.offer_id, enabled: false }));
        try {
          const a = await api('/api/plan/offers', { body: { stream_id: s.stream_id, changes, reason: $('#reason', b).value || 'Изменено вручную в приложении' } });
          actionSheet(a, () => render());
        } catch (e) { toast(e.message, 'bad'); hap('error'); }
      };
    };
    mainBtn.remember();
    sheet.open('', redraw);
  }

  // ---------- действие: превью и подтверждение
  function actionCard(a, withButtons = true) {
    const sev = { applied: 'sev-good', accepted: 'sev-info', failed: 'sev-bad', requires_verification: 'sev-warn', stale: 'sev-warn', needs_approval: 'sev-warn', pending: 'sev-info' }[a.status] || '';
    const pill = { applied: 'good', accepted: 'acc', failed: 'bad', requires_verification: 'warn', stale: 'warn', needs_approval: 'warn', pending: 'acc', cancelled: 'gray', expired: 'gray', rolled_back: 'gray' }[a.status] || 'gray';
    const btns = [];
    if (withButtons) {
      if (a.status === 'pending' && a.can_apply !== false && a.can_confirm !== false) btns.push(`<button class="btn sm" data-act="a_apply" data-id="${esc(a.id)}">Применить</button>`);
      if (a.status === 'needs_approval' && a.can_apply !== false && (a.can_approve || ME.can.approve)) btns.push(`<button class="btn sm good" data-act="a_approve" data-id="${esc(a.id)}">Одобрить</button>`);
      if (['pending', 'needs_approval'].includes(a.status)) btns.push(`<button class="btn sm line" data-act="a_cancel" data-id="${esc(a.id)}">Отменить</button>`);
      if (a.status === 'applied' && !a.rollback_of && a.can_confirm !== false && a.can_rollback !== false) btns.push(`<button class="btn sm line" data-act="a_undo" data-id="${esc(a.id)}">Откатить</button>`);
      if (a.has_rollback_receipt && a.can_confirm !== false) btns.push(`<button class="btn sm line" data-act="a_receipt" data-id="${esc(a.id)}">Квитанция отката</button>`);
    }
    return `<div class="card ${sev}"><span class="pill ${pill}" style="justify-self:start">${esc(a.status_label)}</span><b class="small">${esc(a.title)}</b>
      ${(a.lines || []).map((l) => `<div class="diff-line">${esc(l)}</div>`).join('')}
      ${a.reason ? `<span class="tiny muted">${esc(a.reason)}</span>` : ''}
      ${a.error ? `<span class="small down">${esc(a.error)}</span>` : ''}
      ${a.rollback_reason && ['applied','accepted'].includes(a.status) ? `<span class="small muted">${esc(a.rollback_reason)}</span>` : ''}
      ${a.created_by_name || a.applied_by_name ? `<span class="tiny muted">${esc(a.applied_by_name ? (a.status === 'accepted' ? 'отправил ' : 'применил ') + a.applied_by_name : 'предложил ' + a.created_by_name)}${a.risk === 'high' ? ' · нужна проверка тимлида' : ''}</span>` : ''}
      ${btns.length ? `<div class="btns">${btns.join('')}</div>` : ''}</div>`;
  }

  function actionSheet(a, after) {
    mainBtn.remember();
    if (a.can_apply === false || (a.status && !['pending', 'approved', 'needs_approval'].includes(a.status))) {
      sheet.open(`<b>Квитанция изменения</b>${actionCard(a, false)}<button class="btn line" data-close>Закрыть</button>`);
      return;
    }
    const doApply = async (op) => {
      try {
        const res = await api(`/api/actions/${a.id}/${op}`, { method: 'POST' });
        sheet.close();
        if (res.status === 'accepted') { toast('Принято Булкой'); hap('success'); } else if (res.status === 'applied') { toast(res.provider === 'bulka' ? 'Булка подтвердила положение переключателя.' : 'Изменение применено и проверено.', 'good'); hap('success'); } else if (res.status === 'needs_approval') { toast('Отправлено на одобрение тимлиду или овнеру'); hap('warning'); } else { toast(res.error || res.status_label, 'bad'); hap('error'); }
        refreshBadge();
        if (after) after(res);
      } catch (e) { toast(e.message, 'bad'); hap('error'); }
    };
    sheet.open(`<b>Проверьте изменение</b>${actionCard(a, false)}
      <span class="small muted">${esc(a.rollback_reason || 'Откат в «Действиях» доступен 7 дней после применения.')}</span>
      <div class="btns"><button class="btn line" id="s-cancel">Отменить черновик</button><button class="btn" id="s-apply">Применить</button></div>`, (b) => {
      $('#s-apply', b).onclick = () => doApply('apply');
      $('#s-cancel', b).onclick = async () => { try { await api(`/api/actions/${a.id}/cancel`, { method: 'POST' }); } catch (e) { /* ignore */ } sheet.close(); };
    });
    mainBtn.set('Применить изменение', () => doApply('apply'));
  }

  function bindActionButtons(after) {
    const op = (name, confirmText) => async (ds) => {
      if (confirmText) {
        const ok = await confirmBox(confirmText);
        if (!ok) return;
      }
      try {
        const res = await api(`/api/actions/${ds.id}/${name}`, { method: 'POST' });
        toast(res.status === 'requires_verification' ? res.error || 'Исход неизвестен, сверьте квитанцию.' :
          res.status === 'applied' ? 'Готово' : res.status_label, res.status === 'applied' ? 'good' : '');
        hap(['applied','accepted'].includes(res.status) ? 'success' : 'warning');
        refreshBadge(); if (after) after(); else render();
      } catch (e) { toast(e.message, 'bad'); hap('error'); }
    };
    handlers.a_apply = op('apply', 'Применить изменение?');
    handlers.a_approve = op('approve', 'Одобрить и применить изменение?');
    handlers.a_cancel = op('cancel');
    handlers.a_undo = op('rollback', 'Откатить изменение к состоянию «до»?');
    handlers.a_receipt = async (ds) => {
      try {
        const receipt = await api('/api/actions/' + encodeURIComponent(ds.id) + '/rollback-receipt');
        sheet.open(`<b>Квитанция отката</b>${actionCard(receipt, false)}<button class="btn line" data-close>Закрыть</button>`);
      } catch (error) { toast(error.message, 'bad'); }
    };
  }

  function confirmBox(text, preview = '', accept = 'Да') {
    return new Promise((resolve) => {
      if (!preview && tg && tg.showConfirm && tg.platform !== 'unknown') { tg.showConfirm(text, (ok) => resolve(!!ok)); return; }
      sheet.open(`<b>${esc(text)}</b>${preview}<div class="btns"><button class="btn line" id="cb-no">${preview ? 'Назад к черновику' : 'Нет'}</button><button class="btn" id="cb-yes">${esc(accept)}</button></div>`, (b) => {
        $('#cb-yes', b).onclick = () => { resolve(true); sheet.close(); };
        $('#cb-no', b).onclick = () => { sheet.close(); resolve(false); };
      }, () => resolve(false));
    });
  }

  // ---------- Отчёты
  const PRESETS = [
    { g: 'Facebook', t: 'Плейсменты', s: 'Где лучше CR и продажи', dims: ['placement'], sort: 'conversions' },
    { g: 'Facebook', t: 'Кампании FB', s: 'Названия кампаний в FB', dims: ['fb_campaign'], sort: 'conversions' },
    { g: 'Facebook', t: 'Объявления', s: 'Какие креативы конвертят', dims: ['ad_id'], sort: 'conversions' },
    { g: 'Facebook', t: 'Адсет и объявление', s: 'Связка адсета и креатива', dims: ['adset_ad'], sort: 'conversions' },
    { g: 'Facebook', t: 'Метки баера', s: 'Аккаунты и креативы', dims: ['buyer_tag'], sort: 'conversions' },
    { g: 'Facebook', t: 'Пиксели', s: 'Какой пиксель конвертит', dims: ['pixel'], sort: 'conversions' },
    { g: 'Офферы и деньги', t: 'Офферы', s: 'Доход, апрув, ROI', dims: ['offer'], sort: 'profit' },
    { g: 'Офферы и деньги', t: 'Кампании', s: 'Кампании трекера', dims: ['campaign'], sort: 'profit' },
    { g: 'Офферы и деньги', t: 'Баеры', s: 'Итоги по группам', dims: ['buyer'], sort: 'profit', owner: true },
    { g: 'Офферы и деньги', t: 'Плейсмент × оффер', s: 'Какой оффер где лучше', dims: ['placement', 'offer'], sort: 'conversions' },
    { g: 'Время и аудитория', t: 'По дням', s: 'Динамика', dims: ['day'], sort: '_dim', dir: 'asc', period: '14d' },
    { g: 'Время и аудитория', t: 'По часам', s: 'Когда конвертит', dims: ['hour'], sort: '_dim', dir: 'asc', period: '7d' },
    { g: 'Время и аудитория', t: 'Гео', s: 'Страны', dims: ['country'], sort: 'clicks' },
    { g: 'Время и аудитория', t: 'ОС', s: 'Android, iOS', dims: ['os'], sort: 'clicks' },
  ];
  SCREENS.reports = async (_, mount) => {
    setTitle('Отчёты', 'готовые срезы и конструктор');
    const saved = (await api('/api/reports')).reports;
    const visible = PRESETS.map((p, i) => ({ ...p, i })).filter((p) => !p.owner || ME.can.owner || ME.groups.length > 1);
    const groupsHtml = [...new Set(visible.map((p) => p.g))].map((g) => `<div class="sec-title">${esc(g)}</div>
      <div class="grid2">${visible.filter((p) => p.g === g).map((p) => `<button class="preset" data-act="preset" data-i="${p.i}"><b>${esc(p.t)}</b><span>${esc(p.s)}</span></button>`).join('')}
      ${g === 'Facebook' && (ME.fb || ME.bulka) ? `<button class="preset" data-act="nav" data-to="fb"><b>Расход FB и ROI</b><span>${ME.bulka ? (ME.fb ? 'FB Tool и Булка' : 'По данным Булки') : 'По данным FBTool'}</span></button>` : ''}</div>`).join('');
    const html = `
      <button class="btn" data-act="builder">Собрать свой отчёт</button>
      ${saved.length ? `<div class="sec-title">Сохранённые</div><div class="list">${saved.map((r) => `<div class="card click" data-act="open" data-id="${r.id}" tabindex="0" role="button"><div class="row"><b>${esc(r.title)}</b>${r.schedule ? `<span class="pill acc">каждый день ${esc(r.schedule)}</span>` : ''}</div>
        <span class="small muted">${esc((r.spec.dims || []).map(dlabel).join(' × ') || 'Итоги')} · ${esc(periodText(r.spec.period))}${r.schedule ? ' · в личку' : ''}</span></div>`).join('')}</div>` : ''}
      ${ME.fb_launch ? `<div class="sec-title">Реклама в Facebook</div>
        <div class="grid2">
          <button class="preset" data-act="nav" data-to="launch"><b>Запуск рекламы</b><span>${ME.bulka ? 'FB Tool или Булка' : 'Кабинет, кампания, креативы'}</span></button>
          <button class="preset" data-act="nav" data-to="autopilot"><b>Кампании и автопилот</b><span>Цифры адсетов, вопросы, журнал</span></button>
          <a class="preset" href="#autorules"><b>Автоправила</b><span>Правила FBTool и предпросмотр</span></a>
          <button class="preset" data-act="nav" data-to="rulepresets"><b>Пресеты правил</b><span>Создание, версии и назначение кампаниям</span></button>
        </div>` : ME.bulka ? '<div class="sec-title">Реклама в Facebook</div><a class="preset" href="#launch"><b>Запуск через Булку</b><span>Кабинеты и пресет</span></a>' : ''}
      ${groupsHtml}
      <div class="sec-title">Сервис</div>
      <div class="grid2"><button class="preset" data-act="nav" data-to="quality"><b>Качество данных</b><span>Где не подставились макросы</span></button></div>
      ${saved.length ? '' : '<div class="tiny muted">Любой отчёт можно сохранить и получать в группу каждый день: кнопка «Сохранить» внизу отчёта.</div>'}`;
    if (!mount(html)) return;
    handlers.preset = (ds) => { const p = PRESETS[+ds.i]; openBuilder({ title: p.t, dims: p.dims, period: p.period || pref('r.period', '7d'), sort_by: p.sort, sort_dir: p.dir || 'desc', metrics: META.default_metrics, filters: [] }); };
    handlers.builder = () => openBuilder({ title: 'Мой отчёт', dims: ['placement'], period: '7d', sort_by: 'clicks', sort_dir: 'desc', metrics: META.default_metrics, filters: [] });
    handlers.open = (ds) => go(`report/${ds.id}`);
    handlers.nav = (ds) => go(ds.to);
  };
  const periodText = (p) => (typeof p === 'object' && p ? `${p.from} - ${p.to}` : periodLabel[p] || p || '');

  function openBuilder(spec) { try { sessionStorage.setItem('ktp.builder', JSON.stringify(spec)); } catch (e) { /* ignore */ } BUILDER_SPEC = spec; go('builder'); }
  let BUILDER_SPEC = null;

  SCREENS.builder = async (_, mount, alive) => {
    let spec = BUILDER_SPEC;
    if (!spec) { try { spec = JSON.parse(sessionStorage.getItem('ktp.builder') || 'null'); } catch (e) { spec = null; } }
    spec = spec || { title: 'Мой отчёт', dims: ['placement'], period: '7d', sort_by: 'clicks', sort_dir: 'desc', metrics: META.default_metrics, filters: [] };
    await reportScreen(spec, null, mount, alive);
  };
  SCREENS.report = async (id, mount, alive) => {
    const r = await api(`/api/report/${encodeURIComponent(id)}`);
    const spec = { title: r.title, ...r.spec, metrics: r.spec.metrics || META.default_metrics };
    await reportScreen(spec, r, mount, alive);
  };

  async function reportScreen(spec, saved, mount, alive) {
    setTitle(spec.title || 'Отчёт', saved && saved.schedule ? `присылается каждый день в ${saved.schedule}` : 'конструктор');
    const html = `
      ${chips([['today', 'Сегодня'], ['yesterday', 'Вчера'], ['7d', '7 дней'], ['10d', '10 дней'], ['14d', '14 дней'], ['30d', '30 дней']], typeof spec.period === 'string' ? spec.period : '', 'period')}
      <div class="card"><div class="lbl">Группировка (до 3)</div>
        <div class="chips">${spec.dims.map((d, i) => `<button class="chip on" data-act="rmdim" data-i="${i}">${esc(dlabel(d))} ✕</button>`).join('')}
        ${spec.dims.length < 3 ? '<button class="chip soft" data-act="adddim">+ группировка</button>' : ''}</div>
        <div class="lbl">Фильтры</div>
        <div class="chips">${(spec.filters || []).map((f, i) => `<button class="chip on" data-act="rmfilter" data-i="${i}">${esc(dlabel(f.field) || f.field)} ${esc(f.op || '=')} ${esc(Array.isArray(f.value) ? f.value.join(', ') : f.value)} ✕</button>`).join('')}
        <button class="chip soft" data-act="addfilter">+ фильтр</button><button class="chip soft" data-act="metrics">Показатели (${spec.metrics.length})</button></div></div>
      <div id="rep">${skeleton(2)}</div>
      <div class="btns"><button class="btn ghost" data-act="save">${saved && saved.saved ? 'Сохранить как новый' : 'Сохранить'}</button><button class="btn line" data-act="csv">CSV</button><button class="btn line" data-act="ask">Спросить ИИ</button></div>
      ${saved && saved.saved ? '<button class="btn line danger" data-act="del">Удалить из сохранённых</button>' : ''}`;
    if (!mount(html)) return;
    let result = null;
    const load = async () => {
      const box = $('#rep');
      box.innerHTML = skeleton(2);
      try {
        result = saved && !load.dirty ? saved.result : await api('/api/report', { body: { dims: spec.dims, period: spec.period, filters: spec.filters, sort_by: spec.sort_by, sort_dir: spec.sort_dir, limit: 200 } });
        if (!alive()) return;
        box.innerHTML = `<div class="lbl">${esc(result.period.label)} · строк ${result.rows.length}${result.truncated ? ' (показаны первые)' : ''}</div>` + reportTable(result, spec.dims, spec.metrics, spec.sort_by) + (result.notes || []).map((n) => `<div class="tiny muted">${esc(n)}</div>`).join('');
        decorate();
      } catch (e) { box.innerHTML = `<div class="card sev-bad small">${esc(e.message)}</div>`; }
    };
    const changed = () => { load.dirty = true; BUILDER_SPEC = spec; try { sessionStorage.setItem('ktp.builder', JSON.stringify(spec)); } catch (e) { /* ignore */ } reportScreen(spec, null, mount, alive); };
    handlers.period = (ds) => { spec.period = ds.v; setPref('r.period', ds.v); changed(); };
    handlers.rmdim = (ds) => { spec.dims.splice(+ds.i, 1); changed(); };
    handlers.rmfilter = (ds) => { spec.filters.splice(+ds.i, 1); changed(); };
    handlers.adddim = () => pickList('Группировка', META.dimensions.filter((d) => !spec.dims.includes(d.key)).map((d) => [d.key, d.label]), (k) => { spec.dims.push(k); changed(); });
    handlers.metrics = () => pickMetrics(spec.metrics, (ms) => { spec.metrics = ms; changed(); });
    handlers.addfilter = () => filterSheet((f) => { spec.filters = [...(spec.filters || []), f]; changed(); });
    handlers.sortcol = (ds) => { if (spec.sort_by === ds.k) spec.sort_dir = spec.sort_dir === 'desc' ? 'asc' : 'desc'; else { spec.sort_by = ds.k; spec.sort_dir = 'desc'; } changed(); };
    handlers.csv = async () => {
      try {
        const r = await api('/api/export', { body: { dims: spec.dims, period: spec.period, filters: spec.filters, sort_by: spec.sort_by, sort_dir: spec.sort_dir, metrics: spec.metrics } });
        if (tg && tg.downloadFile) { tg.downloadFile({ url: r.url, file_name: r.file_name }); } else { location.href = r.url; }
      } catch (e) { toast(e.message, 'bad'); }
    };
    handlers.ask = () => askAI(`Разбери отчёт «${spec.title}»: группировка ${spec.dims.map(dlabel).join(' × ') || 'итоги'}, период ${periodText(spec.period)}${(spec.filters || []).length ? ', фильтры ' + spec.filters.map((f) => `${f.field} ${f.op} ${f.value}`).join('; ') : ''}. Что лучше, что хуже, что сделать?`);
    handlers.save = () => saveSheet(spec);
    handlers.del = async () => { if (await confirmBox('Удалить отчёт из сохранённых?')) { await api(`/api/reports/${saved.id}`, { method: 'DELETE' }); toast('Удалено'); go('reports'); } };
    load();
  }

  function reportTable(res, dims, metrics, sortBy) {
    if (!res.rows.length) return empty('Нет данных за период');
    const ms = metrics.filter((m) => META.metrics.some((x) => x.key === m));
    const head = `<tr><th>${esc(dims.map(dlabel).join(' / ') || 'Итог')}</th>${ms.map((m) => `<th class="${sortBy === m ? 'on' : ''}" data-act="sortcol" data-k="${m}">${esc(mlabel(m))}</th>`).join('')}</tr>`;
    const rows = res.rows.map((r) => `<tr><td title="${esc(dims.map((d) => r[d + '_label']).join(' / '))}">${dims.map((d) => esc(r[d + '_label'])).join(' / ') || 'Итог'}${dims.length === 1 && r[dims[0]] != null && String(r[dims[0]]) !== String(r[dims[0] + '_label']) ? `<span class="raw">${esc(r[dims[0]])}</span>` : ''}</td>
      ${ms.map((m) => `<td class="n ${m === 'profit' || m === 'roi' ? ((r[m] || 0) < 0 ? 'down' : '') : ''}">${fm(m, r[m])}</td>`).join('')}</tr>`).join('');
    const tot = `<tr class="total"><td>Итого</td>${ms.map((m) => `<td class="n">${fm(m, res.total[m])}</td>`).join('')}</tr>`;
    return `<div class="tbl-wrap"><table class="t"><thead>${head}</thead><tbody>${rows}${tot}</tbody></table></div>`;
  }

  function pickList(title, items, cb) {
    mainBtn.remember();
    sheet.open(`<b>${esc(title)}</b><div class="list">${items.map(([k, l]) => `<button class="preset" data-k="${esc(k)}"><b>${esc(l)}</b></button>`).join('')}</div>`, (b) => {
      $$('[data-k]', b).forEach((x) => { x.onclick = () => { sheet.close(); cb(x.dataset.k); }; });
    });
  }
  function pickMetrics(cur, cb) {
    const sel = new Set(cur);
    mainBtn.remember();
    sheet.open(`<b>Показатели</b><div class="chips" style="flex-wrap:wrap">${META.metrics.map((m) => `<button class="chip ${sel.has(m.key) ? 'on' : ''}" data-k="${m.key}" title="${esc(m.help)}">${esc(m.label)}</button>`).join('')}</div>
      <span class="tiny muted">Лиды = все конверсии, продажи = апрув (sale), апрув = продажи / лиды.</span><button class="btn" id="m-ok">Готово</button>`, (b) => {
      $$('[data-k]', b).forEach((x) => { x.onclick = () => { sel.has(x.dataset.k) ? sel.delete(x.dataset.k) : sel.add(x.dataset.k); x.classList.toggle('on'); }; });
      $('#m-ok', b).onclick = () => { sheet.close(); cb(META.metrics.map((m) => m.key).filter((k) => sel.has(k))); };
    });
  }
  function filterSheet(cb) {
    mainBtn.remember();
    const fields = [['campaign_name', 'Кампания (часть названия)'], ['offer_name', 'Оффер (часть названия)'], ...META.dimensions.filter((d) => !['day', 'hour', 'week', 'month', 'weekday', 'day_hour'].includes(d.key)).map((d) => [d.key, d.label])];
    sheet.open(`<b>Фильтр</b>
      <select class="inp" id="f-field">${fields.map(([k, l]) => `<option value="${esc(k)}">${esc(l)}</option>`).join('')}</select>
      <select class="inp" id="f-op"><option value="=">равно</option><option value="contains">содержит</option><option value="!=">не равно</option><option value="not_contains">не содержит</option><option value="in">одно из (через запятую)</option></select>
      <input class="inp" id="f-val" placeholder="Значение, например Instagram_Reels или UZ">
      <span class="tiny muted">Плейсменты пишите как в трекере: Instagram_Reels, Facebook_Mobile_Feed, an.</span>
      <div class="btns"><button class="btn line" data-close>Отмена</button><button class="btn" id="f-ok">Добавить</button></div>`, (b) => {
      $('#f-ok', b).onclick = () => {
        const field = $('#f-field', b).value, op = $('#f-op', b).value; let value = $('#f-val', b).value.trim();
        if (!value) { toast('Введите значение', 'bad'); return; }
        const mapped = field === 'campaign_name' || field === 'offer_name' ? (op === 'contains' || op === '=' ? 'contains' : op) : op;
        sheet.close(); cb({ field, op: mapped, value: op === 'in' ? value.split(',').map((x) => x.trim()) : value });
      };
    });
  }
  function saveSheet(spec) {
    mainBtn.remember();
    sheet.open(`<b>Сохранить отчёт</b>
      <input class="inp" id="s-title" value="${esc(spec.title || 'Отчёт')}" maxlength="80">
      <label class="row"><span>Присылать каждый день</span><label class="switch"><input type="checkbox" id="s-on"><span></span></label></label>
      <div class="row" id="s-opts" hidden><input class="inp" id="s-time" type="time" value="10:00"><select class="inp" id="s-where"><option value="private">мне в личку</option></select></div>
      <span class="tiny muted">В расписании отчёт строится за выбранный период: для ежедневной рассылки удобнее «Вчера».</span>
      <div class="btns"><button class="btn line" data-close>Отмена</button><button class="btn" id="s-ok">Сохранить</button></div>`, (b) => {
      $('#s-on', b).onchange = (e) => { $('#s-opts', b).hidden = !e.target.checked; };
      $('#s-ok', b).onclick = async () => {
        const on = $('#s-on', b).checked;
        try {
          const r = await api('/api/reports', { body: { title: $('#s-title', b).value, spec: { dims: spec.dims, period: spec.period, filters: spec.filters, metrics: spec.metrics, sort_by: spec.sort_by, sort_dir: spec.sort_dir }, schedule: on ? $('#s-time', b).value : null, where: $('#s-where', b).value } });
          sheet.close(); toast('Сохранено', 'good'); hap('success'); go(`report/${r.id}`);
        } catch (e) { toast(e.message, 'bad'); }
      };
    });
  }

  // ---------- ИИ
  const SUGGEST_ALL = ['Какой плейсмент в FB за 10 дней лучший по конверсиям и продажам?', 'Почему вчера просел доход?', 'Какие офферы стоит выключить и куда направить трафик?', 'Сколько потратили в FB вчера и какой ROI по кампаниям?', 'Какие креативы выгорают за последнюю неделю?'];
  let SUGGEST = SUGGEST_ALL;
  function askAI(text) { try { sessionStorage.setItem('ktp.prefill', text); } catch (e) { /* ignore */ } go('ai/new'); }

  SCREENS.ai = async (arg, mount, alive) => {
    if (!arg) {
      setTitle('ИИ-помощник', `${ME?.llm_model || 'ИИ'} · только ваши данные`);
      const convs = (await api('/api/conversations')).conversations;
      const html = `<button class="btn" data-act="new">Новый вопрос</button>
        ${ME.fb_launch ? '<a class="btn line" href="#winnerlaunch">Запуски из ИИ</a>' : ''}
        ${ME.fb_launch ? '<a class="btn line" href="#campaigncopy">Копирование кампаний</a>' : ''}
        <div class="suggest">${SUGGEST.map((s, i) => `<button data-act="sug" data-i="${i}">${esc(s)}</button>`).join('')}</div>
        <div class="h2">Недавние разговоры</div>
        ${convs.length ? `<div class="list">${convs.map((c) => `<div class="card click" data-act="open" data-id="${c.id}"><b class="ellipsis small">${esc(c.title || 'Разговор')}</b><span class="tiny muted">${esc(localTime(c.updated_at))} · ${c.surface === 'app' ? 'приложение' : c.surface === 'group' ? 'группа' : 'личка'}</span></div>`).join('')}</div>` : '<div class="card small muted">Здесь появятся ваши разговоры из приложения и из группы.</div>'}`;
      if (!mount(html)) return;
      handlers.new = () => go('ai/new');
      handlers.sug = (ds) => askAI(SUGGEST[+ds.i]);
      handlers.open = (ds) => go(`ai/${ds.id}`);
      return;
    }
    setTitle('ИИ-помощник', `отвечает по данным трекера${ME.fb ? ' и FB' : ''}`);
    let conv = arg === 'new' ? null : arg;
    const route = current;
    const isChat = () => alive() && current === route && current.name === 'ai';
    let messages = [], jobError = '', sending = false;
    const load = async () => {
      const d = await api(`/api/conversations/${encodeURIComponent(conv)}`);
      messages = d.messages;
      if (d.pending) Jobs.watch(d.pending.job_id, conv, d.pending.progress);
    };
    if (conv) await load();
    const html = `<div class="chat" id="chat"></div><div class="chat-end" aria-hidden="true"></div>
      <div class="composer"><textarea class="inp" id="q" rows="1" placeholder="Спросите о трафике и деньгах…" aria-label="Вопрос ИИ"></textarea><button class="btn" id="send" aria-label="Отправить">➤</button></div>`;
    if (!mount(html)) return;
    const chat = $('#chat');
    const q = $('#q'), send = $('#send');
    const drawMsg = (m) => {
      if (m.role === 'user') return `<div class="bubble me">${esc(m.text)}</div>`;
      const att = [
        (m.reports || []).length ? `<div class="reps">${reportButtons(m.reports)}</div>` : '',
        ...(m.actions || []).map((a) => actionCard(a)),
        (m.winner_jobs || []).length ? `<div class="reps">${winnerJobButtons(m.winner_jobs)}</div>` : '',
        (m.copy_jobs || []).length ? `<div class="reps">${copyJobButtons(m.copy_jobs)}</div>` : '',
        m.clarify && m.clarify.options ? `<div class="chips" style="flex-wrap:wrap">${m.clarify.options.map((o) => `<button class="chip" data-act="opt" data-v="${esc(o)}">${esc(o)}</button>`).join('')}</div>` : '',
      ].filter(Boolean).join('');
      return `<div class="bubble ai${m.error ? ' sev-bad' : ''}"${m.error ? ' role="alert"' : ''}>${m.html || esc(m.text || m.error || '')}${att ? `<div class="attach">${att}</div>` : ''}</div>`;
    };
    const pendingId = () => (conv ? Jobs.pendingFor(conv) : null);
    const thinking = () => {
      const id = pendingId(); if (!id) return '';
      const pr = (Jobs.map.get(id) || {}).progress || [];
      return `<div class="thinking" id="th"><span class="dots"><i></i><i></i><i></i></span><span id="th-l">${esc(pr.length ? pr[pr.length - 1] + '…' : 'Думаю…')}</span></div>
        <div class="tiny muted">Можно уйти на другую страницу: когда ответ будет готов, я покажу уведомление.</div>`;
    };
    const redraw = () => {
      const error = jobError && !messages.some((m) => m.role !== 'user' && (String(m.text || '').includes(jobError) || String(m.html || '').includes(esc(jobError)) || m.error === jobError))
        ? `<div class="bubble ai sev-bad" role="alert">${esc(jobError)}</div>` : '';
      chat.innerHTML = (messages.length ? messages.map(drawMsg).join('') : (pendingId() ? '' : `<div class="suggest">${SUGGEST.map((x, i) => `<button data-act="sug" data-i="${i}">${esc(x)}</button>`).join('')}</div>`)) + error + thinking();
      send.disabled = sending || !!pendingId();
      window.scrollTo(0, document.body.scrollHeight);
    };
    redraw();
    Jobs.on(async (ev) => {
      if (!isChat() || !conv || ev.conv !== conv) return;
      if (ev.job.status === 'running') { const l = $('#th-l'); if (l && ev.job.progress.length) l.textContent = ev.job.progress[ev.job.progress.length - 1] + '…'; return; }
      try { await load(); } catch (e) { /* keep what we have */ }
      if (!isChat()) return;
      jobError = ev.job.status === 'error' ? (ev.job.error || 'ИИ не смог ответить. Попробуйте ещё раз.') : '';
      hap(ev.job.status === 'done' ? 'success' : 'error');
      redraw(); refreshBadge();
    });
    // the input grows with the text (up to 4 lines) and the chat keeps free space under the last answer
    const composer = $('.composer');
    const fit = () => {
      q.style.height = '44px';
      if (q.value) q.style.height = Math.min(112, Math.max(44, q.scrollHeight)) + 'px';   // empty: one line (placeholder may wrap)
      document.documentElement.style.setProperty('--composer-h', (composer.offsetHeight + 16) + 'px');
    };
    q.addEventListener('input', fit);
    fit();
    const ask = async (text) => {
      text = (text || '').trim(); if (!text) return;
      if (sending || pendingId()) { toast('Ещё отвечаю на предыдущее сообщение. Отправьте этот вопрос после ответа.'); return; }
      sending = true; send.disabled = true;
      let job;
      try { job = await api('/api/ask', { body: { text, conv_id: conv } }); } catch (e) { sending = false; if (isChat()) { send.disabled = false; toast(e.message, 'bad'); hap('error'); } return; }
      sending = false;
      // Answer tracking belongs to the app; navigation and DOM updates belong to this chat instance.
      Jobs.watch(job.job_id, job.conv_id);
      if (!isChat()) return;
      if (job.busy) {
        // an answer is still being prepared: follow it instead of sending a duplicate
        Jobs.watch(job.job_id, job.conv_id);
        q.value = text; fit(); send.disabled = false;
        if (job.conv_id === conv) { toast('Ещё отвечаю на предыдущее сообщение. Ваш текст оставил в поле ввода.'); redraw(); } else { toast('Ещё отвечаю на вопрос в другом разговоре', '', () => go(`ai/${job.conv_id}`)); }
        return;
      }
      conv = job.conv_id;
      history.replaceState(null, '', `#ai/${conv}`);
      current.arg = conv;
      jobError = '';
      messages.push({ role: 'user', text }); q.value = ''; fit();
      Jobs.watch(job.job_id, conv);
      redraw();
    };
    send.onclick = () => ask(q.value);
    q.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey && !('ontouchstart' in window)) { e.preventDefault(); ask(q.value); } });
    handlers.sug = (ds) => ask(SUGGEST[+ds.i]);
    handlers.opt = (ds) => ask(ds.v);
    handlers.rep = (ds) => go(`report/${ds.id}`);
    bindActionButtons(async () => { if (conv) { await load(); redraw(); } });
    let pre = null; try { pre = sessionStorage.getItem('ktp.prefill'); sessionStorage.removeItem('ktp.prefill'); } catch (e) { /* ignore */ }
    if (pre && arg === 'new') ask(pre); else q.focus();
  };
  function winnerJobButtons(jobs) {
    const labels = {queued:'Задание сохранено', analyzing:'Анализ', preparing:'Подготовка',
      needs_input:'Нужно уточнение', scheduled:'Созданы по расписанию', partial:'Создана часть',
      needs_attention:'Нужна проверка', cancelled:'Отменено', failed:'Ошибка'};
    return jobs.filter(job => job && typeof job.id === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(job.id))
      .slice(-3).map(job => `<a class="btn sm ghost" href="#winnerlaunch/${encodeURIComponent(job.id)}">🚀 ${esc(job.campaign_name || 'Запуск из ИИ')} · ${esc(labels[job.status] || 'Открыть задание')}</a>`).join('');
  }
  function copyJobButtons(jobs) {
    const labels = {queued:'Задание сохранено', preparing:'Копирование', needs_input:'Нужно уточнение',
      done:'Копия включена', paused:'Копия на паузе', partial:'Создана часть',
      needs_attention:'Нужна проверка', failed:'Ошибка', cancelled:'Отменено'};
    return jobs.filter(job => job && typeof job.id === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(job.id))
      .slice(-3).map(job => `<a class="btn sm ghost" href="#campaigncopy/${encodeURIComponent(job.id)}">Копия · ${esc(job.source_campaign_name || job.campaign_name || (job.source_campaign_id ? 'Кампания #' + job.source_campaign_id : 'Кампания Facebook'))} · ${esc(labels[job.status] || 'Открыть задание')}</a>`).join('');
  }
  function reportButtons(reps) {
    const seen = new Map();
    reps.map((r) => (typeof r === 'string' ? { id: r, title: 'Открыть отчёт' } : r)).forEach((r) => seen.set(r.title || 'Открыть отчёт', r));
    return [...seen.values()].slice(-3).map((r) => `<button class="btn sm ghost" data-act="rep" data-id="${esc(r.id)}" title="${esc(r.title)}">📊 ${esc(r.title)}</button>`).join('');
  }
  function localTime(ts) { if (!ts) return ''; const d = new Date(ts); return isNaN(d) ? ts : d.toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }); }

  // ---------- Действия
  SCREENS.actions = async (_, mount) => {
    setTitle('Действия', `изменения трекера${ME.fb ? ' и FB' : ''} через KT Pilot`);
    const r = await api('/api/actions');
    const filter = pref('act.filter', 'all');
    const waiting = (a) => ['pending', 'needs_approval'].includes(a.status);
    const done = (a) => ['applied', 'accepted', 'rolled_back'].includes(a.status);
    const list = r.actions.filter((a) => filter === 'all' || (filter === 'wait' ? waiting(a) : filter === 'done' ? done(a) : !waiting(a) && !done(a)));
    const html = `${r.write_enabled ? '' : '<div class="banner">Включён режим «Только чтение»: изменения отключены овнером.</div>'}
      ${chips([['all', 'Все'], ['wait', `Ждут · ${r.actions.filter(waiting).length}`], ['done', 'Завершены'], ['other', 'Прочие']], filter, 'f')}
      ${list.length ? `<div class="list">${list.map((a) => actionCard(a)).join('')}</div>` : empty('Пока пусто', 'Попросите ИИ в группе или в чате что-нибудь поменять, или измените доли в карточке кампании.')}`;
    if (!mount(html)) return;
    handlers.f = (ds) => { setPref('act.filter', ds.v); render(); };
    bindActionButtons();
  };

  async function refreshBadge() {
    try {
      const r = await api('/api/actions');
      const n = r.actions.filter((a) => (a.status === 'pending' && a.can_confirm) || (a.status === 'needs_approval' && a.can_approve)).length;
      const b = $('#badge'); b.textContent = n; b.hidden = !n;
    } catch (e) { /* ignore */ }
  }

  // ---------- FB
  SCREENS.fb = async (_, mount, alive) => {
    if (selectedProvider('fb') === 'bulka') return bulka.report(mount, alive);
    setTitle('Facebook', 'FBTool + трекер');
    const ov = await api('/api/fb/overview');
    if (!alive()) return;
    if (!ov.enabled) { mount(empty('FBTool не подключён')); return; }
    const level = pref('fb.level', 'campaign'), period = pref('fb.period', '7d');
    const groups = {};
    ov.accounts.forEach((a) => { if (!a.active) groups[a.status_label] = (groups[a.status_label] || 0) + 1; });
    const html = `
      <div class="card"><div class="row"><b>Аккаунты</b><span class="pill ${ov.active ? 'good' : 'bad'}">работают ${ov.active} из ${ov.total}</span></div>
        <div class="chips" style="flex-wrap:wrap">${Object.entries(groups).map(([k, v]) => `<span class="pill gray">${esc(k)}: ${v}</span>`).join('')}</div>
        <details><summary>Список аккаунтов</summary><div class="kv" style="margin-top:8px">${ov.accounts.map((a) => `<span class="small ellipsis">${esc(a.name)}</span><span class="pill ${a.active ? 'good' : 'gray'}">${esc(a.status_label)}</span>`).join('')}</div></details>
        <span class="tiny muted">Обновлено ${esc(localTime(ov.synced_at))} · запросов FBTool сегодня осталось ${ov.quota ? ov.quota.left : '·'} из ${ov.quota ? ov.quota.limit : '·'}</span>
        ${ME.can.approve ? '<button class="btn sm line" data-act="refresh">Обновить данные FB сейчас</button>' : ''}</div>
      ${ov.ad_issues && ov.ad_issues.length ? `<details class="card sev-warn"><summary>Проблемы модерации: ${ov.ad_issues.length} · показать все</summary>
        <label class="lbl" for="fb-issues-search">Поиск проблем модерации</label><input class="inp" id="fb-issues-search" type="search" placeholder="Объявление, кампания, кабинет, статус" data-input="issueSearch">
        <span class="small muted" id="fb-issues-count" aria-live="polite"></span><div class="list issues-list" id="fb-issues-list"></div></details>` : ''}
      ${chips([['today', 'Сегодня'], ['yesterday', 'Вчера'], ['7d', '7 дней'], ['14d', '14 дней']], period, 'period')}
      ${chips([['campaign', 'Кампании'], ['adset', 'Адсеты'], ['ad', 'Объявления'], ['account', 'Кабинеты'], ['buyer_tag', 'Метки баера']], level, 'level')}
      <div id="fb-rep">${skeleton(2)}</div>`;
    if (!mount(html)) return;
    if ((ov.ad_issues || []).length) {
      const drawIssues = (value = '') => {
        const q = value.trim().toLowerCase();
        const list = ov.ad_issues.filter((i) => [i.ad_id || i.id, i.name, i.effective_status, i.campaign_name, i.adset_name, i.ad_account_name, i.buyer_tag].join(' ').toLowerCase().includes(q));
        $('#fb-issues-count').textContent = `${list.length} из ${ov.ad_issues.length}`;
        $('#fb-issues-list').innerHTML = list.map((i) => `<div class="card"><b class="small">${esc(i.name || i.id || 'Объявление')}</b><span class="small down">${esc(i.effective_status)}</span>
          <span class="small muted">${esc(i.campaign_name || '')} / ${esc(i.adset_name || '')} · ${esc(i.ad_account_name || '')}</span>${i.ad_id || i.id ? `<span class="tiny muted">ID ${esc(i.ad_id || i.id)}${i.buyer_tag ? ` · ${esc(i.buyer_tag)}` : ''}</span>` : ''}</div>`).join('') || empty('Проблем под этот запрос нет');
      };
      handlers.issueSearch = drawIssues; drawIssues();
    }
    handlers.period = (ds) => { setPref('fb.period', ds.v); render(); };
    handlers.level = (ds) => { setPref('fb.level', ds.v); render(); };
    handlers.refresh = async () => { const b = $('[data-act=refresh]'); b.disabled = true; try { await api('/api/fb/refresh', { method: 'POST' }); toast('Данные FB обновлены', 'good'); render(); } catch (e) { toast(e.message, 'bad'); b.disabled = false; } };
    const rep = await api(`/api/fb/report?period=${period}&level=${level}`);
    if (!alive()) return;
    const rows = rep.rows || [];
    const reportCurrency = rep.currencies?.length === 1 ? rep.currencies[0] : '';
    const spendLabel = rep.total_spend == null ? 'расход по валютам' : 'расход';
    $('#fb-rep').innerHTML = rows.length ? `<div class="lbl">${esc(rep.period.label)} · ${spendLabel} ${esc(F.reportMoney(rep.total_spend, reportCurrency, rep.spend_by_currency))}</div>
      ${rep.currency_note ? `<p class="small muted">${esc(rep.currency_note)}</p>` : ''}
      <div class="tbl-wrap"><table class="t"><thead><tr><th>${{ campaign: 'Кампания FB', adset: 'Адсет', ad: 'Объявление', account: 'Кабинет', buyer_tag: 'Метка' }[level]}</th><th>Расход</th><th>CPM</th><th>CTR</th><th>Клики FB</th><th>Потеря</th><th>Лиды</th><th>Прод.</th><th>Доход</th><th>ROI</th></tr></thead><tbody>
      ${rows.map((r, i) => `<tr class="click" data-act="fbrow" data-i="${i}"><td>${esc(r.name)}${r.status ? `<span class="raw">${esc(r.status)}</span>` : ''}</td><td class="n">${esc(F.reportMoney(r.spend, r.currency, r.spend_by_currency))}</td><td class="n">${esc(F.reportMoney(r.cpm, r.currency))}</td><td class="n">${F.pct(r.ctr, 2)}</td><td class="n">${F.int(r.link_clicks)}</td><td class="n">${F.pct(r.click_loss, 0)}</td><td class="n">${F.int(r.conversions)}</td><td class="n">${F.int(r.sales)}</td><td class="n">${esc(F.reportMoney(r.sale_revenue, r.revenue_currency))}</td><td class="n ${r.roi == null ? '' : r.roi < 0 ? 'down' : 'up'}">${r.currency_note && r.roi == null ? 'Нет расчёта' : F.pct(r.roi, 0)}${r.currency_note ? `<span class="raw fb-currency-note">${esc(r.currency_note)}</span>` : ''}</td></tr>`).join('')}
      </tbody></table></div><div class="tiny muted">${(rep.notes || []).map(esc).join(' ')} Потеря = доля кликов по ссылке в FB, не дошедших до трекера уникальными.</div>` : empty('Нет статистики FB за период', 'Данные подтягиваются из FBTool каждые 3 часа.');
    decorate();
    handlers.fbrow = (ds) => {
      const r = rows[+ds.i];
      if (!['ad', 'adset', 'campaign'].includes(level) || !ME.can.write) return;
      const running = (r.status || '').toUpperCase() === 'ACTIVE';
      mainBtn.remember();
      sheet.open(`<b>${esc(r.name)}</b><div class="kv"><span>Расход</span><b>${esc(F.reportMoney(r.spend, r.currency, r.spend_by_currency))}</b><span>CPM / CTR</span><b>${esc(F.reportMoney(r.cpm, r.currency))} / ${F.pct(r.ctr, 2)}</b><span>Лиды / продажи</span><b>${F.int(r.conversions)} / ${F.int(r.sales)}</b><span>Цена лида</span><b>${esc(F.reportMoney(r.cpa, r.currency))}</b><span>Доход Keitaro</span><b>${esc(F.reportMoney(r.sale_revenue, r.revenue_currency))}</b><span>Прибыль</span><b>${esc(F.reportMoney(r.profit, r.revenue_currency))}</b><span>ROI по FB</span><b>${F.pct(r.roi, 0)}</b><span>Статус</span><b>${esc(r.status || '·')}</b></div>
        ${r.currency_note ? `<p class="small muted">${esc(r.currency_note)}</p>` : ''}
        <input class="inp" id="fb-reason" placeholder="Почему (попадёт в журнал)">
        <div class="btns"><button class="btn line" data-close>Закрыть</button><button class="btn ${running ? 'danger' : 'good'}" id="fb-go">${running ? 'Остановить в FB' : 'Запустить в FB'}</button></div>`, (b) => {
        $('#fb-go', b).onclick = async () => {
          try { const a = await api('/api/fb/status/plan', { body: { level, fb_id: r.id, run: !running,
            source_profile: r.source_profile, source_cabinet: r.source_cabinet, reason: $('#fb-reason', b).value } });
            sheet.close(); actionSheet(a, () => render()); } catch (e) { toast(e.message, 'bad'); hap('error'); }
        };
      });
    };
  };

  // ---------- Запуск рекламы: кабинеты → кампания Keitaro → креативы → проверка и запуск
  // Every creative becomes its own 1-3-1 campaign; the uploads run one after another on the server (launches.py)
  const CTA = [['LEARN_MORE', 'Подробнее'], ['SIGN_UP', 'Регистрация'], ['SHOP_NOW', 'В магазин'],
    ['GET_OFFER', 'Узнать стоимость'], ['APPLY_NOW', 'Подать заявку'], ['NO_BUTTON', 'Без кнопки']];
  const newLaunchDraft = () => ({account: '', ads: [], campaign: '', creatives: [], mode: 'spread', q: '',
    adQuery: '', adFilter: 'all', selectionCleared: false, pairs: [], preset: '', presetCampaign: '', ruleVersion: '', ruleCampaign: '',
    adsets: 3, budget: '', budgetCurrency:'', campaignDailyBudget: '', page: '', pixel: '', pageCleared:false, pixelCleared:false, start: 'now', cta: 'LEARN_MORE', buyer: ''});
  const L = newLaunchDraft();
  let storedLaunchKey, pendingLaunch = null, submittingLaunch = false;
  function restoreLaunchDraft() {
    const id = ME?.user?.id;
    const key = id == null ? '' : `ktp.launch.v2.${encodeURIComponent(location.pathname || '/')}.${encodeURIComponent(String(id))}`;
    if (storedLaunchKey === key) return;
    if (storedLaunchKey !== undefined || key) Object.assign(L, newLaunchDraft());
    storedLaunchKey = key;
    pendingLaunch = null;
    if (!key) return;
    try {
      const data = JSON.parse(localStorage.getItem(key));
      const draft = data?.draft;
      if (draft && Array.isArray(draft.ads) && Array.isArray(draft.creatives) && Array.isArray(draft.pairs)) {
        for (const k of Object.keys(L)) if (Object.hasOwn(draft, k)) L[k] = draft[k];
      }
      if (data?.pending?.plan?.plan_id && data.pending.snapshot) pendingLaunch = data.pending;
    } catch (e) { /* Storage can be unavailable or contain an older format. */ }
  }
  function storeLaunchDraft(clear = false) {
    if (!storedLaunchKey) return;
    try {
      if (clear && !pendingLaunch) localStorage.removeItem(storedLaunchKey);
      else localStorage.setItem(storedLaunchKey, JSON.stringify({draft: L, pending: pendingLaunch}));
    } catch (e) { /* Draft still survives navigation in memory. */ }
  }
  const plural = (n, one, few, many) => { const a = n % 10, b = n % 100; return a === 1 && b !== 11 ? one : a >= 2 && a <= 4 && (b < 12 || b > 14) ? few : many; };
  const campWord = (n) => `${n} ${plural(n, 'кампанию', 'кампании', 'кампаний')}`;
  const host = (u) => { try { return new URL(u).host; } catch (e) { return u || '·'; } };
  const mskTime = (s) => {
    if (!s) return '·';
    const timestamp = String(s);
    const d = new Date(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(timestamp) && !/(?:Z|[+-]\d{2}:\d{2})$/i.test(timestamp) ? timestamp + '+03:00' : timestamp);
    return isNaN(d) ? String(s) : d.toLocaleString('ru-RU', { timeZone: 'Europe/Moscow', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) + ' МСК';
  };
  const startTimeText = (s) => {
    const base = mskTime(s);
    if (!s || base === '·') return base;
    try {
      const timestamp = String(s);
      const d = new Date(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(timestamp) && !/(?:Z|[+-]\d{2}:\d{2})$/i.test(timestamp) ? timestamp + '+03:00' : timestamp);
      if (isNaN(d)) return base;
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (!tz || tz === 'Europe/Moscow') return base;
      const localHm = d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
      const mskHm = d.toLocaleTimeString('ru-RU', { timeZone: 'Europe/Moscow', hour: '2-digit', minute: '2-digit' });
      return localHm && localHm !== mskHm ? `${base} (${localHm} по вашему времени)` : base;
    } catch (e) { return base; }
  };
  const BATCH_ST = { queued: ['В очереди', 'gray'], running: ['Идёт', 'acc'], done: ['Готово', 'good'], partial: ['Частично', 'warn'],
    requires_verification: ['Требует проверки', 'warn'], failed: ['Ошибка', 'bad'], interrupted: ['Прерван', 'bad'], cancelled: ['Отменено', 'gray'],
    prepared: ['Не подтверждён', 'gray'], expired: ['Срок плана истёк', 'gray'] };
  const JOB_ST = { queued: ['В очереди', 'gray'], submitted: ['Отправлено', 'acc'], creating: ['Создаётся', 'acc'],
    found: ['Найдено', 'acc'], attached: ['Привязано', 'good'], requires_verification: ['Требует проверки', 'warn'],
    failed: ['Ошибка', 'bad'], cancelled: ['Отменено', 'gray'] };
  const adTitle = (name, id) => name && String(name) !== String(id) ? name : 'Кабинет без названия';
  const pairCreativeId = (c) => c.id || c.path;

  function pairsOf(mode, draft=L) {
    const ads = draft.ads, cr = draft.creatives;
    if (!ads.length || !cr.length) return [];
    if (mode === 'pairs') return draft.pairs.flatMap(({ad_account_id, creative_id}) => {
      const creative = cr.find((c) => pairCreativeId(c) === creative_id);
      return ads.includes(ad_account_id) && creative ? [[ad_account_id, creative]] : [];
    });
    if (mode === 'spread') {
      const n = Math.max(ads.length, cr.length);
      return Array.from({ length: n }, (_, i) => [ads[i % ads.length], cr[i % cr.length]]);
    }
    const out = [];
    cr.forEach((c) => ads.forEach((a) => out.push([a, c])));
    return out;
  }

  function amount(value, currency = '') {
    if (value == null || String(value).trim() === '' || !Number.isFinite(Number(value))) return null;
    const formatted = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 6}).format(Number(value));
    return currency === 'USD' ? `$${formatted}` : currency ? `${formatted} ${currency}` : formatted;
  }
  function reviewedBudget(review) {
    if (review?.version!==1 || typeof review.amount!=='string' || !/^\d+(?:\.\d{1,6})?$/.test(review.amount) || !/^[A-Z]{3}$/.test(review.currency)) return null;
    const [whole,fraction]=review.amount.split('.');
    const value=whole.replace(/\B(?=(\d{3})+(?!\d))/g,' ')+(fraction?','+fraction:'');
    return review.currency==='USD'?'$'+value:value+' '+review.currency;
  }
  function dailyBadge(limit) {
    const cap = amount(limit?.daily_spend_limit, limit?.currency), left = amount(limit?.daily_spend_remaining, limit?.currency);
    if (limit?.freshness === 'error') return '<span class="pill bad flow-pill">Ошибка лимита</span>';
    if (limit?.freshness === 'unknown' || cap == null) return '<span class="pill gray flow-pill">Лимит неизвестен</span>';
    if (limit?.stale || limit?.freshness === 'stale') return `<span class="pill warn flow-pill">Устарело: ${esc(cap)}</span>`;
    return `<span class="pill acc flow-pill">Лимит: ${esc(cap)}${left == null ? '' : `, ост. ${esc(left)}`}</span>`;
  }
  function limitAge(ts) {
    const date = Date.parse(ts);
    if (!Number.isFinite(date)) return 'Неизвестен';
    const minutes = Math.max(0, Math.floor((Date.now() - date) / 60000));
    return minutes < 60 ? `${minutes} мин назад` : minutes < 1440 ? `${Math.floor(minutes / 60)} ч назад` : `${Math.floor(minutes / 1440)} дн. назад`;
  }
  function chunkText(count, size) { return count && size ? `Порций: ${count}, до ${size} в каждой` : ''; }
  function scheduledAdsets(plan) {
    if (plan?.provider!=='bulka' || !Array.isArray(plan.timing) || !plan.timing.length) return '';
    const time=plan.timing[0]?.start_time;
    if (typeof time!=='string' || !plan.timing.every(t=>t?.start==='tonight' && t.timezone==='Europe/Moscow' && t.creation==='immediate_paused' && t.dispatch_at===null && t.start_time===time)) return '';
    return 'Время начала адсетов: '+mskTime(time.replace(/([+-]\d{2})(\d{2})$/,'$1:$2'))+'. Создание на паузе, при подтверждении плана.';
  }
  function paidLaunchState(state) {
    const unsent=state?.provider==='bulka' && state.confirmed===false && state.can_discard_preview===true &&
      state.delivery_status==='PAUSED' && ['failed','expired'].includes(state.status);
    if (unsent) return {label:'Запуск не отправлен',detail:'Параметры остались в черновике. Можно подготовить новый предпросмотр.',tone:'gray'};
    if (!bulka?.isPaidReceipt?.(state)) return null;
    if (state.confirmed!==true) {
      if (state.status==='expired' || state.launch_state==='expired') return {label:'Срок плана истёк',tone:'gray'};
      if (['failed','cancelled','requires_verification'].includes(state.status)) return {label:'Результат подтверждения требует проверки',tone:'warn',recheck:true};
      return {label:'Подтверждение запуска пока не получено',tone:'gray',poll:true};
    }
    const created=state.created_campaigns,total=state.total_campaigns??state.total;
    const countText=Number.isInteger(created)&&created>0&&Number.isInteger(total)&&total>0?` (${created} из ${total})`:'';
    if (state.launch_state==='active' && state.delivery_status==='ACTIVE') return {label:'Показы включены',detail:`Кампании созданы${countText} и уже запущены в Meta.`,tone:'good'};
    if (state.launch_state==='scheduled' && state.delivery_status==='ACTIVE' && typeof state.start_at==='string' && Number.isFinite(Date.parse(state.start_at))) {
      const review=state.launch_review;
      if (review?.version===1 && (review.start!=='tonight' || Date.parse(review.start_at)!==Date.parse(state.start_at)))
        return {label:'Требуется проверка времени запуска',tone:'warn',recheck:true};
      return {label:'Запуск запланирован',detail:`Кампании созданы${countText}. Показы начнутся ${startTimeText(state.start_at)}. Повторно нажимать «Запустить» не нужно.`,tone:'good'};
    }
    if (['expired','blocked','partial','verification_required'].includes(state.launch_state)
        && Number.isInteger(created) && created>0 && Number.isInteger(total) && created<total) {
      const unsent=state.not_submitted_campaigns;
      return {label:'Создано частично',tone:'warn',recheck:true,detail:
        `Создание подтверждено: ${created} из ${total}.${unsent>0?' Не отправлено: '+unsent+'.':''} Состояние показов проверяется отдельно.`};
    }
    if (['blocked','expired'].includes(state.launch_state) && ['UNKNOWN','ACTIVE','PARTIAL'].includes(state.delivery_status))
      return {label:'Требуется проверка показов',detail:state.launch_detail,tone:'warn',recheck:true};
    const stageDetails={
      queued:'Запрос принят Булкой. Кампании скоро начнут создаваться, повторно нажимать «Запустить» не нужно.',
      creating:Number.isInteger(created)&&created>0&&Number.isInteger(total)&&total>0?`Создано ${created} из ${total}. Ждём завершения, повторно нажимать «Запустить» не нужно.`:'Булка создаёт кампании в Meta. Обычно это занимает 1-2 минуты, повторно нажимать «Запустить» не нужно.',
      verifying:`${Number.isInteger(created)&&created>0&&Number.isInteger(total)&&total>0?`Создано ${created} из ${total}. `:''}KT Pilot проверяет кампании перед включением. Повторно нажимать «Запустить» не нужно.`,
      activating:'Кампании созданы и проходят включение. Повторно нажимать «Запустить» не нужно.',
    };
    const stages={
      queued:['Запуск в очереди','gray',true], creating:['Создаются кампании','acc',true],
      verifying:['Кампании созданы, идёт сверка','acc',true], activating:['Включаются показы','acc',true],
      blocked:['Запуск остановлен','bad',false], verification_required:['Требуется проверка запуска','warn',false],
      partial:['Запуск выполнен частично','warn',false],
      expired:['Срок плана истёк','gray',false]
    };
    const [label,tone,poll]=stages[state.launch_state] || ['Состояние показов проверяется','warn',true];
    const detail=typeof state.launch_detail==='string'&&state.launch_detail.trim()?state.launch_detail:(stageDetails[state.launch_state]||'');
    return {label,tone,poll,recheck:['verification_required','partial'].includes(state.launch_state),detail};
  }
  function pairDelivery(job, progress) {
    if (!['partial','verification_required','expired','blocked'].includes(progress.launch_state)) return '';
    if (job.creation_status==='not_submitted') return '<span class="small">Создание не отправлялось.</span>';
    const id=typeof job.campaign_id==='string' && /^\d+$/.test(job.campaign_id)?job.campaign_id:'';
    const created=job.creation_status==='created' && typeof job.created_campaign_id==='string' && /^\d+$/.test(job.created_campaign_id)?job.created_campaign_id:'';
    const at=job.delivery_observed_at;
    const dated=id && typeof at==='string' && /(?:Z|[+-]\d{2}:\d{2})$/i.test(at) && Number.isFinite(Date.parse(at));
    const proven=dated && ['ACTIVE','PAUSED'].includes(job.delivery_status);
    if (!proven && dated && ['ACTIVE','PAUSED'].includes(job.observed_root_status)) {
      return `<span class="small">Кампания ${esc(id)} ${job.observed_root_status==='ACTIVE'?'включена':'на паузе'} · Состояние всей пары не подтверждено · ${esc(mskTime(at))}</span>`;
    }
    const active=progress.launch_review?.start==='tonight'?'Включено по расписанию':'Показы включены';
    const labels=job.last_verified_only===true?
      {ACTIVE:'По последней проверке показы были включены',PAUSED:'По последней проверке кампания была на паузе'}:
      {ACTIVE:active,PAUSED:'На паузе'};
    const status=proven?labels[job.delivery_status]:'Состояние показов не подтверждено';
    const identity=id||(created||'');
    return `<span class="small">${identity?'Кампания '+esc(identity)+(created&&!proven?' создана':'')+' · ':''}${status}${proven?' · '+esc(mskTime(at)):''}</span>`;
  }
  function launchPresetLabel(preset) {
    return preset ? [preset.name, preset.geo, preset.version && `v${preset.version}`].filter(Boolean).join(' · ') : '';
  }
  function previewLaunch(plan, nameOf, preset, summary = null) {
    const terms = plan.delivery_budget || preset;
    const budgetType = plan.budget_type ?? terms?.budget_type;
    const budgetObject = plan.budget_object ?? terms?.budget_object;
    const adsets = plan.adsets ?? plan.launch_review?.adsets_per_campaign;
    const adsetBudget = budgetType === 'daily' && budgetObject === 'adset' && Number.isInteger(adsets) && adsets > 0;
    const conflicts = (plan.conflicts || []).filter((c) => c.code !== 'cyclic_reuse' && !(adsetBudget && c.code === 'budget_estimate_abo'));
    const legacy = !plan.provider || plan.provider==='fbtool';
    const currency = (value, fallback) => value==null ? fallback : typeof value==='string' && /^[A-Z]{3}$/.test(value) ? value : '';
    const planCurrency=currency(plan.budget_currency,legacy?'USD':'');
    const budget=(value,unit)=>{
      const formatted=amount(value,unit);
      return formatted!==null && !unit ? formatted+' (валюта не указана)' : formatted;
    };
    const chunkSummary = chunkText(plan.chunk_count, plan.chunk_size);
    return `<section class="card flow-panel" aria-label="План запуска">
      <div class="flow-bar"><b>Кампаний: ${esc(plan.total_campaigns ?? plan.pairs.length)}</b>${chunkSummary ? `<span>${esc(chunkSummary)}</span>` : ''}</div>
      <div class="kv small">
        ${preset ? `<span class="muted">Связка</span><b>${esc(launchPresetLabel(preset))}</b>` : ''}
        <span class="muted">Дневной бюджет</span><b>${esc(reviewedBudget(plan.launch_review) ?? budget(plan.estimated_total_budget,planCurrency) ?? 'Не задан')}</b>
        ${summary?.start ? `<span class="muted">Старт показов</span><b>${esc(summary.start)}</b>` : ''}
        ${Number.isInteger(adsets) && adsets > 0 ? `<span class="muted">Адсетов в кампании</span><b>${adsets}</b>` : ''}
        ${summary?.rules ? `<span class="muted">Автоправила</span><b>${esc(summary.rules)}</b>` : ''}
      </div>
      ${summary?.warning ? `<span class="small muted">${esc(summary.warning)}</span>` : ''}
      ${!plan.launch_review && scheduledAdsets(plan)?`<span class="small muted">${esc(scheduledAdsets(plan))}</span>`:''}
      ${plan.cyclic_note ? `<p class="banner">${esc(plan.cyclic_note)}. Чтобы задать пары вручную, вернитесь к шагу «Креативы».</p>` : ''}
      ${conflicts.length ? `<ul class="flow-list">${conflicts.map((c) => `<li class="${c.severity === 'error' ? 'bad-t' : 'warn-t'}">${esc(c.message)}${technical(c.code)}</li>`).join('')}</ul>` : ''}
      <ol class="preview-pairs">${plan.pairs.map((p) => {
        const id = p.ad_account_id || p.ad_account, d = p.daily_limit;
        const cabinet = p.ad_account_name ? adTitle(p.ad_account_name, id) : nameOf(id);
        const unit = currency(p.budget_currency,planCurrency);
        const perAdset = adsetBudget && p.estimated_daily_budget != null
          ? budget(p.daily_budget_per_adset ?? plan.daily_budget_per_adset ?? Number(p.estimated_daily_budget) / adsets, unit) : null;
        const limitLines = d ? [
          `Заданный лимит: ${amount(d.daily_spend_limit, d.currency) ?? 'Неизвестен'}; остаток: ${amount(d.daily_spend_remaining, d.currency) ?? 'Неизвестен'}`,
          `Кэш: ${limitAge(d.synced_at)}; бюджет очереди: ${amount(d.planned_queue_budget, d.currency) ?? 'Неизвестен'}`,
          d.source_error,
        ] : [];
        return `<li><div class="preview-pair"><div><b>${esc(cabinet)}</b><span class="small muted">${esc(p.creative_filename || p.creative || 'Креатив без названия')}</span></div>
          <div class="stack small"><span>Бюджет кампании в день <b>${esc(budget(p.estimated_daily_budget,unit) ?? 'Не задан')}</b></span>
            ${perAdset ? `<span>Бюджет адсета в день <b>${esc(perAdset)}</b></span>` : ''}</div>
          <div class="stack small">${d ? dailyBadge(d) : ''}${technical(id, ...limitLines)}</div></div></li>`;
      }).join('')}</ol></section>`;
  }

  function batchCard(b, provider='fbtool') {
    const paid=provider==='bulka'?paidLaunchState(b):null;
    const [t, cls] = paid?[paid.label,paid.tone]:BATCH_ST[b.requires_verification ? 'requires_verification' : b.status] || ['Статус неизвестен', 'gray'];
    const canReadPlan = !b.batch?.created_by || String(b.batch.created_by) === String(ME?.user?.id);
    const prefix=provider==='bulka'?'bulka/':'';
    const route = b.plan_id && canReadPlan ? `launchplan/${prefix}${encodeURIComponent(b.plan_id)}` : `batch/${prefix}${encodeURIComponent(b.batch?.id || b.id)}`;
    return `<a class="card flow-link" href="#${route}"><div class="flow-bar"><b>${esc(b.campaign_name || b.batch?.campaign_name || 'Запуск рекламы')}</b>
      <span class="pill ${cls} flow-pill">${t} · ${Math.max(b.created_campaigns??0,b.stage_counts?.attached??b.done??0)}/${b.total_campaigns ?? b.total ?? 0}</span></div>
      ${b.plan_id ? `<span class="small muted">${esc(chunkText(b.chunk_count, b.chunk_size))}</span>` : ''}</a>`;
  }

  function fbToolWizardSession() {
    restoreLaunchDraft();
    return {draft:L, get pending(){return pendingLaunch;}, set pending(value){pendingLaunch=value;},
      get submitting(){return submittingLaunch;}, set submitting(value){submittingLaunch=value;}, save:storeLaunchDraft};
  }
  let ruleLaunchContext = null;
  SCREENS.launch = async (arg, mount, alive) => {
    const provider=selectedProvider('launch'), isBulka=provider==='bulka';
    setTitle('Запуск рекламы', 'Кабинеты, кампания и креативы');
    let adapter;
    if (isBulka) {
      try { adapter=await bulka.wizard(arg.startsWith('bulka/') ? arg.slice(6) : '',newLaunchDraft); }
      catch(error) { if (alive() && mount(errorBanner('Не удалось открыть сохранённые связки Булки',error,'retry'))) handlers.retry=render; return; }
      if (!alive()) return;
      lastBulkaSetup.set(providerKey(),adapter.setup?.id || '');
    }
    const launchSession=isBulka?adapter.session:fbToolWizardSession(), L=launchSession.draft;
    const launchApi=isBulka?adapter.request:api, saveDraft=clear=>launchSession.save(clear), pairsFor=mode=>pairsOf(mode,L);
    const st = await launchApi('/api/fb/state');
    if (!alive()) return;
    if (st.ok === false) {
      if (mount(errorBanner((isBulka?'Булка недоступна':'FBTool недоступен'), st.reason, 'retry', !isBulka && st.need_session ? '<span>Попросите владельца обновить сессию FBTool.</span>' : ''))) handlers.retry = render;
      return;
    }
    if (!st.can_launch) { mount(empty('Запускать рекламу могут баер, тимлид и овнер')); return; }
    const [accs, kc, rb, cb] = await Promise.all([launchApi('/api/fb/accounts?all=1'), launchApi('/api/fb/campaigns'),
      launchApi('/api/fb/batches').catch((error) => ({error})), launchApi('/api/fb/cabinets')]);
    if (!alive()) return;
    const accounts = accs.accounts || [];          // every FBTool account of the session: to pick one's own cabinets
    const authByProfile = new Map();
    function rememberAuthorization(id, evidence) {
      if (!isBulka || !['verified','needs_authorization'].includes(evidence?.state)) return;
      const stamp = evidence.checked_at;
      const match = typeof stamp === 'string' && /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(?:Z|\+0000|\+00:00)$/.exec(stamp);
      if (stamp != null && !match) return;
      // Date.parse drops sub-millisecond evidence returned by the profile.
      const time = match ? match[1]+'.'+(match[2] || '').padEnd(6,'0') : '';
      const previous = authByProfile.get(String(id));
      if (previous && (time < previous.time || (time === previous.time && previous.state === 'needs_authorization'))) return;
      authByProfile.set(String(id), {time, state:evidence.state});
    }
    accounts.forEach(profile=>rememberAuthorization(profile.id,profile.authorization_health));
    const needsAuthorization = () => isBulka && authByProfile.get(String(L.account))?.state==='needs_authorization';
    let myCabs = cb.mine || [];
    const myAccs = () => [...new Set(myCabs.map((c) => c.account))];
    if (adapter?.setup && !myAccs().includes(L.account)) {
      if (mount(errorBanner('Кабинет сохранённой связки недоступен', 'Проверьте закрепление кабинета в Булке.', 'retry'))) handlers.retry=render;
      return;
    }
    if (!myAccs().includes(L.account)) { L.account = myAccs()[0] || ''; L.ads = []; L.pairs = []; }
    const camps = kc.campaigns || [];
    const plans = rb.plans || [];
    const recent = [...plans, ...(rb.batches || []).filter((b) => !plans.some((p) => p.plan_id === b.parent_plan_id))];
    let adRows = [], info = null, presets = [], ruleProfiles = [], ruleProfilesError = '', ruleOptions = null;
    let pages = [], pixels = [], launchOptions = null, pagesError = '', pagesLoading = false, rulesLoading = false, presetsLoading = false, pagesMissing = [];
    let adsRequest = 0, campaignRequest = 0, pagesRequest = 0, rulesRequest = 0, pagesKey = '', rulesKey = '';
    let launching = false, adapting = false, uploads = 0, adsReady = false;
    let limits = null, limitsBusy = false;
    const scopedLimits = new Map();

    const guided = Boolean(isBulka && adapter.setup && String(adapter.setup.keitaro_campaign_id)===String(L.campaign));
    const startControls = `<span class="lbl">Время запуска</span>${chips([['now','Сразу'],['tonight','00:00 МСК']], L.start, 'start')}`;
    const ruleControls = `
        <label class="lbl" for="l-rule-version">Пресет правил автопилота</label>
        <select class="inp" id="l-rule-version" data-change="ruleversion"><option value="">Правила по умолчанию для кампании</option></select>
        <div class="tiny muted" id="l-rule-description">Правила управляют остановками, возвратом и копиями после запуска. Связка ${isBulka?'Булки':'FBTool'} выбирается отдельно.</div>
        <button type="button" class="rp-text-button" data-act="rulesmanage">Выбрать или изменить пресет для этого запуска</button>`;
    const html = `
      ${!isBulka && st.dry_run ? '<div class="banner">Мост FBTool в сухом режиме: мастер заполнит форму, но кампании не создаст.</div>' : ''}
      ${st.write_enabled ? '' : '<div class="banner bad">Режим «Только чтение»: запуск заблокирован. Изменить режим может владелец.</div>'}
      ${guided?'<details class="card flow-panel"><summary>Лимиты и черновик</summary>':'<section class="card flow-panel" aria-label="Дневные лимиты">'}
        <div class="flow-bar"><b>Дневные лимиты</b>
        <label class="flow-check"><input type="checkbox" role="switch" id="l-limit-auto" data-change="limitsauto" disabled>Авто из ${isBulka?'Булки':'FBTool'}</label>
        <button type="button" class="btn line sm" id="l-limit-refresh" data-act="limitsrefresh" disabled>Обновить лимиты</button>
        <button type="button" class="btn line sm" data-act="cleardraft">Очистить черновик</button></div>
        <span id="l-limit-status" class="small muted" role="status">Загружаю лимиты…</span><div id="l-limit-source" hidden></div><div id="l-limit-error" hidden></div>${guided?"</details>":"</section>"}
      <fieldset class="launch-form" id="l-form"><div class="card step" id="s1"><div class="step-h"><span class="n">${guided?2:1}</span><b>Кабинеты</b><span class="tiny muted" id="s1-sum"></span></div>
        <div id="l-accs"></div>
        <div class="launch-filters"><label class="stack small">Поиск по названию или ID<input class="inp" type="search" id="l-ad-query" value="${esc(L.adQuery)}" data-input="adquery"></label>
          <label class="stack small">Готовность<select class="inp" id="l-ad-filter" data-change="adfilter">${[['all','Все'],['ready','Готовы'],['issues','С проблемами']].map(([v,l]) => `<option value="${v}" ${L.adFilter === v ? 'selected' : ''}>${l}</option>`).join('')}</select></label></div>
        <div class="flow-bar"><button class="btn sm line" id="l-ad-all" data-act="adall" disabled>Выбрать все</button><button class="btn sm line" id="l-ad-reset" data-act="adreset" disabled>Сбросить выбор</button>
          <span class="small muted" id="l-ad-count" role="status"></span></div>
        <div class="launch-cabinets" id="l-ads">${skeleton(1)}</div><div id="l-ad-empty" class="small muted" hidden>Нет кабинетов по этому фильтру. Измените запрос или готовность.</div>
        <button class="btn sm line flow-start" data-act="cabadd">Добавить свой кабинет из ${isBulka?'Булки':'FBTool'}</button></div>
      <div class="card step" id="s2" ${guided?"hidden":""}><div class="step-h"><span class="n">2</span><b>Кампания Keitaro</b><span class="tiny muted" id="s2-sum"></span></div>
        <div class="stack" id="l-camp"></div><span class="small" id="l-preset-current" role="status" hidden></span></div>
      <div class="card step" id="s3"><div class="step-h"><span class="n">3</span><b>Креативы</b><span class="tiny muted" id="s3-sum"></span></div>
        <label class="drop"><input type="file" id="l-files" multiple accept="${isBulka?'image/jpeg,image/png,image/webp,image/gif,video/mp4,video/webm':'video/mp4,video/quicktime,image/jpeg,image/png'}">
          <b id="l-drop">Добавить видео или картинки</b><span class="tiny">${isBulka?'до 25 МБ на файл, суммарно до 50 МБ':'можно сразу несколько, до 50 МБ каждый'}</span></label>
        <div class="files" id="l-creo"></div><div class="stack" id="l-mode"></div></div>
      <div class="card step" id="s4"><div class="step-h"><span class="n">4</span><b>Проверка и запуск</b></div>${guided?startControls:ruleControls}
        <div class="banner bad" id="l-error" role="alert" hidden></div>
        <div class="stack" id="l-sum"></div>
        <details id="l-adv"><summary>${guided?'Дополнительно: правила, бюджет и данные Meta':'Дополнительно: связка, бюджет, время старта'}</summary><div class="stack flow-detail-body">${guided?ruleControls:""}
          <div class="stack" id="l-preset-settings">
            <label class="lbl" for="l-preset">Связка ${isBulka?'Булки':'FBTool'}: гео, возраст, бюджет, ставка</label>
            <select class="inp" id="l-preset" data-change="preset"><option value="">Подобрать по кампании</option></select>
            <span class="tiny muted" id="l-preset-description"></span>
            <button type="button" class="rp-text-button" data-act="presetsretry">Обновить связки ${isBulka?'Булки':'FBTool'}</button>
          </div>
          <div class="kv2"><div class="stack"><label class="lbl" for="l-budget">${isBulka?'Бюджет':'Бюджет адсета, $'}</label>
              <input class="inp" type="number" id="l-budget" min="1" step="1" ${isBulka?'disabled aria-describedby="l-budget-help"':''} placeholder="из связки" value="${isBulka?'':esc(L.budget)}" data-input="budget"></div>
            <div class="stack"><label class="lbl" for="l-adsets">Адсетов</label>
              <input class="inp" type="number" id="l-adsets" min="1" max="10" value="${L.adsets}" data-input="adsets"></div></div>
          ${isBulka?'<span class="tiny muted" id="l-budget-help" hidden></span>':''}
          ${guided?'':startControls}
          <label class="lbl" for="l-cta">Кнопка в объявлении</label>
          <select class="inp" id="l-cta" data-change="cta">${CTA.map(([v, t]) => `<option value="${v}" ${v === L.cta ? 'selected' : ''}>${esc(t)}</option>`).join('')}</select>
          <label class="lbl" for="l-page">Фан-страница</label>
          <select class="inp" id="l-page" data-change="page"><option value="">${isBulka?'Выберите страницу':'Автоматически, выберет FBTool'}</option></select>
          <span class="tiny muted" id="l-page-description">Выберите кабинет и связку, чтобы увидеть доступные страницы.</span>
          <div id="l-page-diagnostics" hidden></div>
          <button type="button" class="rp-text-button" data-act="pagesretry">Обновить список страниц</button>
          ${isBulka?'<label class="lbl" for="l-pixel">Пиксель кабинета</label><select class="inp" id="l-pixel" data-change="pixel"><option value="">Выберите пиксель</option></select>':''}
          <label class="lbl" for="l-buyer">Метка баера в ссылке (buyer=)</label>
          <input class="inp" id="l-buyer" placeholder="По группе кампании Keitaro, если не указана" value="${esc(L.buyer)}" data-input="buyer"></div></details>
        <div class="banner info flow-status" id="l-status" role="status" aria-live="polite" hidden></div>
        <button class="btn flow-primary" id="l-go" data-act="go" disabled aria-describedby="l-why">Проверить и запустить</button>
        <span class="tiny muted" id="l-why"></span></div></fieldset>
      ${rb.error ? errorBanner('Не удалось загрузить последние запуски', rb.error, 'recentretry') : recent.length ? `<div class="sec-title">Последние запуски</div><div class="list">${recent.map(item=>batchCard(item,provider)).join('')}</div>` : ''}`;
    const setupPicker = isBulka && adapter.setups.length ? `<section class="card flow-panel"><label for="bulka-setup">${guided?'<span class="n">1</span> ':''}Сохранённая связка</label><select class="inp" id="bulka-setup" data-change="bulkaselect"><option value="">Свои параметры</option>${adapter.setups.map(s=>`<option value="${esc(s.id)}" ${s.id===adapter.setup?.id?'selected':''}>${esc(s.label)}</option>`).join('')}</select></section>` : '';
    if (!mount(setupPicker + html)) return;
    if (isBulka) {
      if (Array.isArray(st.start_modes)) for (const chip of $$('[data-act="start"]')) {
        chip.disabled=!st.start_modes.includes(chip.dataset.v);
        if (chip.disabled) chip.title=st.start_unavailable?.[chip.dataset.v] || 'Время недоступно для этого запуска.';
      }
      handlers.bulkaselect = id => { if (!id || adapter.setups.some(s=>s.id===id)) go('launch/bulka'+(id?'/'+encodeURIComponent(id):'')); };
      if (adapter.legacy) {
        const receipt=document.createElement('section');receipt.className='card flow-panel';
        document.querySelector('#l-form').before(receipt);
        await bulka.legacyReceipt(receipt,adapter.legacy,alive,render);
        if (!alive()) return;
      }
    }
    handlers.recentretry = render;
    handlers.cleardraft = async () => {
      if (launchSession.submitting || uploads || launchSession.pending) {
        toast(launchSession.pending ? 'Сначала проверьте результат прежнего запуска' : 'Дождитесь завершения текущего действия'); return;
      }
      if (!await confirmBox('Очистить черновик запуска?') || !alive()) return;
      Object.assign(L, newLaunchDraft(), {selectionCleared:true}); saveDraft(true); render();
    };

    const adName = (id) => adTitle(adRows.find((x) => x.id === id)?.name, id);

    // 1. ad accounts: only one's own, taken in «Добавить свой кабинет» (owner, 2026-10-16)
    const accName = (id) => (accounts.find((a) => a.id === id) || {}).name || (myCabs.find((c) => c.account === id) || {}).account_name || 'Профиль без названия';
    function drawAccs() {
      const ids = myAccs();
      $('#l-accs').innerHTML = ids.length > 1 ? `<label class="stack small">Профиль ${isBulka?'Булки':'FBTool'}<select class="inp" data-change="accselect">${ids.map((id) => `<option value="${esc(id)}" ${L.account === id ? 'selected' : ''}>${esc(accName(id))}</option>`).join('')}</select></label>`
        : ids.length ? `<span class="small muted">Профиль ${isBulka?'Булки':'FBTool'}: ${esc(accName(ids[0]))}</span>` : '';
    }
    async function loadAds() {
      const request = ++adsRequest, account = L.account;
      const fresh = () => alive() && request === adsRequest && account === L.account;
      const box = $('#l-ads');
      adsReady = false;
      drawAccs();
      loadLaunchChoices(); updateAdScope(); refresh();
      if (!L.account) {
        adRows = []; L.ads = []; L.pairs = [];
        box.innerHTML = `<div class="banner">У вас пока нет кабинетов для запуска. Добавьте свой кабинет из ${isBulka?'Булки':'FBTool'}.</div>`;
        loadLaunchChoices(); refresh(); return;
      }
      box.innerHTML = `${skeleton(1)}<span class="tiny muted">${isBulka?'Загружаем кабинеты Булки…':'FBTool отдаёт список кабинетов до 30 секунд…'}</span>`;
      let r;
      try { r = await launchApi(`/api/fb/ad-accounts?account=${encodeURIComponent(account)}`); } catch (e) {
        if (!fresh()) return;
        box.innerHTML = errorBanner((isBulka?'Не удалось загрузить кабинеты Булки':'Не удалось загрузить кабинеты FBTool'), e, 'adsretry');
        handlers.adsretry = loadAds;
        return;
      }
      if (!fresh()) return;
      adRows = (r.ad_accounts || []).filter((a) => a.mine).map((a) => ({...a, id: String(a.id)}));
      const usable = adRows.filter((a) => a.usable);
      const hadChosen = L.ads.length>0;
      L.ads = L.ads.filter((id) => usable.some((a) => a.id === id));
      if (isBulka && hadChosen && !L.ads.length) L.selectionCleared=true;
      if (!L.ads.length && usable.length === 1 && !L.selectionCleared) L.ads = [usable[0].id];
      adsReady = true;
      trimPairs(); drawAds(); drawLimits(); drawMode(); loadLaunchChoices(); refresh();
    }
    const matchesAd = (a) => {
      const query = L.adQuery.trim().toLocaleLowerCase('ru');
      return (!query || a.id.toLowerCase().includes(query) || String(a.name || '').toLocaleLowerCase('ru').includes(query)) &&
        (L.adFilter === 'all' || (L.adFilter === 'ready' ? a.usable : !a.usable));
    };
    const dailyFor = (a) => scopedLimits.get(JSON.stringify([L.account, a.id.replace(/^act_/, '')])) || a.daily_limit;
    const cabinetBlockLabels = {
      not_claimed: 'Закрепите кабинет за собой.',
      no_write_access: 'Запуск недоступен по правам KT Pilot.',
      native_unavailable: 'Не удалось проверить кабинет в Meta. Обновите список.',
      native_inactive: 'Кабинет сейчас не активен в Meta.'
    };
    const cabinetBlockReason = a => isBulka
      ? cabinetBlockLabels[a.readiness_reason] || 'Готовность кабинета ещё не подтверждена.'
      : 'Не готов: проверьте активность и карту';
    function cabinetHint(a) {
      if (!a.usable) return cabinetBlockReason(a);
      if (!isBulka) return a.pixel ? 'Пиксель готов' : 'Пиксель создастся при запуске';
      if (!L.ads.includes(a.id)) return '';
      return !pagesLoading && !pagesError && !needsAuthorization() && pixels.some(p=>String(p.id)===String(L.pixel))
        ? 'Пиксель проверен' : pagesLoading ? 'Проверяем пиксель' : 'Пиксель не подтверждён';
    }
    function cabinetLimit(a) {
      const limit=dailyFor(a);
      const old=limit?.stale || limit?.freshness==='stale';
      if (guided) return technical(`Кабинет: ${a.id}`,old?'Данные о лимите устарели':null,limit?.source_error);
      return dailyBadge(limit)+technical(`Кабинет: ${a.id}`,a.pixel&&`Пиксель: ${a.pixel}`,limit?.source_error);
    }
    function drawAds() {
      $('#l-ads').innerHTML = [...adRows.filter((a) => a.usable), ...adRows.filter((a) => !a.usable)].map((a) => `<div class="launch-cab ${L.ads.includes(a.id) ? 'on' : ''}" data-cab-row="${esc(a.id)}">
        <label class="flow-check"><input type="checkbox" data-change="adpick" value="${esc(a.id)}" ${L.ads.includes(a.id) ? 'checked' : ''} ${a.usable ? '' : 'disabled'}>
          <span class="stack"><b>${esc(adTitle(a.name, a.id))}</b><span class="small muted" data-cab-hint>${esc(cabinetHint(a))}</span></span></label>
        <div class="cab-limit" data-cab-limit>${cabinetLimit(a)}</div></div>`).join('');
      updateAdScope();
    }
    function updateAdScope(filterRows = true) {
      const visible = adsReady ? adRows.filter(matchesAd) : [];
      if (adsReady && filterRows) {
        const ids = new Set(visible.map((a) => a.id));
        $$('[data-cab-row]', $('#l-ads')).forEach((row) => { row.hidden = !ids.has(row.dataset.cabRow); });
      }
      $('#l-ad-empty').hidden = !adsReady || visible.length > 0;
      $('#l-ad-all').disabled = !visible.some((a) => a.usable && !L.ads.includes(a.id));
      $('#l-ad-reset').disabled = !adsReady || !L.ads.length;
      $('#l-ad-count').textContent = adsReady ? `Выбрано: ${L.ads.length}. Показано: ${visible.length} из ${adRows.length}` : '';
    }
    function trimPairs() {
      L.pairs = L.pairs.filter((p) => L.ads.includes(p.ad_account_id) && L.creatives.some((c) => pairCreativeId(c) === p.creative_id));
    }
    function selectionChanged() { trimPairs(); updateAdScope(false); drawMode(); loadLaunchChoices(); refresh(); }
    function updateChecks() {
      $$('[data-change="adpick"]', $('#l-ads')).forEach((input) => {
        input.checked = L.ads.includes(input.value); input.closest('[data-cab-row]').classList.toggle('on', input.checked);
      });
    }
    handlers.adpick = (id, input) => {
      if (!adsReady || !adRows.some((a) => a.id === id && a.usable)) return;
      L.ads = input.checked ? [...new Set([...L.ads, id])] : L.ads.filter((x) => x !== id);
      L.selectionCleared = !L.ads.length;
      input.closest('[data-cab-row]').classList.toggle('on', input.checked);
      hap('light'); selectionChanged();
    };
    handlers.adall = () => { if (!adsReady) return; L.ads = [...new Set([...L.ads, ...adRows.filter((a) => a.usable && matchesAd(a)).map((a) => a.id)])]; L.selectionCleared = false; updateChecks(); selectionChanged(); };
    handlers.adreset = () => { L.ads = []; L.selectionCleared = true; updateChecks(); selectionChanged(); };
    handlers.adquery = (v) => { L.adQuery = v; saveDraft(); updateAdScope(); };
    handlers.adfilter = (v) => { L.adFilter = v; saveDraft(); updateAdScope(); };
    handlers.acc = (ds) => { L.account = ds.v; L.ads = []; L.pairs = []; L.page = ''; L.pixel = ''; L.pageCleared=L.pixelCleared=false; L.selectionCleared = false; saveDraft(); drawMode(); loadAds(); };
    handlers.accselect = (v) => handlers.acc({v});

    function drawLimits() {
      const control = $('#l-limit-auto'), refreshBtn = $('#l-limit-refresh');
      if (!limitsBusy) control.checked = limits?.auto_from_fbtool === true;
      control.disabled = limitsBusy || !limits || limits.can_configure === false;
      refreshBtn.disabled = limitsBusy;
      const latest = limits?.profiles?.find((p) => String(p.account) === String(L.account));
      $('#l-limit-status').textContent = limitsBusy ? 'Загружаю лимиты…' : !limits ? 'Нет данных о лимитах' :
        latest?.freshness === 'error' || latest?.error ? (isBulka?'Булка не вернула лимиты для выбранного профиля':'FBTool не вернул лимиты для выбранного профиля') :
        latest?.synced_at ? `${latest.stale ? 'Данные устарели. ' : ''}Последнее обновление: ${limitAge(latest.synced_at)}` : 'Время последнего обновления неизвестно';
      const raw = $('#l-limit-source');
      raw.hidden = !latest?.error;
      raw.innerHTML = latest?.error ? technical(latest.error.message || latest.error) : '';
      const byId = new Map(adRows.map((a) => [a.id, a]));
      $$('[data-cab-row]', $('#l-ads')).forEach((row) => {
        const a = byId.get(row.dataset.cabRow);
        if (a) $('[data-cab-limit]', row).innerHTML = cabinetLimit(a);
      });
    }
    function setLimits(result) {
      limits = result;
      if (!Array.isArray(result.items)) return;
      for (const item of result.items) {
        const id = item.ad_account_id ?? item.ad_account ?? item.id;
        if (item.account != null && id != null) scopedLimits.set(JSON.stringify([String(item.account), String(id).replace(/^act_/, '')]), item.daily_limit || item);
      }
    }
    async function withLimits(action, retry) {
      if (limitsBusy) return;
      limitsBusy = true; drawLimits();
      const error = $('#l-limit-error'); error.hidden = true;
      try { const result = await action(); if (alive()) setLimits(result); }
      catch (e) { if (alive()) { error.hidden = false; error.innerHTML = errorBanner('Не удалось обновить дневные лимиты', e, 'limitsretry'); handlers.limitsretry = retry; } }
      finally { limitsBusy = false; if (alive()) drawLimits(); }
    }
    const getLimits = () => withLimits(() => launchApi('/api/fb/daily-limits'), getLimits);
    handlers.limitsrefresh = () => withLimits(async () => {
      const account = L.account;
      const updated = await launchApi('/api/fb/daily-limits/refresh', account ? {body:{account}} : {method:'POST'});
      return {...updated, profiles:[...(limits?.profiles || []).filter((p) => account && String(p.account) !== account), ...(updated.profiles || [])]};
    }, handlers.limitsrefresh);
    handlers.limitsauto = (_, input) => {
      const enabled = input.checked;
      const save = () => withLimits(async () => ({...limits, ...await launchApi('/api/fb/daily-limits/settings', {body:{auto_from_fbtool: enabled}})}), save);
      return save();
    };
    getLimits();
    async function reloadCabs() {
      let result;
      try { result = await launchApi('/api/fb/cabinets'); } catch (e) { return; }
      if (!alive()) return;
      myCabs = result.mine || [];
      if (!myAccs().includes(L.account)) { L.account = myAccs()[0] || ''; L.ads = []; L.pairs = []; }
      loadAds();
    }
    async function cabSheet(accId) {
      if (!alive()) return;
      if (!accId) {
        sheet.open(`<b>Ваш аккаунт в ${isBulka?'Булке':'FBTool'}</b><span class="tiny muted">Выберите аккаунт, в котором лежат ваши кабинеты</span>
          <div class="list">${accounts.map((a) => `<button class="preset" data-k="${esc(a.id)}"><b>${esc(a.name || a.id)}</b><span>${esc(a.id)}</span></button>`).join('') || '<span class="small muted">Доступных аккаунтов нет</span>'}</div>
          <button class="btn line" data-close>Закрыть</button>`, (b) => { b.querySelectorAll('[data-k]').forEach((x) => { x.onclick = () => cabSheet(x.dataset.k); }); });
        return;
      }
      const acc = accounts.find((a) => a.id === accId) || {};
      sheet.open(`<b>${esc(acc.name || accId)}</b>${skeleton(1)}<span class="tiny muted">${isBulka?'Загружаем кабинеты Булки…':'FBTool отдаёт список кабинетов до 30 секунд…'}</span>`);
      const version = sheet.version;
      const fresh = () => alive() && version === sheet.version && !$('#sheet').hidden;
      let r;
      try { r = await launchApi(`/api/fb/ad-accounts?account=${encodeURIComponent(accId)}`); } catch (e) {
        if (!fresh()) return;
        sheet.open(`<div class="banner bad">${esc(e.message)}</div><button class="btn line" data-close>Закрыть</button>`); return;
      }
      if (!fresh()) return;
      const rows = r.ad_accounts || [];
      sheet.open(`<b>${esc(acc.name || accId)}</b><span class="tiny muted">Добавьте свои кабинеты: заливы из мини-аппа пойдут только в них. Кабинет, который уже взял кто-то другой, добавить нельзя.</span>
        <div class="list">${rows.map((a) => `<div class="row cab-sheet-row"><span class="stack"><b class="ellipsis">${esc(adTitle(a.name, a.id))}</b>
            <span class="tiny muted">${esc(a.usable ? 'Готов к запуску' : cabinetBlockReason(a))}</span>${technical(a.id)}</span>
            ${a.mine ? `<span class="pill good">ваш</span>${!isBulka || a.can_release===true ? `<button class="btn sm line" data-rm="${esc(a.id)}">Убрать</button>` : ''}`
              : isBulka && !a.available ? '<span class="pill gray">Закреплён</span>'
              : a.taken ? `<span class="pill gray">у ${esc(a.owner_name)}</span>${st.is_owner ? `<button class="btn sm line" data-rm="${esc(a.id)}">Убрать</button>` : ''}`
              : `<button class="btn sm" data-add="${esc(a.id)}" data-name="${esc(a.name || '')}">Добавить</button>`}</div>`).join('') || '<span class="small muted">В этом аккаунте нет кабинетов</span>'}</div>
        <div class="btns"><button class="btn line" data-back="1">‹ Другой аккаунт</button><button class="btn" data-close>Готово</button></div>`, (b) => {
        $('[data-back]', b).onclick = () => cabSheet('');
        b.querySelectorAll('[data-add]').forEach((x) => { x.onclick = async () => {
          x.disabled = true;
          try { await launchApi('/api/fb/cabinets/add', { body: { account: accId, ad_account: x.dataset.add, name: x.dataset.name, account_name: acc.name || '' } }); hap('success'); toast('Кабинет добавлен', 'good'); } catch (e) { toast(e.message, 'bad'); }
          await reloadCabs(); cabSheet(accId);
        }; });
        b.querySelectorAll('[data-rm]').forEach((x) => { x.onclick = async () => {
          x.disabled = true;
          try { await launchApi('/api/fb/cabinets/remove', { body: { account: accId, ad_account: x.dataset.rm } }); toast('Кабинет убран'); } catch (e) { toast(e.message, 'bad'); }
          await reloadCabs(); cabSheet(accId);
        }; });
      });
    }
    handlers.cabadd = () => { hap('light'); cabSheet(''); };

    // 2. Keitaro campaign
    function drawCamp() {
      const box = $('#l-camp');
      if (L.campaign && !info) { box.innerHTML = `${skeleton(1)}<span class="tiny muted">Загружаю кампанию: ссылка и гео…</span>`; return; }
      if (L.campaign && info) {
        box.innerHTML = `<div class="pick radio on chosen-campaign"><span class="tick" aria-hidden="true"></span><span class="stack"><b>${esc(info.campaign.name)}</b>
            <span class="tiny muted">Гео: ${esc((info.geo.codes || []).join(', ') || 'не указано')} · ${esc(host(info.link))}</span></span></div>
          ${info.geo.agree ? '' : '<span class="tiny warn-t">Гео в названии кампании и у офферов расходятся. Проверьте в Keitaro.</span>'}
          <details><summary>Ссылка и рекламные параметры</summary><div class="link-box">${esc(info.tracking_url || info.link)}</div>${technical(info.campaign.id)}</details>
          <button class="btn sm line flow-start" data-act="campchange">Выбрать другую кампанию</button>`;
        return;
      }
      box.innerHTML = `<label class="stack small">Поиск по названию или номеру кампании<input class="inp" id="l-q" type="search" value="${esc(L.q)}" data-input="q" autocomplete="off"></label>
        <div class="picks" id="l-camp-list"></div>`;
      drawCampList();
    }
    function drawCampList() {
      const q = L.q.trim().toLowerCase();
      const all = camps.filter((c) => !q || String(c.name).toLowerCase().includes(q) || String(c.id) === q);
      const list = all.slice(0, q ? 30 : 6);
      $('#l-camp-list').innerHTML = list.map((c) => `<button class="pick radio" data-act="camppick" data-id="${esc(c.id)}"><span class="tick" aria-hidden="true"></span>
          <span class="stack"><b>${esc(c.name)}</b>${c.group ? `<span class="tiny muted">${esc(c.group)}</span>` : ''}</span></button>`).join('')
        + (list.length ? '' : '<span class="small muted">Ничего не нашлось</span>')
        + (all.length > list.length ? `<span class="tiny muted">Показано ${list.length} из ${all.length}. Остальные доступны через поиск.</span>` : '');
    }
    handlers.q = (v) => { L.q = v; saveDraft(); drawCampList(); };
    handlers.camppick = (ds) => { L.campaign = ds.id; L.preset = ''; L.presetCampaign = ''; L.ruleVersion = ''; L.ruleCampaign = ''; info = null; hap('light'); drawPresets(); drawRuleProfiles(); drawCamp(); loadLaunchChoices(); refresh(); loadCampaign(); };
    handlers.campchange = () => { L.campaign = ''; L.preset = ''; L.presetCampaign = ''; L.ruleVersion = ''; L.ruleCampaign = ''; info = null; drawPresets(); drawRuleProfiles(); drawCamp(); loadLaunchChoices(); refresh(); };
    async function loadCampaign(force = false) {
      if (!L.campaign) return;
      const want = L.campaign, buyer = L.buyer, request = ++campaignRequest;
      const fresh = () => alive() && request === campaignRequest && want === L.campaign && buyer === L.buyer;
      let result;
      presetsLoading = true; drawPresets();
      try { result = await launchApi(`/api/fb/campaign/${encodeURIComponent(want)}?buyer=${encodeURIComponent(buyer)}${force ? '&fresh=true' : ''}`); } catch (e) {
        if (!fresh()) return;
        presetsLoading = false; info = null; drawPresets(); loadLaunchChoices(); refresh();
        $('#s2').hidden = false;
        $('#l-camp').innerHTML = errorBanner('Не удалось загрузить кампанию Keitaro', e, 'campretry',
          guided ? '' : '<button class="btn line sm" data-act="campchange">Выбрать другую кампанию</button>');
        handlers.campretry = () => loadCampaign(force);
        return;
      }
      if (!fresh()) return;
      presetsLoading = false;
      $('#s2').hidden = guided;
      info = result;
      drawPresets();
      drawRuleProfiles();
      loadLaunchChoices();
      drawCamp(); refresh();
    }

    // 3. creatives
    $('#l-files').onchange = async (e) => {
      const files = [...e.target.files];
      if (!files.length || launching) return;
      if (isBulka && (!L.account || !L.ads.length)) { toast('Сначала выберите кабинет','bad'); e.target.value=''; return; }
      if (isBulka && (files.length>20 || files.some(file=>file.size>25*1024*1024) || files.reduce((total,file)=>total+file.size,0)>50*1024*1024)) {
        toast('Можно выбрать до 20 файлов, до 25 МБ каждый и до 50 МБ вместе.','bad'); e.target.value=''; return;
      }
      const uploadScope = JSON.stringify([L.account,[...L.ads].sort()]);
      uploads++; refresh();
      const drop = $('#l-drop');
      drop.textContent = `Загружаю ${files.length}…`;
      const fd = new FormData();
      files.forEach((f) => fd.append('files', f, f.name));
      try {
        const r = await launchApi('/api/fb/media', { form: fd });
        if (!alive() || isBulka && uploadScope!==JSON.stringify([L.account,[...L.ads].sort()])) return;
        const files = new Map(L.creatives.map((f) => [pairCreativeId(f), f]));
        r.files.forEach((f) => files.set(pairCreativeId(f), {path: isBulka?f.id:f.path, id: f.id, name: f.name, size: f.size}));
        L.creatives = [...files.values()];
        hap('success');
      } catch (err) { if (alive()) { toast(err.message, 'bad'); hap('error'); } }
      finally { uploads--; }
      e.target.value = '';
      if (!alive()) return;
      drawCreo(); drawMode(); refresh();
    };
    function drawCreo() {
      $('#l-creo').innerHTML = L.creatives.map((f, i) => `<div class="file">
        <span class="stack"><b>${esc(f.name)}</b><span class="tiny muted">${f.size ? F.num(f.size / 1048576, 1) + ' МБ' : ''}</span></span>
        <button class="x" data-act="rmcreo" data-i="${i}" aria-label="Убрать ${esc(f.name)}">✕</button></div>`).join('');
      $('#l-drop').textContent = L.creatives.length ? 'Добавить ещё' : 'Добавить видео или картинки';
    }
    handlers.rmcreo = (ds) => { L.creatives.splice(+ds.i, 1); trimPairs(); drawCreo(); drawMode(); refresh(); };
    function drawMode() {
      const box = $('#l-mode');
      if (!L.ads.length || !L.creatives.length) { box.innerHTML = ''; return; }
      box.innerHTML = `<label class="stack small">Распределение по кабинетам<select class="inp" data-change="mode">${[
        ['spread', 'По очереди, с повтором по кругу'], ['each', 'Каждый креатив в каждый кабинет'], ['pairs', 'Пары вручную'],
      ].map(([v, label]) => `<option value="${v}" ${L.mode === v ? 'selected' : ''}>${label}</option>`).join('')}</select></label>
      ${L.mode === 'spread' && L.ads.length !== L.creatives.length ? `<span class="small muted">${L.ads.length > L.creatives.length ? 'Креативы' : 'Кабинеты'} повторятся по кругу. Чтобы выбрать соответствия, переключитесь на «Пары вручную».</span>` : ''}
      ${L.mode === 'pairs' ? `<div id="l-pairs" class="stack"></div><button class="btn line sm flow-start" id="l-pair-add" data-act="pairadd">Добавить пару</button>` : ''}`;
      if (L.mode === 'pairs') drawPairRows();
    }
    function drawPairRows() {
      $('#l-pairs').innerHTML = L.pairs.map((p, i) => `<div class="pair-editor">
        <label class="stack small">Кабинет ${i + 1}<select class="inp" data-change="pairedit" data-i="${i}" data-field="ad_account_id">
          ${L.ads.map((a) => `<option value="${esc(a)}" ${a === p.ad_account_id ? 'selected' : ''}>${esc(adName(a))}</option>`).join('')}</select></label>
        <label class="stack small">Креатив ${i + 1}<select class="inp" data-change="pairedit" data-i="${i}" data-field="creative_id">
          ${L.creatives.map((c) => `<option value="${esc(pairCreativeId(c))}" ${pairCreativeId(c) === p.creative_id ? 'selected' : ''}>${esc(c.name)}</option>`).join('')}</select></label>
        <button class="btn line sm" data-act="pairremove" data-i="${i}" aria-label="Убрать пару ${i + 1}">Убрать</button></div>`).join('');
      updatePairAdd();
    }
    const unusedPair = () => {
      const used = new Set(L.pairs.map((p) => JSON.stringify([p.ad_account_id, p.creative_id])));
      return pairsFor('each').find(([a, c]) => !used.has(JSON.stringify([a, pairCreativeId(c)])));
    };
    function updatePairAdd() { $('#l-pair-add').disabled = !unusedPair(); }
    handlers.mode = (v, input) => {
      if (v === 'pairs' && !L.pairs.length) L.pairs = pairsFor('spread').map(([a,c]) => ({ad_account_id:a, creative_id:pairCreativeId(c)}));
      L.mode = v; hap('light'); drawMode(); if (input) $('[data-change="mode"]').focus(); refresh();
    };
    handlers.pairedit = (v, input) => { L.pairs[+input.dataset.i][input.dataset.field] = v; updatePairAdd(); refresh(); };
    handlers.pairadd = () => {
      const next = unusedPair(); if (!next) return;
      L.pairs.push({ad_account_id:next[0],creative_id:pairCreativeId(next[1])}); drawPairRows(); refresh();
      $(`[data-i="${L.pairs.length - 1}"][data-field="ad_account_id"]`).focus();
    };
    handlers.pairremove = ({i}) => { L.pairs.splice(+i, 1); drawPairRows(); refresh(); $('#l-pair-add').focus(); };

    // 4. the plan and the button
    handlers.preset = (v) => { L.preset = v; L.presetCampaign = String(L.campaign); loadLaunchChoices(); refresh(); };
    handlers.ruleversion = (v) => {
      const p = ruleProfiles.find((p) => String(p.latest_version?.id) === String(v));
      if (v && (!p || p.launch_eligible !== true)) {
        ruleProfilesError = (p?.launch_errors || ['Выберите доступный пресет после проверки разрешений']).join('. ');
        drawRuleProfiles(); return;
      }
      L.ruleVersion = v; L.ruleCampaign = String(L.campaign); ruleProfilesError = ''; drawRuleProfiles(); refresh();
    };
    handlers.rulesmanage = () => {
      ruleLaunchContext={actor:providerKey(),session:launchSession,request:launchApi,route:isBulka?'launch/bulka'+(adapter.setup?'/'+encodeURIComponent(adapter.setup.id):''):'launch/fbtool'};
      go('rulepresets/launch');
    };
    handlers.rulesretry = () => { rulesKey = ''; loadLaunchChoices(); refresh(); };
    handlers.ruleadapt = async (_, button) => {
      const choice = selectedRuleOption(), alt = choice?.launch_alternative;
      if (adapting || !alt?.config || !alt.changes?.length) return;
      const context = () => JSON.stringify({campaign: String(L.campaign), account: String(L.account),
        ads: [...L.ads].map(String).sort(), ruleVersion: String(L.ruleVersion || '')});
      const expectedContext = context(), request = rulesRequest;
      const fresh = () => alive() && request === rulesRequest && expectedContext === context();
      adapting = true;
      if (button) button.disabled = true;
      try {
        if (!await confirmBox(`Сохранить отдельный пресет «${choice.name || 'Правила кампании'} · для запуска»? Изменения: ${alt.changes.join('; ')}. Текущие кампании и разрешения владельца сохранят свои настройки.`)) return;
        if (!fresh()) return;
        const r = await launchApi('/api/fb/rule-presets', {body: {name: `${choice.name || 'Правила кампании'} · для запуска`.slice(0,120), config: alt.config}});
        const version = r.preset?.latest_version;
        if (!version?.id) throw new Error('Пресет сохранён, но версия не получена. Откройте библиотеку правил и выберите его.');
        if (!fresh()) {
          toast('Отдельный пресет сохранён в библиотеке правил. Выберите его для нужного запуска.','good');
          return;
        }
        L.ruleVersion = String(version.id); L.ruleCampaign = String(L.campaign);
        toast('Отдельный пресет сохранён. Проверьте план запуска.','good');
        rulesKey = ''; loadLaunchChoices(); refresh();
      } catch (e) { if (fresh()) { ruleProfilesError = e.message; drawRuleProfiles(); toast(e.message,'bad'); } }
      finally { adapting = false; if (alive() && button) button.disabled = false; }
    };
    handlers.budget = (v) => {
      if (campaignBudgetDefault()) L.campaignDailyBudget = v;
      else { L.budget = v; if (isBulka) L.budgetCurrency = v ? budgetUnit() : ''; }
      refresh();
    };
    handlers.adsets = (v) => { L.adsets = Math.max(1, Math.min(10, +v || 3)); refresh(); };
    handlers.start = (ds) => { L.start = ds.v; $$('.chip[data-act=start]').forEach((c) => c.classList.toggle('on', c.dataset.v === ds.v)); refresh(); };
    handlers.cta = (v) => { L.cta = v; saveDraft(); };
    handlers.page = (v) => { L.page = pages.some((p) => String(p.id) === String(v)) ? String(v) : ''; if(isBulka)L.pageCleared=!v;saveDraft(); if(isBulka)refresh(); };
    if(isBulka) handlers.pixel = (v) => { L.pixel=pixels.some(p=>String(p.id)===String(v))?String(v):'';L.pixelCleared=!v;refresh(); };
    handlers.pagesretry = () => { pagesKey = ''; loadLaunchChoices(); };
    handlers.presetsretry = () => presetsLoading ? undefined : loadCampaign(true);
    handlers.buyer = (v) => { L.buyer = v.trim(); saveDraft(); clearTimeout(handlers.buyer._t); handlers.buyer._t = setTimeout(() => { if (alive() && L.campaign) { info = null; drawCamp(); refresh(); loadCampaign(); } }, 600); };

    function selectedPreset(id = L.preset || info?.preset?.id) {
      return campaignPresets().find((p) => String(p.id) === String(id));
    }
    function plannedPreset(plan) {
      const preset = selectedPreset(plan.preset || '');
      return plan.preset_name ? {...preset, name:plan.preset_name, version:plan.preset_version} : preset;
    }
    function draftBudget(preset) {
      const source = isBulka ? launchOptions : preset;
      const campaignDefault = campaignBudgetDefault();
      const currency = isBulka && !campaignDefault ? source?.currency : 'USD';
      if (!/^[A-Z]{3}$/.test(currency || '') || (isBulka && budgetIssue())) return '';
      const custom = campaignDefault ? L.campaignDailyBudget : L.budget;
      const automatic = campaignDefault && source.supports_campaign_daily_budget === true && !custom;
      if (campaignDefault && !automatic && !custom && (source.budget_object !== 'campaign' || source.budget_type !== 'daily')) return '';
      const first = amount(custom || (automatic ? campaignDefault.from : source?.budget_from), currency);
      if (!first) return '';
      const last = amount(custom || (automatic ? campaignDefault.to : source?.budget_to), currency) ?? first;
      const level = campaignDefault ? 'campaign' : source?.budget_object;
      const period = source?.budget_type === 'daily' ? ' в день' : source?.budget_type === 'lifetime' ? ' на весь срок' : '';
      const label = level === 'adset' ? 'Бюджет адсета' : level === 'campaign' ? 'Бюджет кампании' : 'Бюджет';
      const value = automatic ? `случайно от ${first} до ${last} на каждую кампанию` : first === last ? first : `от ${first} до ${last}`;
      return `<span class="small muted">${label}${period}</span><b class="small">${esc(value)}</b>`;
    }
    function refresh() {
      saveDraft();
      if (launching) { mainBtn.hide(); return; }
      const P = pairsFor(L.mode);
      const preset = selectedPreset();
      const okCamp = !!info;
      const budgetProblem = isBulka ? budgetIssue() : '';
      if (isBulka) $('#l-budget').setAttribute('aria-invalid', String(Boolean(budgetProblem)));
      $('#s1').classList.toggle('ok', L.ads.length > 0); $('#s1-sum').textContent = L.ads.length ? `выбрано: ${L.ads.length}` : '';
      $('#s2').classList.toggle('ok', okCamp); $('#s2-sum').textContent = okCamp ? 'выбрана' : '';
      const currentPreset = $('#l-preset-current');
      currentPreset.hidden = !okCamp;
      currentPreset.textContent = !okCamp ? '' : preset ? `Связка ${isBulka?'Булки':'FBTool'} · ${launchPresetLabel(preset)}` : 'Выберите связку в параметрах запуска';
      $('#s3').classList.toggle('ok', L.creatives.length > 0); $('#s3-sum').textContent = L.creatives.length ? `файлов: ${L.creatives.length}` : '';
      const why = adapter?.legacy ? 'Сначала проверьте ранее подготовленный план Булки' : launchSession.submitting ? 'Дождитесь проверки предыдущего запроса' : uploads ? 'Дождитесь загрузки креативов' : !adsReady ? 'Дождитесь проверки списка кабинетов' : !L.ads.length ? 'Выберите кабинет (шаг 1)' : !L.campaign ? 'Выберите кампанию Keitaro (шаг 2)' : !info ? 'Проверьте кампанию (шаг 2)'
        : needsAuthorization() ? 'Для запуска обновите авторизацию аккаунта в «Дополнительно».'
        : !L.creatives.length ? 'Добавьте креативы (шаг 3)'
        : !P.length ? 'Добавьте хотя бы одну пару (шаг 3)'
        : L.mode === 'pairs' && new Set(L.pairs.map((p) => JSON.stringify([p.ad_account_id, p.creative_id]))).size !== L.pairs.length ? 'Уберите повторяющиеся пары (шаг 3)'
        : rulesLoading ? 'Проверяю совместимость правил и разрешения…'
        : ruleOptions === null ? 'Не удалось проверить правила. Повторите проверку ниже.'
        : selectedRuleErrors().length ? 'Выберите доступный пресет правил или измените ограничения'
        : isBulka && pagesLoading ? 'Проверяем страницы и пиксели выбранных кабинетов'
        : isBulka && pagesError ? 'Не удалось проверить страницы и пиксели. Обновите список в «Дополнительно».'
        : isBulka && !pages.some(p=>String(p.id)===String(L.page)) ? 'Выберите доступную фан-страницу в «Дополнительно»'
        : isBulka && !pixels.some(p=>String(p.id)===String(L.pixel)) ? 'Выберите доступный пиксель в «Дополнительно»'
        : isBulka && L.start==='tonight' && launchOptions?.supports_midnight_start!==true ? 'Выберите доступное время начала адсетов в «Дополнительно»'
        : budgetProblem ? budgetProblem
        : !preset ? (guided?'Связка недоступна для выбранного кабинета. Выберите другой кабинет или связку.':isBulka?'Выберите связку Булки в «Дополнительно»':'Выберите связку FBTool в «Дополнительно»') : !st.write_enabled ? 'Запуск заблокирован режимом «только чтение»' : '';
      $('#s4').classList.toggle('ok', !why);
      if (why.startsWith('Выберите связку') || isBulka && (why.includes('«Дополнительно»') || guided && selectedRuleErrors().length)) $('#l-adv').open = true;
      $('#l-sum').innerHTML = `${info ? `<div class="kv">
        <span class="small muted">Связка ${isBulka?'Булки':'FBTool'}</span><b class="small">${preset ? esc(launchPresetLabel(preset)) : 'Выберите в параметрах'}${preset && !L.preset ? ' <span class="muted">· автоматически</span>' : ''}</b>
        ${preset ? draftBudget(preset) : ''}</div>` : ''}
        ${why ? '' : `<span class="small"><b>Кампаний по черновику: ${P.length}</b></span>
        <div class="kv"><span class="small muted">Схема</span><b class="small">1-${L.adsets}-1, без текстов</b>
          <span class="small muted">Правила</span><b class="small">${esc(ruleProfileLabel())}</b>
          <span class="small muted">Ссылка</span><b class="small ellipsis">${esc(info.link)} + пиксель кабинета</b>
          <span class="small muted">Метка баера</span><b class="small">${info.buyer ? esc(info.buyer) + (info.buyer_from === 'по группе кампании' ? ' · по группе' : '') : '<span class="warn-t">нет</span>'}</b>
          <span class="small muted">${isBulka?'Начало адсетов':'Старт'}</span><b class="small">${L.start === 'now' ? 'сразу' : '00:00 МСК (UTC+3)'}</b></div>
        <span class="tiny muted">Перед созданием кампаний покажем итоговый план, бюджет и время старта.</span>`}`;
      const btn = $('#l-go');
      btn.disabled = Boolean(adapter?.legacy) || launchSession.submitting || (launchSession.pending ? false : !!why);
      const remaining=isBulka && launchSession.pending?.phase==='confirm' && launchSession.pending.remainingPairs;
      const submitted=isBulka && launchSession.pending?.phase==='confirm' && launchSession.pending.snapshot?.delivery_intent==='start_v1';
      const previewReady = isBulka && bulka.hasRecoveredPreview(launchSession, spec());
      btn.textContent = submitted ? 'Открыть квитанцию запуска' : remaining ? 'Продолжить прежний запрос' : previewReady ? 'Открыть прежний предпросмотр' : launchSession.pending ? 'Проверить прежний запуск' : 'Проверить и запустить';
      $('#l-why').textContent = remaining ? `В подтверждённом плане осталось отправить пар: ${remaining}. ` : previewReady ? 'Предпросмотр готов. Проверьте сумму и подтвердите запуск.' : launchSession.pending ? 'Результат предыдущего запроса не подтверждён. Проверьте его перед новым запуском.' : why;
      if ((submitted || remaining || isBulka && launchSession.pending?.recoveryState) && launchSession.pending?.plan?.plan_id) {
        const link=document.createElement('a');link.textContent='Квитанция прежнего плана';link.href='#launchplan/bulka/'+encodeURIComponent(launchSession.pending.plan.plan_id);
        $('#l-why').append(link);
      }
      btn.hidden = mainBtn.primary(btn.textContent, doLaunch, !btn.disabled);
    }
    const spec = () => ({ account: L.account, ad_accounts: [...L.ads], campaign_id: +L.campaign, mode: L.mode === 'pairs' ? 'spread' : L.mode,
      ...(L.mode === 'pairs' ? {pairs: L.pairs.map((p) => ({...p}))} : {}),
      creatives: L.creatives.map((f) => ({ path: f.path, name: f.name, ...(f.id || L.mode === 'pairs' ? {id: pairCreativeId(f)} : {}) })), preset: isBulka ? L.preset || info?.preset?.id : L.preset, adsets: L.adsets,
       ...launchBudgetSpec(),
      page: L.page, call_to_action: L.cta, start: L.start, buyer: L.buyer,
      start_active: !isBulka, ...(isBulka?{delivery_intent:'start_v1'}:{}), ...(L.ruleVersion ? { rule_version_id: L.ruleVersion } : {}),
      ...(isBulka ? {pixel:L.pixel,expected_template_version:campaignPresets().find(p=>String(p.id)===String(L.preset || info?.preset?.id))?.version,
        ...(adapter.setup && adapter.setup.account===L.account && String(adapter.setup.keitaro_campaign_id)===String(L.campaign)
           && adapter.setup.preset_id===(L.preset || info?.preset?.id) && JSON.stringify([...adapter.setup.ad_accounts].sort())===JSON.stringify([...L.ads].sort()) ? {setup_id:adapter.setup.id} : {})} : {}) });
    handlers.go = () => doLaunch();
    handlers.launchretry = () => doLaunch();
    function setLaunchBusy(title = '', detail = '') {
      const btn = $('#l-go'), box = $('#l-status');
      if (btn && title) btn.textContent = title;
      if (box) {
        if (!title) {
          box.hidden = true;
          box.innerHTML = '';
        } else {
          box.hidden = false;
          box.innerHTML = `<div class="flow-status-row"><span class="dots" aria-hidden="true"><i></i><i></i><i></i></span><b>${esc(title)}</b></div>${detail ? `<span class="small">${esc(detail)}</span>` : ''}`;
          if (typeof box.scrollIntoView === 'function') box.scrollIntoView({ block: 'nearest' });
        }
      }
      if (title) mainBtn.busy(title);
    }
    async function doLaunch() {
      const btn = $('#l-go');
      if (!btn || btn.disabled || launchSession.submitting || launching || uploads) return;
      const restoreFocus = document.activeElement === btn;
      let snapshot = spec();
      $('#l-error').hidden = true;
      launchSession.submitting = launching = true; $('#l-form').disabled = true;
      btn.disabled = true;
      setLaunchBusy('Готовлю план запуска…', isBulka
        ? 'Проверяем кабинеты, связку и бюджет в Булке. Обычно это занимает 5-20 секунд.'
        : 'Проверяем кабинеты и параметры запуска.');
      let queued = false, actualAttempted = false;
      const openReceipt = id => { if (alive()) go('launchplan/bulka/'+encodeURIComponent(id)); };
      const openBatch = (batch, submitted, progress) => {
        if (!batch?.id && !progress?.plan_id) throw new Error('Сервер не вернул ход запуска');
        if (isBulka && submitted.delivery_intent==='start_v1' && progress?.plan_id) {
          queued=true;openReceipt(progress.plan_id);return;
        }
        queued = true; launchSession.pending = null;
        const unchanged = JSON.stringify(spec()) === JSON.stringify(submitted);
        if (unchanged) Object.assign(L, newLaunchDraft());
        saveDraft(unchanged);
        if (!alive()) return;
        hap('success');
        const prefix=isBulka?'bulka/':'';
        go(progress?.plan_id && Array.isArray(progress.chunks) ? `launchplan/${prefix}${encodeURIComponent(progress.plan_id)}` : `batch/${prefix}${encodeURIComponent(batch.id)}`);
      };
      const confirmLaunch = (plan, draft, review) => {
        setLaunchBusy('');
        const rules=plan.rule_policy ? `${plan.rule_policy.name} · v${plan.rule_policy.number}` : 'по умолчанию / не выбраны';
        const start=review?.start==='tonight' ? startTimeText(review.start_at) : draft.start==='now' ? 'сразу' : '00:00 МСК (UTC+3)';
        const dry=!isBulka && st.dry_run;
        const title=dry?'Проверка без запуска':review?`Запустить ${campWord(plan.pairs.length)}?`:`Создать ${campWord(plan.pairs.length)}?`;
        const summary={start, rules, warning: review ? 'Подтверждение создаст кампании и включит показы по указанному бюджету и расписанию.' : ''};
        return confirmBox(title, previewLaunch(plan,adName,plannedPreset(plan),summary), dry?'Проверить без запуска':'Подтвердить запуск');
      };
      try {
        if (isBulka) {
          if (needsAuthorization() && launchSession.pending) {
            const intent=launchSession.pending;
            setLaunchBusy('Проверяю состояние запуска…', 'Сверяем квитанцию в Булке.');
            const status=await launchApi('/api/fb/'+(intent.plan?.plan_id?'launch-plan/'+encodeURIComponent(intent.plan.plan_id):'launch-by-request/'+encodeURIComponent(intent.requestId)));
            if (alive() && status?.provider==='bulka' && status.request_id===intent.requestId && status.plan_id && (!intent.plan?.plan_id || status.plan_id===intent.plan.plan_id))
              go('launchplan/bulka/'+encodeURIComponent(status.plan_id));
            else if (alive()) throw new Error('Не удалось подтвердить квитанцию прежнего запроса.');
            return;
          }
          await bulka.reviewWizard({session:launchSession,request:launchApi,snapshot,alive,button:btn,onStage:setLaunchBusy,
            renderPlan:plan=>previewLaunch(plan,adName,plannedPreset(plan)),confirmStart:confirmLaunch,openReceipt,complete:openBatch});
          return;
        }
        let plan = null;
        if (launchSession.pending) {
          const previous = launchSession.pending;
          setLaunchBusy('Проверяю результат…', 'Сверяем статус предыдущего запуска.');
          const status = await launchApi(`/api/fb/launch-plan/${encodeURIComponent(previous.plan.plan_id)}`);
          if (status.batch) { openBatch(status.batch, previous.snapshot, status); return; }
          if (!alive()) return;
          if (!['prepared', 'expired'].includes(status.status)) throw new Error('Предыдущий запуск ещё обрабатывается. Проверьте результат через несколько секунд.');
          if (status.status === 'prepared' && JSON.stringify(snapshot) === JSON.stringify(previous.snapshot)) {
            snapshot = previous.snapshot; plan = previous.plan;
          } else { launchSession.pending = null; saveDraft(); }
        }
        const retry = !!plan;
        if (!plan) plan = await launchApi('/api/fb/launch', { body: { ...snapshot, preview: true } });
        if (!alive()) return;
        if (!plan?.plan_id) throw new Error('Сервер не выдал полный план запуска.');
        if (!retry) {
          if (!Array.isArray(plan.pairs) || !plan.pairs.length) throw new Error('В плане нет пар для запуска.');
          const errors = (plan.conflicts || []).filter((c) => c.severity === 'error');
          if (errors.length) { const error = new Error('План содержит ошибки'); error.conflicts = errors; throw error; }
          if (!await confirmLaunch(plan,snapshot)) return;
        }
        if (!alive()) return;
        setLaunchBusy('Ставлю кампании в очередь…', 'Передаём план в автозалив, не закрывайте экран.');
        launchSession.pending = { snapshot, plan: {plan_id: plan.plan_id} }; saveDraft(); actualAttempted = true;
        const res = await launchApi('/api/fb/launch', { body: { ...snapshot, preview: false, plan_id: plan.plan_id } });
        openBatch(res.batch, snapshot, res.progress);
      } catch (e) {
        if (actualAttempted && launchSession.pending) {
          // A lost HTTP response does not mean the queue was not created.
          try {
            const status = await launchApi(`/api/fb/launch-plan/${encodeURIComponent(launchSession.pending.plan.plan_id)}`);
            if (status.batch) { openBatch(status.batch, launchSession.pending.snapshot, status); return; }
            if (status.status === 'expired' || (status.status === 'prepared' && e.status >= 400 && e.status < 500)) launchSession.pending = null;
          } catch (ignored) { /* Keep the same plan for safe recovery on the next click. */ }
        }
        if (alive()) {
          const error = $('#l-error'); error.hidden = false;
          const access = /владел|разреш|удален|лимит/i.test(e.message);
          error.innerHTML = errorBanner(launchSession.pending ? 'Результат отправки пока не подтверждён' : 'Не удалось подготовить или отправить запуск', e, 'launchretry',
            access ? '<a class="rp-link" href="#rulelimits">Разрешения и лимиты</a><span class="small">Проверьте пресет и разрешения. Креативы остались в черновике.</span>' : '');
          if (DEV && !e.status && !e.code && /^[a-z ]+$/i.test(e.message)) toast(e.message, 'bad');
          hap('error');
        }
      }
      finally {
        launchSession.submitting = launching = false;
        if (alive() && !queued) {
          setLaunchBusy('');
          $('#l-form').disabled = false; refresh();
          // Disabling the form blurs its button before the sheet can remember it.
          if (restoreFocus && document.activeElement === document.body) btn.focus();
        }
        else if (!alive() && current.name === 'launch') render();
      }
    }

    drawCamp(); drawCreo(); drawMode(); refresh();
    if (L.campaign) loadCampaign();
    loadAds();
    if (isBulka && launchSession.pending?.phase === 'preview') {
      void bulka.recoverWizardPreview({session:launchSession, request:launchApi, alive, currentSnapshot:spec}).then(result => {
        if (!alive()) return;
        if (result === 'discarded') toast('Прежний предпросмотр закрыт. Параметры остались в черновике.');
        refresh();
      });
    }
    function campaignPresets() {
      return Array.isArray(info?.preset_options) ? info.preset_options : presets;
    }
    function drawPresets() {
      const el = $('#l-preset');
      const description = $('#l-preset-description');
      if (description) description.textContent = presetsLoading ? (isBulka?'Обновляю связки Булки…':'Обновляю связки FBTool…') : !info ? 'Выберите кампанию Keitaro.' : '';
      const retry = $('[data-act="presetsretry"]');
      if (retry) retry.disabled = !L.campaign || presetsLoading;
      const settings = $('#l-preset-settings');
      if (settings) settings.hidden = guided && Boolean(info) && !info.preset_error;
      if (el) el.disabled = !info || presetsLoading || guided;
      if (!info) { if (el) el.innerHTML = '<option value="">Подобрать по кампании</option>'; return; }
      const allowed = info && Array.isArray(info.preset_ids) ? new Set(info.preset_ids.map(String)) : null;
      const choices = campaignPresets().filter((p) => (isBulka || !p.objective || p.objective === 'OUTCOME_LEADS') && (!allowed || allowed.has(String(p.id))));
      if (!isBulka && L.preset && (L.presetCampaign !== String(L.campaign) || (allowed && !allowed.has(String(L.preset))))) L.preset = '';
      if (el) el.disabled = guided || presetsLoading || !choices.length;
      if (description && !presetsLoading) description.textContent = info.preset_error
        ? 'Не удалось загрузить связки: ' + info.preset_error + `. Нажмите «Обновить связки ${isBulka?'Булки':'FBTool'}».`
        : choices.length ? `Доступно связок: ${choices.length}. Список проверен для выбранной кампании.`
          : `В ${isBulka?'Булке':'FBTool'} нет подходящей связки для ${info.geo?.codes?.join(', ') || 'этого гео'} и баера. Создайте связку этой кампании в ${isBulka?'Булке':'FBTool'} и нажмите «Обновить связки ${isBulka?'Булки':'FBTool'}».`;
      const automatic = launchPresetLabel(choices.find((p) => String(p.id) === String(info.preset?.id)));
      if (el) el.innerHTML = `<option value="">${automatic ? esc(automatic) + ' (автоматически)' : 'Выберите связку'}</option>` + (isBulka && L.preset && !choices.some(p=>String(p.id)===String(L.preset)) ? `<option value="${esc(L.preset)}" selected disabled>Связка недоступна</option>` : '') + choices
        .map((p) => `<option value="${esc(p.id)}" ${String(p.id) === String(L.preset) ? 'selected' : ''}>${esc(launchPresetLabel(p))}</option>`).join('');
    }
    function ruleProfileLabel() {
      const manual = ruleProfiles.find((p) => String(p.latest_version?.id) === String(L.ruleVersion));
      const chosen = info && (info.rule_default || info.rule_preset);
      return manual ? `${manual.name} · v${manual.latest_version.number}` : chosen && chosen.name ? `${chosen.name} · v${chosen.number || chosen.version_number || '?'}` : 'По умолчанию для кампании';
    }
    function selectedRuleErrors() {
      if (ruleOptions === null && !rulesLoading && info && L.ads.length) return [ruleProfilesError || 'Проверка правил ещё не завершена'];
      if (L.ruleVersion) {
        const p = ruleProfiles.find((p) => String(p.latest_version?.id) === String(L.ruleVersion));
        if (!p || p.launch_eligible !== true) return p?.launch_errors?.length ? p.launch_errors : ['Выбранный пресет пока не прошёл проверку разрешений'];
      } else if (ruleOptions?.default_eligible === false || ruleOptions?.rule_default?.launch_eligible === false) {
        return ruleOptions.default_errors || ruleOptions.rule_default.launch_errors || ['Правила по умолчанию недоступны для этого запуска'];
      }
      return [];
    }
    function selectedRuleOption() {
      return L.ruleVersion ? ruleProfiles.find((p) => String(p.latest_version?.id) === String(L.ruleVersion)) : ruleOptions?.rule_default;
    }
    function drawRuleProfiles() {
      const el = $('#l-rule-version'); if (!el) return;
      if (L.ruleVersion && L.ruleCampaign !== String(L.campaign)) L.ruleVersion = '';
      const options = [...new Map(ruleProfiles.filter(p=>!p.archived_at&&p.latest_version)
        .map(p=>[String(p.latest_version.id),p])).values()];
      el.disabled = !info || rulesLoading || ruleOptions === null;
      el.innerHTML = `<option value="">${esc(L.ruleVersion || !ruleOptions?.rule_default?.name ? 'Правила по умолчанию для кампании' : 'По умолчанию: '+ruleProfileLabel())}</option>` + options.map((p) => `<option value="${esc(p.latest_version.id)}" ${String(p.latest_version.id) === String(L.ruleVersion) ? 'selected' : ''} ${p.launch_eligible === true ? '' : 'disabled'}>${esc(p.name)} · v${esc(p.latest_version.number)}${p.launch_eligible === false ? ' · недоступен' : ''}</option>`).join('');
      const desc = $('#l-rule-description');
      const selected = ruleProfiles.find((p) => String(p.latest_version?.id) === String(L.ruleVersion));
      const cfg = selected?.latest_version?.config || ruleOptions?.rule_default?.config || info?.rule_default?.config;
      const t = cfg?.thresholds || {}, errors = selectedRuleErrors();
      if (desc) desc.innerHTML = errors.length || ruleProfilesError
        ? `<span class="bad-t">${esc(errors.length ? errors.join('. ') : ruleProfilesError)}</span>${ruleOptions === null ? '<br><button type="button" class="btn line sm" data-act="rulesretry">Повторить проверку правил</button>' : '<br>Выберите другой пресет или измените правила в библиотеке. <a class="rp-link" href="#rulelimits">Разрешения и лимиты →</a>'}${selectedRuleOption()?.launch_alternative?.changes?.length ? `<div class="rp-notice warn"><b>Можно сохранить отдельный разрешённый пресет:</b><ul>${selectedRuleOption().launch_alternative.changes.map((s) => `<li>${esc(s)}</li>`).join('')}</ul><button type="button" class="btn line sm" data-act="ruleadapt">Сохранить отдельный разрешённый пресет</button><p>Сначала покажем подтверждение. Исходные правила и текущие кампании сохранятся.</p></div>` : ''}`
        : rulesLoading ? 'Проверяю правила для выбранной кампании и кабинетов…'
        : `${t.max_cpl !== undefined ? `Предельная стоимость результата: ${esc(t.max_cpl)} ${esc(cfg.context?.currency || '')}. ` : ''}${t.profit_hold_enabled ? `Пауза на ${esc(t.profit_hold_hours)} ч при ROI ≤ 0 после ${esc(t.profit_hold_min_leads)} лидов. ` : ''}Правила будут назначены только новым кампаниям этого запуска.`;
    }
    function campaignBudgetDefault() {
      const defaults = isBulka ? launchOptions?.campaign_budget_default : null;
      return defaults?.currency === 'USD' ? defaults : null;
    }
    function launchBudgetSpec() {
      if (campaignBudgetDefault()) {
        return L.campaignDailyBudget ? {campaign_daily_budget:String(L.campaignDailyBudget)} : {};
      }
      return {
        budget: L.budget ? (isBulka && L.budgetCurrency ? String(L.budget) : +L.budget) : null,
        ...(isBulka && L.budget && L.budgetCurrency ? {budget_currency:L.budgetCurrency} : {}),
      };
    }
    function usdCents(value) {
      const parts = /^(\d{1,2})(?:\.(\d{1,2}))?$/.exec(String(value));
      return parts ? Number(parts[1]) * 100 + Number((parts[2] || '').padEnd(2, '0')) : null;
    }
    function budgetUnit() {
      return launchOptions?.supports_adset_daily_budget===true && launchOptions.budget_type==='daily' && launchOptions.budget_object==='adset'
        && /^[A-Z]{3}$/.test(launchOptions.currency || '') && launchOptions.account_currency===launchOptions.currency
        && [1,100].includes(launchOptions.budget_minor_offset) ? launchOptions.currency : '';
    }
    function budgetIssue() {
      const campaignDefault = campaignBudgetDefault();
      if (campaignDefault) {
        if (!L.campaignDailyBudget) return '';
        if (launchOptions.supports_campaign_daily_budget !== true)
          return 'Эта связка не поддерживает разовый бюджет кампании. Очистите поле в «Дополнительно».';
        const cents = usdCents(L.campaignDailyBudget);
        if (cents === null || cents < usdCents(campaignDefault.from) || cents > usdCents(campaignDefault.to))
          return `Укажите в «Дополнительно» дневной бюджет кампании от ${amount(campaignDefault.from,'USD')} до ${amount(campaignDefault.to,'USD')} с точностью до цента.`;
        if (!Number.isInteger(L.adsets) || cents % L.adsets !== 0)
          return 'Укажите в «Дополнительно» сумму, которую можно поровну разделить между адсетами с точностью до цента.';
        return '';
      }
      if (!L.budget) return '';
      const currency=budgetUnit();
      if (!currency || L.budgetCurrency && L.budgetCurrency!==currency || !L.budgetCurrency && currency!=='USD')
        return 'Разовый бюджет не подтверждён для этой валюты. Очистите поле или задайте сумму заново в «Дополнительно».';
      const text=String(L.budget), parts=/^[0-9]{1,9}(?:\.([0-9]{1,6}))?$/.exec(text);
      if (!parts || !(Number(text)>0 && Number(text)<=100000000) || (parts[1]||'').replace(/0+$/,'').length>(launchOptions.budget_minor_offset===1?0:2))
        return 'Укажите положительный бюджет в минимальных единицах валюты кабинета в «Дополнительно».';
      return '';
    }
    function updateLaunchOptions() {
      const nightly=$('[data-act="start"][data-v="tonight"]'), currency=budgetUnit(), input=$('#l-budget');
      if (nightly) {
        nightly.disabled=launchOptions?.supports_midnight_start!==true;
        nightly.title=nightly.disabled?'Булка не подтвердила начало адсета в 00:00 МСК для этой связки и кабинета.':'После подтверждения начало показов запланировано на ближайшую полночь Москвы.';
      }
      const campaignDefault=campaignBudgetDefault();
      const manualCampaign=launchOptions?.supports_campaign_daily_budget===true;
      const label=$('label[for="l-budget"]'), help=$('#l-budget-help');
      help.hidden=!campaignDefault;
      if (campaignDefault) {
        label.textContent='Дневной бюджет кампании, $';
        input.value=L.campaignDailyBudget;
        input.disabled=!manualCampaign && !L.campaignDailyBudget;
        input.min=campaignDefault.from;input.max=campaignDefault.to;input.step='0.01';
        input.placeholder=manualCampaign?'Автоматически':'Из связки';
        input.title='';
        help.textContent=manualCampaign
          ? `Оставьте пустым, чтобы выбрать случайную сумму от ${amount(campaignDefault.from,'USD')} до ${amount(campaignDefault.to,'USD')} на каждую кампанию.`
          : 'Бюджет задаёт связка. Сумма появится в предпросмотре.';
      } else {
        label.textContent=currency?'Бюджет адсета, '+currency:launchOptions?'Бюджет адсета':'Бюджет';
        input.value=launchOptions ? L.budget : '';
        input.disabled=!launchOptions || !currency && !L.budget;
        input.step=launchOptions?.budget_minor_offset===1?'1':'0.01';input.min=input.step;input.max='100000000';
        input.placeholder=currency && launchOptions.budget_from!=null ? 'из связки: '+[launchOptions.budget_from,launchOptions.budget_to].filter((v,i,a)=>v!=null && (!i||String(v)!==String(a[0]))).join('–')+' '+currency : 'из связки';
        input.title=currency?'Разовая сумма только для этого запуска.':'Оставьте бюджет из связки.';
      }
    }
    function drawPages() {
      const el = $('#l-page'); if (!el) return;
      el.disabled = pagesLoading || !pages.length;
      el.innerHTML = `<option value="">${isBulka?'Выберите страницу':'Автоматически, выберет FBTool'}</option>` + pages.map((p,i) => `<option value="${esc(p.id)}" ${String(p.id) === String(L.page) ? 'selected' : ''}>${esc(isBulka && String(p.name)===String(p.id) ? 'Страница '+(i+1) : p.name || 'Страница без названия')}</option>`).join('');
      if (isBulka) {
        updateLaunchOptions();
        const select=$('#l-pixel');
        select.disabled=pagesLoading || !pixels.length;
        select.innerHTML='<option value="">Выберите пиксель</option>'+pixels.map((p,i)=>`<option value="${esc(p.id)}" ${String(p.id)===String(L.pixel)?'selected':''}>${esc(p.name && String(p.name)!==String(p.id) ? p.name : 'Пиксель кабинета '+(i+1))}</option>`).join('');
        $$('[data-cab-row]', $('#l-ads')).forEach(row=>{const account=adRows.find(a=>a.id===row.dataset.cabRow);if(account)$('[data-cab-hint]',row).textContent=cabinetHint(account);});
      }
      const bundle = L.preset || info?.preset?.id;
      const diagnostics = $('#l-page-diagnostics');
      diagnostics.hidden = isBulka || !pagesError && !pagesMissing.length;
      diagnostics.innerHTML = isBulka ? '' : technical(pagesError?.message, pagesError?.code, pagesMissing);
      if (isBulka) {
        if (needsAuthorization()) {
          for (const [select,id,label] of [[el,L.page,'Сохранённая страница'],[$('#l-pixel'),L.pixel,'Сохранённый пиксель']]) {
            if (id && ![...select.options].some(option=>option.value===id)) {
              const saved=new Option(label,id,true,true);saved.disabled=true;select.add(saved);
            }
          }
          const uiBase = (ME?.bulka_ui_url || '').replace(/\/+$/, '');
          const description=$('#l-page-description');
          if (uiBase) {
            const link=document.createElement('a');
            link.href=uiBase+'/#connections';link.target='_blank';link.rel='noopener noreferrer';link.textContent='«Аккаунты»';
            description.replaceChildren('Нужен повторный вход в Meta. Откройте в Булке ',link,', выберите «'+accName(L.account)+'» и обновите авторизацию.');
          } else {
            description.textContent = 'Нужен повторный вход в Meta. Откройте подключённый профиль «'+accName(L.account)+'» в панели Булки и обновите авторизацию.';
          }
          return;
        }
        $('#l-page-description').textContent = pagesLoading?'Загружаем страницы и пиксели Булки…':pagesError?'Не удалось получить страницы и пиксели. Обновите список.':!L.ads.length||!bundle?'Выберите кабинет и связку.':!pages.length?'Нет страницы, доступной всем выбранным кабинетам.':!pixels.length?'Булка не подтвердила общий пиксель выбранных кабинетов.':`Доступно страниц: ${pages.length}. Пикселей: ${pixels.length}.`;
        return;
      }
      $('#l-page-description').textContent = pagesLoading ? 'Загружаю страницы из FBTool…'
        : info && !bundle ? 'Сначала выберите связку FBTool. Если её нет в списке, нажмите «Обновить связки FBTool».'
        : pagesMissing.length ? `FBTool не предложил страницы для части выбранных кабинетов (${pagesMissing.length}). Проверьте доступ к страницам в FBTool.`
        : pagesError ? 'Не удалось загрузить страницы. Нажмите «Обновить список страниц».'
        : (pages.length ? `Доступно страниц: ${pages.length}. При нескольких кабинетах показаны только общие страницы.`
          : !L.ads.length || !info ? 'Выберите кабинет и связку, чтобы увидеть доступные страницы.' : 'FBTool не вернул общих страниц для выбранных кабинетов. При автоматическом выборе страницу проверит FBTool.');
    }
    function loadLaunchChoices() {
      const ready = !!info && !!L.account && !!L.ads.length;
      const params = new URLSearchParams({account: L.account, ad_accounts: [...L.ads].sort().join(',')});
      const ruleKey = ready ? `${params}&campaign_id=${encodeURIComponent(L.campaign)}` : '';
      if (ruleKey !== rulesKey) {
        rulesKey = ruleKey; const request = ++rulesRequest;
        ruleOptions = null; ruleProfiles = []; ruleProfilesError = ''; rulesLoading = !!ruleKey;
        drawRuleProfiles();
        if (ruleKey) launchApi('/api/fb/launch-rule-options?' + ruleKey).then((r) => {
          if (!alive() || request !== rulesRequest || ruleKey !== rulesKey) return;
          ruleOptions = r; ruleProfiles = r.presets || []; rulesLoading = false; drawRuleProfiles(); refresh();
        }).catch((e) => {
          if (!alive() || request !== rulesRequest || ruleKey !== rulesKey) return;
          rulesLoading = false; ruleProfilesError = 'Не удалось проверить библиотеку правил: ' + e.message; drawRuleProfiles(); refresh();
        });
      }
      const candidate = L.preset || info?.preset?.id || '';
      const bundle = isBulka && !campaignPresets().some(p=>String(p.id)===String(candidate)) ? '' : candidate;
      const pageKey = ready && bundle ? `${params}&preset=${encodeURIComponent(bundle)}` : '';
      if (pageKey !== pagesKey) {
        const changed = !!pagesKey;
        pagesKey = pageKey; const request = ++pagesRequest;
        pages = []; pixels = []; launchOptions=null; pagesError = ''; pagesMissing = []; pagesLoading = !!pageKey;
        if (changed && !isBulka) L.page = '';
        drawPages();
        const cachedOnly = needsAuthorization();
        if (pageKey) launchApi('/api/fb/pages?' + pageKey + (cachedOnly?'&cached_only=true':'')).then((r) => {
          if (!alive() || request !== pagesRequest || pageKey !== pagesKey) return;
          pages = r.pages || []; pixels = Array.isArray(r.pixels)?r.pixels:[]; launchOptions=r; pagesLoading = false;
          rememberAuthorization(L.account, r.authorization_health);
          if (cachedOnly && !needsAuthorization() && !pixels.length) {
            pagesKey = ''; loadLaunchChoices(); return;
          }
          pagesMissing = L.ads.filter((ad) => Array.isArray(r.by_ad_account?.[ad]) && !r.by_ad_account[ad].length);
          if (!isBulka && !pages.some((p) => String(p.id) === String(L.page))) L.page = '';
          if (isBulka && !L.page && !L.pageCleared && pages.length===1) L.page=String(pages[0].id);
          if (isBulka && !L.pixel && !L.pixelCleared && pixels.length===1) L.pixel=String(pixels[0].id);
          saveDraft(); drawPages(); if(isBulka)refresh();
        }).catch((e) => {
          if (!alive() || request !== pagesRequest || pageKey !== pagesKey) return;
          pagesLoading = false; if(!isBulka)L.page = ''; pagesError = e; drawPages(); if(isBulka)refresh();
        });
      }
      drawPages();
    }
    launchApi('/api/fb/presets').then((r) => {
      if (!alive()) return;
      presets = r.presets || [];
      drawPresets();
      refresh();
    }).catch(() => {});
  };

  const verificationText = (b) => b.requires_verification || (b.jobs || []).filter((j) => j.stage_status === 'requires_verification').length;
  function progressView(progress) {
    const chunks = progress.chunks || [progress];
    const verification = progress.requires_verification || chunks.reduce((total, b) => total + verificationText(b), 0);
    const paid=paidLaunchState(progress);
    const [title, tone] = paid?[paid.label,paid.tone]:BATCH_ST[verification && progress.status === 'done' ? 'requires_verification' : progress.status] || ['Статус неизвестен', 'gray'];
    const counts = progress.stage_counts || progress.batch?.stage_counts || {};
    return `<section class="card flow-panel" aria-label="Итог запуска"><div class="flow-bar"><b>Кампаний: ${esc(progress.total_campaigns ?? progress.total ?? 0)}</b>
      ${paid?'':`<span class="pill ${tone} flow-pill">${title}</span>`}<span>${esc(chunkText(progress.chunk_count, progress.chunk_size))}</span></div>
      ${progress.created_campaigns>0?'<p class="small">Создано по квитанциям Булки: '+esc(progress.created_campaigns)+'</p>':''}
      <div class="flow-bar">${Object.entries(JOB_ST).filter(([k]) => counts[k] > 0).map(([k,[label,cls]]) => `<span class="pill ${cls} flow-pill">${label}: ${counts[k]}</span>`).join('')}</div>
      ${verification ? `<div class="banner">Требуется ручная проверка: ${verification}. Не запускайте эти кампании повторно, пока не сверите результат.</div>` : ''}
      ${!paid && progress.status === 'failed' && !verification && chunks.every((b) => (b.jobs || []).every((j) => !j.campaign_ids?.length)) ? '<p>Кампании не запущены по данным отчёта.</p>' : ''}
      ${chunks.some((b) => (b.jobs || []).some((j) => j.error_code === 'meta_auth_required')) ? '<div class="banner">Meta ждёт подтверждения входа в Ads Manager. Неудачные задания повторно автоматически не отправятся.</div>' : ''}</section>
      ${chunks.length ? chunks.map((b, i) => {
        const [label, cls] = paid && b.status==='done' && !verificationText(b)?['Привязано','gray']:BATCH_ST[verificationText(b) ? 'requires_verification' : b.status] || ['Статус неизвестен', 'gray'];
        const createdInChunk = paid ? ((b.jobs || []).filter((j) => j.creation_status === 'created' || j.campaign_id || j.created_campaign_id).length || (chunks.length === 1 ? (progress.created_campaigns || 0) : 0)) : 0;
        const chunkCountLabel = paid && !(b.done > 0) && createdInChunk > 0 ? `Создано: ${createdInChunk} из ${b.total ?? 0}` : `Привязано: ${b.done ?? 0} из ${b.total ?? 0}`;
        return `<section class="card flow-panel" aria-label="Порция ${i + 1}"><div class="flow-bar"><b>Порция ${i + 1}</b><span class="pill ${cls} flow-pill">${label}</span>
        <span class="small">${chunkCountLabel}</span></div><div class="jobs">${(b.jobs || []).map((j, n) => {
          const stage = j.stage_status || ({uploading:'submitted', interrupted:'failed', done:'requires_verification'}[j.status] || j.status);
          const [status, color] = JOB_ST[stage] || ['Статус неизвестен', 'gray'];
          return `<div class="job ${stage === 'attached' ? 'done' : stage === 'failed' ? 'failed' : ''}"><div class="flow-bar">
            <b class="small">${esc(j.slot_index ?? j.n ?? n + 1)}. ${esc(j.creative || j.creative_name || 'Креатив без названия')}</b><span class="pill ${color} flow-pill">${status}</span></div>
            ${j.ad_account_name && `<span class="small muted">${esc(adTitle(j.ad_account_name, j.ad_account))}</span>` || ''}
            ${pairDelivery(j,progress)}
            ${stage === 'requires_verification' ? '<span class="small warn-t">Сверьте кампанию и её привязку перед повторным запуском.</span>' : ''}
            ${technical(j.verification_reason, j.note, j.error, j.error_code, j.log, j.job_key, j.ad_account, j.upload_id, (j.campaign_ids || []).join(', '))}</div>`;
        }).join('')}</div></section>`;
      }).join('') : empty('Очередь пока пуста', 'Проверьте статус плана перед повторным запуском.')}`;
  }
  function progressScreen(byPlan) {
    return async (id, mount, alive) => {
      setTitle('Ход запуска');
      const inBulka=id.startsWith('bulka/'), planId=inBulka?id.slice(6):id;
      const endpoint = () => `/api/fb/${inBulka?'bulka/wizard/':''}${byPlan ? 'launch-plan' : 'batch'}/${encodeURIComponent(planId)}`;
      const progress = payload => {
        const receipt=payload.parent || payload;
        if (inBulka && byPlan && (receipt.provider!=='bulka' || receipt.plan_id!==planId)) throw new Error('Квитанция не соответствует открытому плану Булки.');
        return receipt;
      };
      const announcement = (item) => {
        const paid = inBulka ? paidLaunchState(item) : null;
        if (paid) {
          const created = item.created_campaigns ?? 0, total = item.total_campaigns ?? item.total ?? 0;
          return created > 0 && total > 0 ? `${paid.label}. Создано кампаний: ${created} из ${total}.` : `${paid.label}. Кампаний в плане: ${total}.`;
        }
        return `Привязано: ${item.stage_counts?.attached ?? item.done ?? 0}. Требуют проверки: ${item.requires_verification ?? 0}.`;
      };
      const pending = item => {
        const paid=inBulka?paidLaunchState(item):null;
        return paid?Boolean(paid.poll):['queued','running'].includes(item.status);
      };
      let state = progress(await api(endpoint()));
      const paidReceipt=inBulka && paidLaunchState(state);
      if (!mount(`<span class="small muted" id="progress-status" role="status">${esc(announcement(state))}</span>
        ${paidReceipt?'<div class="card flow-panel" id="bulka-delivery" aria-live="polite"></div>':''}
        <div class="stack" id="progress-view">${progressView(state)}</div><div id="progress-error" hidden></div>
        ${inBulka&&!paidReceipt?'<div class="stack" id="bulka-delivery" aria-live="polite"></div>':''}
        <div class="btns"><a class="btn line" href="#autopilot${inBulka?'/bulka':''}">Кампании</a><a class="btn line" href="#launch${inBulka?'/bulka':''}" data-act="newlaunch">Новый запуск</a></div>`)) return;
      handlers.newlaunch = () => {
        if (inBulka) bulka?.settleWizard?.(state, {newLaunch: true});
      };
      function delivery() {
        if (!inBulka) return;
        const target=$('#bulka-delivery'), confirmed=state.status==='done';
        const paid=paidLaunchState(state);
        bulka?.settleWizard?.(state);
        if (paid) {
          target.innerHTML=`<div class="flow-bar"><span class="pill ${paid.tone} flow-pill">${esc(paid.label)}</span>${paid.poll ? '<span class="flow-live small muted"><span class="dots" aria-hidden="true"><i></i><i></i><i></i></span>Обновляется автоматически</span>' : ''}</div>`;
          if (paid.detail) {
            const detail=document.createElement('p');detail.className='flow-verdict';detail.textContent=paid.detail;target.append(detail);
          }
          const review=state.launch_review, budget=reviewedBudget(review);
          if (state.confirmed===true && budget) {
            const terms=document.createElement('span');
            terms.className='small muted';
            const start=review.start==='now'?'сразу':review.start==='tonight' && review.start_at?startTimeText(review.start_at):null;
            const label=state.launch_state==='blocked'?'Дневной бюджет исходного запуска':'Дневной бюджет';
            terms.textContent=label+': '+budget+(start?' · Старт: '+start:'');
            target.append(terms);
          }
          if (paid.recheck) target.insertAdjacentHTML('beforeend','<button type="button" class="btn line" data-act="progressretry">Проверить состояние</button>');
          if (state.can_review_remaining_activation === true) {
            target.insertAdjacentHTML('beforeend','<button type="button" class="btn" data-act="bulkaactivateleft">Включить оставшиеся кампании</button>');
          }
          return;
        }
        target.textContent=state.delivery_status==='ACTIVE'?'Булка подтвердила включение показов.':state.delivery_status==='PAUSED'?
          (confirmed?'Кампании созданы на паузе.':'План предусматривает создание на паузе.'):'Состояние показов ещё не подтверждено.';
        const timing=scheduledAdsets(state);if(timing)target.append(document.createTextNode(' '+timing));
        if (state.can_resume===true) {
          if (bulka.resumeIntent(state)) target.insertAdjacentHTML('beforeend',`<span>Осталось отправить пар: ${esc(state.remaining_pairs)}.</span><button type="button" class="btn" data-act="bulkaresume">Продолжить прежний запрос</button>`);
          else target.insertAdjacentHTML('beforeend','<span>Параметры прежнего запроса не подтверждены квитанцией.</span>');
          return;
        }
        if (state.can_activate!==true || !confirmed || state.delivery_status!=='PAUSED') return;
        target.insertAdjacentHTML('beforeend','<button type="button" class="btn" data-act="bulkaactivate">Включить показы</button>');
      }
      if (inBulka) {
        handlers.bulkaactivateleft = async (_, button) => {
          if (state.can_review_remaining_activation !== true || button.disabled) return;
          button.disabled = true;
          const path = '/api/fb/bulka/wizard/launch-plan/' + encodeURIComponent(planId);
          try {
            const review = await api(path + '/activation-review', {method:'POST'});
            if (!alive()) return;
            const budget = reviewedBudget({...review, version:1});
            if (review?.plan_id !== planId || !/^[a-f0-9]{64}$/.test(review.review_hash || '') ||
                typeof review.expires_at !== 'number' || review.expires_at <= Date.now()/1000 ||
                !budget || !Array.isArray(review.campaigns) || !review.campaigns.length ||
                review.campaigns.some(c => !/^\d{5,30}$/.test(c?.campaign_id || '') ||
                  typeof c.creative_name !== 'string' || !reviewedBudget({version:1, amount:c.daily_budget, currency:review.currency}))) {
              throw new Error('Булка не подтвердила состав и бюджет оставшихся кампаний.');
            }
            const items = review.campaigns.map(c => `<li>${esc(c.creative_name)} · ${esc(c.campaign_id)} · ${esc(reviewedBudget({version:1, amount:c.daily_budget, currency:review.currency}))}</li>`).join('');
            const details = `<ul class="preview-list">${items}</ul><b>Дневной бюджет этих кампаний ${esc(budget)}</b>`;
            if (!await confirmBox('Включить показы оставшихся кампаний сразу?', details, 'Включить показы') || !alive()) return;
            if (review.expires_at <= Date.now()/1000) throw new Error('Срок проверки истёк. Откройте подтверждение заново.');
            await api(path + '/activate-remaining', {body:{confirm:true, review_hash:review.review_hash, ...(review.start_at ? {start_at:review.start_at} : {})}});
            if (alive()) render();
          } catch (error) {
            if (alive()) {
              const notice = $('#progress-error');
              notice.hidden = false;
              notice.innerHTML = errorBanner('Проверьте состояние оставшихся кампаний',error,'progressretry');
            }
          } finally {
            if (alive() && button.isConnected) button.disabled = false;
          }
        };
        handlers.bulkaresume=async(_,button)=>{
          button.disabled=true;
          try {
            const result=await bulka.continueWizard(state,null,alive);
            if (alive() && result) {bulka.settleWizard(result);render();}
          } catch(error) {
            if (alive()) {const notice=$('#progress-error');notice.hidden=false;notice.innerHTML=errorBanner('Не удалось продолжить прежний запрос',error,'progressretry');}
          } finally { if (alive() && button.isConnected) button.disabled=false; }
        };
        handlers.bulkaactivate=async(_,button)=>{
          if (paidLaunchState(state) || state.can_activate!==true || !await confirmBox('Включить показы созданных кампаний? После включения возможен расход бюджета.', '', 'Включить показы') || !alive()) return;
          button.disabled=true;
          try { await api('/api/fb/bulka/wizard/launch-plan/'+encodeURIComponent(planId)+'/activate',{body:{confirm:true}}); }
          catch(error) { if (alive()) {const notice=$('#progress-error');notice.hidden=false;notice.innerHTML=errorBanner('Проверьте состояние включения показов',error,'progressretry');}return; }
          if (alive()) render();
        };
        delivery();
      }
      setTitle('Ход запуска', state.batch?.campaign_name || state.campaign_name || '');
      handlers.progressretry = render;
      let failures = 0, attempts = 0, lastHtml = progressView(state);
      while (pending(state) && attempts++ < 240 && failures < 3) {
        await new Promise((r) => setTimeout(r, 5000 * 2 ** failures));
        if (!alive()) return;
        try {
          state = progress(await api(endpoint()));
          if (!alive()) return;
          delivery();
          failures = 0; $('#progress-error').hidden = true;
          const status = $('#progress-status'), text = announcement(state);
          if (status.textContent !== text) status.textContent = text;
          const nextHtml = progressView(state), container = $('#progress-view');
          if (nextHtml !== lastHtml) {
            const details = $$('details', container), focused = details.findIndex((d) => d.contains(document.activeElement));
            const open = details.map((d) => d.open);
            container.innerHTML = lastHtml = nextHtml;
            $$('details', container).forEach((d, i) => { d.open = !!open[i]; if (i === focused) $('summary', d).focus({preventScroll:true}); });
          }
        } catch (e) {
          if (!alive()) return;
          failures++;
          $('#progress-error').hidden = false;
          $('#progress-error').innerHTML = errorBanner('Не удалось обновить ход запуска', e, 'progressretry');
        }
      }
      if (alive() && attempts > 240 && pending(state)) {
        $('#progress-error').hidden = false;
        $('#progress-error').innerHTML = errorBanner('Автообновление остановлено. Запуск может ещё идти.', null, 'progressretry');
      }
    };
  }
  SCREENS.batch = progressScreen(false);
  SCREENS.launchplan = progressScreen(true);

  // ---------- Автопилот: кампании и адсеты с цифрами, вопросы, копии, журнал
  const STAGE = { new: ['новый', 'gray'], hooked: ['зацепился', 'good'], wait_approve: ['ждёт апрув', 'warn'],
    wait_copies: ['пауза после копий', 'warn'], wait_profit: ['ждёт положительный ROI', 'warn'], to_delete: ['к удалению', 'bad'], deleted: ['удалён', 'gray'],
    stopped: ['остановлен', 'gray'], day_paused: ['пауза до 00:00', 'warn'] };
  const EVENT = { check: 'проверка', proposal: 'вопрос', auto: 'сам', answer: 'ответ', expired: 'без ответа', midnight: '00:00',
    deletion: '03:00 удаление', deletion_cancelled: 'удаление отменено', copies: '14:00 копии', copy_started: 'копия запущена',
    copy_verdict: 'итог копии', managed: 'взята', unmanaged: 'снята', manual: 'вручную',
    duplication_on: 'копии вкл', duplication_off: 'копии выкл', job_error: 'ошибка задания' };
  const running = (s) => String(s || '').toUpperCase() === 'ACTIVE';
  const adsetStatus = (s) => ({ ACTIVE: 'адсет включён', PAUSED: 'адсет на паузе', CAMPAIGN_PAUSED: 'кампания на паузе' }[String(s || '').toUpperCase()] || s || 'нет данных');
  const adsStatus = (s) => ({ ACTIVE: 'включены', PAUSED: 'на паузе' }[String(s || '').toUpperCase()] || 'нет данных');
  const autopilotNav = () => '<nav class="rp-subnav" aria-label="Автопилот"><a href="#autopilot" aria-current="page">Кампании</a><a href="#rulepresets">Пресеты правил</a></nav>';

  SCREENS.autopilot = async (_, mount, alive) => {
    setTitle('Автопилот FB', 'загружаю состояние');
    if (!mount(autopilotNav() + skeleton(2))) return;
    let ov, st;
    try {
      [ov, st] = await Promise.all([api('/api/fb/autopilot'), api('/api/fb/state').catch(() => ({}))]);
    } catch (error) {
      if (!alive()) return;
      mount(autopilotNav() + errorBanner('Не удалось загрузить кампании', error, 'retry'));
      handlers.retry = () => render();
      return;
    }
    if (!alive()) return;
    const interval = ov.check_every_min || ov.nominal_check_every_min || 30;
    const nominal = ov.nominal_check_every_min || 30;
    setTitle('Автопилот FB', `${ov.enabled ? `проверки каждые ${interval} мин` : 'проверки выключены'} · расписания в правилах`);
    const lead = ME.can.approve || ME.can.owner;
    const camps = (ov.campaigns || []).filter((c) => c.managed);
    const unavailableCount = camps.filter((c) => c.monitoring && c.monitoring.available === false).length;
    const sets = ov.adsets || [];
    const props = (ov.proposals || []).filter((p) => p.status === 'pending');
    const autoList = ov.rules.auto_actions || [];
    const auto = autoList.includes('stop_adset');
    const allAuto = ['stop_adset', 'start_adset', 'stop_ad', 'start_ad'].every((a) => autoList.includes(a));
    const jr = ov.journal || [];
    const issues = ov.issues || [];
    const failures = +ov.recent_failures || 0;
    const issueObject = (i) => {
      const s = sets.find((x) => x.adset_id === i.adset_id);
      const c = camps.find((x) => x.campaign_id === i.campaign_id);
      return [c ? String(c.name || c.campaign_id).split(' · ').pop() : i.campaign_id,
        s ? s.label || s.adset_id : i.adset_id || i.entity_id].filter(Boolean).join(' · ') || 'Объект FB';
    };

    const campCard = (c) => {
      const monitoring = c.monitoring || {};
      const unavailable = monitoring.available === false;
      const policyConfig = c.rule_policy && c.rule_policy.config;
      const thresholds = policyConfig ? policyConfig.thresholds : ov.rules;
      const minLeads = c.rule_policy && !c.rule_policy.legacy ? thresholds.min_leads_before_eval || 1 : 1;
      const own = sets.filter((s) => s.campaign_id === c.campaign_id && s.stage !== 'deleted');
      const spend = own.reduce((a, s) => a + (+s.spend || 0), 0), leads = own.reduce((a, s) => a + (+s.leads || 0), 0);
      const sales = own.reduce((a, s) => a + (+s.sales || 0), 0), on = own.filter((s) => running(s.status) && running(s.ad_status) && !s.blocked_reason).length;
      const short = String(c.name || c.campaign_id).split(' · ').pop();
      return `<div class="card"><div class="row"><b class="ellipsis">${esc(short)}</b>
          <span class="pill ${unavailable || c.stopped_reason ? 'bad' : on ? 'good' : 'gray'}">${unavailable ? 'Контроль недоступен' : c.stopped_reason ? 'кампания на паузе' : `работают ${on} из ${own.length}`}</span></div>
        <span class="tiny muted">${esc(c.campaign_id)} · кабинет ${esc(c.ad_account)}${c.keitaro_campaign_id ? ' · Keitaro #' + c.keitaro_campaign_id : ''}</span>
        ${unavailable ? `<div class="small down" role="status">${esc(monitoring.error || 'Текущие статусы и статистика не подтверждены.')}<br>Последняя полная проверка: ${esc(mskTime(monitoring.last_success_at))}. Показаны последние известные цифры.</div>` : `<span class="tiny muted">Последняя полная проверка: ${esc(mskTime(monitoring.last_success_at || ov.last_check_at))}</span>`}
        ${thresholds && thresholds.max_cpl ? `<span class="small muted">Стоп по CPL выше ${F.moneyShort(thresholds.max_cpl)} после ${F.int(minLeads)} ${+minLeads === 1 ? 'лида' : 'лидов'}. ${thresholds.keep_profitable_over_cpl===false?'Предел действует независимо от прибыли.':'Адсет с подтверждённой прибылью сохраняется.'}</span>` : ''}
        ${policyConfig ? `<span class="small muted">${policyConfig.scaling && policyConfig.scaling.enabled ? `Автокопии: ${c.dup_enabled ? 'включены' : 'ожидают прибыльного источника или разрешения'}. Копий источника за проход: ${F.int(policyConfig.scaling.copies_per_run)}; бюджет копии ${F.moneyShort(policyConfig.scaling.copy_budget)}. Время подготовки ${esc((policyConfig.schedule || {}).copies || 'не задано')}, запуск ${esc((policyConfig.schedule || {}).midnight || 'не задан')}, ${esc((policyConfig.schedule || {}).timezone || 'МСК')}.` : 'Автокопии выключены пресетом.'}</span>` : ''}
        ${rulePresets ? rulePresets.campaignCard(c) : ''}
        ${c.profit_hold_policy ? `<span class="small muted">После ${F.int(c.profit_hold_policy.min_leads)} лидов при ROI ≤ 0: пауза объявлений на ${F.int(c.profit_hold_policy.hours)} часа. Возврат после подтверждённого плюса; без плюса: автоматическое удаление адсета.</span>` : ''}
        <div class="totals"><span>Расход <b>${F.moneyShort(spend)}</b></span><span>Лиды <b>${F.int(leads)}</b></span>
          <span>CPL <b>${leads ? F.moneyShort(spend / leads) : '-'}</b></span><span>Апрувы <b>${F.int(sales)}</b></span></div>
        ${own.length ? `<div class="adsets">${own.map((s) => `<div class="adset-row" data-act="adset" data-id="${esc(s.adset_id)}" role="button" tabindex="0">
            <span class="row" style="justify-content:flex-start;gap:8px;flex-wrap:wrap"><b class="small" style="flex:none">${esc(s.label || s.adset_id)}</b>
              <span class="pill ${!unavailable && running(s.status) ? 'good' : 'gray'}">Статус FB: ${esc(adsetStatus(s.status))}${unavailable ? ' (не подтверждён)' : ''}</span>
              <span class="pill ${!unavailable && running(s.ad_status) ? 'good' : 'gray'}">Объявления: ${esc(adsStatus(s.ad_status))}</span></span>
            <span class="tiny muted">Данные проверки: ${esc(mskTime(s.last_check_at || ov.last_check_at))}</span>
            ${s.creative_name ? `<span class="tiny muted">Файл креатива: ${esc(s.creative_name)}</span>` : ''}
            <span class="pill rule-stage ${(STAGE[s.stage] || ['', 'gray'])[1]}">Этап правила: ${esc((STAGE[s.stage] || [s.stage || 'нет переходов'])[0])}</span>
            ${s.stage === 'wait_profit' && s.profit_hold_until ? `<span class="tiny muted">Срок ожидания ROI: ${esc(mskTime(s.profit_hold_until))}</span>` : ''}
            ${s.profit_hold_source_reason ? `<span class="tiny muted">${esc(s.profit_hold_source_reason)}</span>` : ''}
            <div class="fig"><span>расход <b>${F.moneyShort(s.spend)}</b></span><span>лиды <b>${s.leads == null ? '·' : F.int(s.leads)}</b>${s.leads_fb != null && s.leads != null && +s.leads_fb !== +s.leads ? ` <span class="muted">(FB ${F.int(s.leads_fb)})</span>` : ''}</span>
              <span>CPL <b>${s.cpl == null ? '-' : F.moneyShort(s.cpl)}</b></span>${+s.sales ? `<span>апрувы <b>${F.int(s.sales)}</b></span><span>ROI <b>${F.pct(s.roi, 0)}</b></span>` : ''}</div></div>`).join('')}</div>`
          : '<span class="tiny muted">Адсеты появятся после первой проверки.</span>'}
        ${lead && !c.rule_version_id ? `<label class="row"><span class="stack" style="gap:0"><b class="small">Копии лучших адсетов в 14:00 МСК</b>
            <span class="tiny muted">${c.dup_enabled ? `включено · копий в день: ${c.copies_per_day}, старт копий в 00:00 МСК` : 'выключено'}</span></span>
            <span class="switch"><input type="checkbox" data-act="dup" data-id="${esc(c.campaign_id)}" ${c.dup_enabled ? 'checked' : ''} aria-label="Копии в 14:00"><span></span></span></label>
          ${c.dup_enabled ? `<div class="row"><span class="small">Копий в день</span>${chips([[1, '1'], [2, '2'], [3, '3']], c.copies_per_day || 1, 'cpd', `data-id="${esc(c.campaign_id)}"`)}</div>` : ''}
          <details><summary>Ещё</summary><button class="btn xs line" data-act="unmanage" data-id="${esc(c.campaign_id)}" style="margin-top:6px">Снять кампанию с автопилота</button></details>` : ''}</div>`;
    };

    const html = `
      ${autopilotNav()}
      <p class="tiny muted">CPL и ROI проверяются за всю историю адсета с подтверждённым доходом Keitaro. Отдельное правило дневного расхода использует текущий день. Исключение для прибыльных адсетов определяется назначенным пресетом.</p>
      <div class="card"><div class="row"><b>Автопилот</b>
          <span class="pill ${ov.enabled ? 'acc' : 'gray'}">${ov.enabled ? 'включён' : 'выключен'}</span></div>
        <div class="totals"><span>Проверка <b>${esc(mskTime(ov.last_check_at))}</b></span><span>следующая <b>${ov.enabled ? esc(mskTime(ov.next_check_at)) : 'выключена'}</b></span>
          <span>FBTool <b>${st.dry_run ? 'сухой режим' : st.ok ? 'на связи' : 'недоступен'}</b></span></div>
        <span class="small muted">${ov.enabled ? `Интервал ${interval} мин.` : 'Автоматические проверки выключены.'}${ov.check_soon ? ` Ускоренная проверка после недавнего изменения или повторной попытки; обычный интервал ${nominal} мин.` : ''} Базовое расписание: МСК (UTC+3). У назначенного пресета: свой часовой пояс.</span>
        <span class="tiny muted">${camps.some((c) => c.profit_hold_policy) ? 'Базовые правила для кампаний без отдельного правила ROI: ' : ''}${allAuto
          ? `Всё делает сам, без вопросов: останавливает адсет при ${F.moneyShort(ov.rules.spend_no_leads)} без лидов или CPL выше ${F.moneyShort(ov.rules.max_cpl)} и включает снова, когда пришли лиды; рабочий адсет, потративший за день ${F.moneyShort(ov.rules.day_spend_no_leads)} без единого лида, ставит на паузу до 00:00; после ${ov.rules.leads_without_approve} лидов без апрува ставит объявление на паузу на ${ov.rules.wait_days_no_approve} дня и включает, когда апрув вывел в плюс. В 00:00 включает адсеты, остановленные на уровне адсета. Сводка владельцу в личку раз в 6 часов. Удаление адсетов с лидами: с вашего «Да» (вопрос в 23:00, удаление в 03:00). Лиды считаются по Keitaro.`
          : `${auto ? 'Сам останавливает' : 'Предлагает остановить'} адсет при ${F.moneyShort(ov.rules.spend_no_leads)} без лидов или CPL выше ${F.moneyShort(ov.rules.max_cpl)}. В 00:00 включает адсеты, остановленные на уровне адсета. Остальное и удаление: с вашего «Да». Лиды считаются по Keitaro.`}</span>
        ${lead ? `<div class="btns"><button class="btn sm line" data-act="checknow">Проверить сейчас</button>
          <button class="btn sm line" data-act="copynow">Сделать копии сейчас</button>
          ${ME.can.owner ? `<button class="btn sm line" data-act="toggle">${ov.enabled ? 'Выключить автопилот' : 'Включить автопилот'}</button>` : ''}</div>` : ''}</div>

      <div class="card ${issues.length || failures || unavailableCount ? 'sev-warn' : 'sev-good'}"><div class="row"><b>Выполнение действий</b><span class="pill ${issues.length || failures || unavailableCount ? 'warn' : 'good'}">${unavailableCount ? `контроль недоступен: ${unavailableCount}` : issues.length ? `проблем: ${issues.length}` : failures ? 'были ошибки' : 'без ошибок за 24 ч'}</span></div>
        <span class="small">Неудачных действий за 24 часа: ${F.int(failures)}. Требуют внимания сейчас: ${issues.length}.</span>
        ${issues.length ? `<details><summary>Проблемы и следующие шаги (${issues.length})</summary><div class="list issues-list">${issues.map((i) => `<div class="card sev-bad"><b class="small">${esc(issueObject(i))}</b>
          <span class="small">${esc(EVENT[i.action] || i.action || 'Действие FB')} · попыток: ${F.int(i.attempts)}</span><span class="small down">${esc(i.last_error || 'Неизвестная ошибка')}</span>
          <span class="small muted">Последняя попытка: ${esc(mskTime(i.last_at))}. Последний успех: ${i.last_success ? esc(mskTime(i.last_success)) : 'не найден в журнале'}.</span>
          <span class="small">${i.manual_required ? 'Нужна ручная проверка объекта и доступа в FBTool.' : i.next_retry_at ? `Следующая попытка: ${esc(mskTime(i.next_retry_at))}.` : 'Срок следующей попытки пока не назначен.'}</span>
          ${i.adset_id && sets.some((s) => s.adset_id === i.adset_id) ? `<button class="btn sm line" data-act="adset" data-id="${esc(i.adset_id)}">Открыть адсет</button>` : ''}</div>`).join('')}</div></details>` : ''}</div>

      ${props.length ? `<div class="sec-title">Ждут вашего ответа (${props.length})</div>${props.map((p) => `
        <div class="card sev-warn"><b class="small">${esc(p.reason)}</b><span class="tiny muted">п. ${esc(p.rule)} ТЗ</span>
          <details><summary>Все цифры</summary><span class="raw small" style="white-space:pre-wrap">${esc(p.text)}</span></details>
          ${lead ? `<div class="btns"><button class="btn sm good" data-act="ans" data-id="${esc(p.id)}" data-op="yes">Да</button>
            <button class="btn sm line" data-act="ans" data-id="${esc(p.id)}" data-op="no">Нет</button>
            <button class="btn sm line" data-act="ans" data-id="${esc(p.id)}" data-op="hold">Подожди</button>
            <button class="btn sm line" data-act="ans" data-id="${esc(p.id)}" data-op="later">Проверь позже</button></div>` : ''}</div>`).join('')}` : ''}

      <div class="row"><div class="sec-title">Кампании (${camps.length})</div>${lead ? '<a class="btn sm" href="#launch">＋ Запустить</a>' : ''}</div>
      ${camps.map(campCard).join('') || empty('Пока ни одной кампании', 'Запуск через мастер сразу отдаёт кампанию автопилоту.')}

      <details class="card"><summary>Журнал действий (${jr.length})</summary>
        ${jr.length ? `<div class="tbl-wrap" style="margin-top:8px"><table class="t"><thead><tr><th>Когда</th><th>Что</th><th>Где</th><th>Итог</th></tr></thead><tbody>
          ${jr.map((j) => `<tr><td class="tiny">${esc(String(j.ts || '').replace('T', ' ').slice(5, 16))}</td><td class="tiny">${esc(EVENT[j.event] || j.event)}${j.reply ? ' · ' + esc(j.reply) : ''}</td>
            <td class="tiny ellipsis">${esc(j.adset_name || String(j.campaign_name || '').split(' · ').pop() || '')}</td>
            <td class="tiny">${esc(j.executed || j.proposed || j.result || '')}${j.error ? ' <span class="bad-t">' + esc(j.error) + '</span>' : ''}</td></tr>`).join('')}
          </tbody></table></div>` : '<span class="small muted">Пусто</span>'}</details>
      ${lead ? `<details class="card"><summary>Взять уже идущую кампанию под автопилот</summary><div id="ap-add">${skeleton(1)}</div></details>` : ''}`;
    if (!mount(html)) return;
    decorate();

    handlers.checknow = async (_, b) => {
      b.disabled = true; b.textContent = 'Проверяю… до минуты';
      try { const r = await api('/api/fb/autopilot/check', { method: 'POST' }); toast(`Проверено адсетов: ${r.adsets}, остановлено: ${(r.acted || []).length}, вопросов: ${(r.proposals || []).length}`, 'good'); render(); } catch (e) { toast(e.message, 'bad'); b.disabled = false; b.textContent = 'Проверить сейчас'; }
    };
    handlers.copynow = async (_, b) => {
      if (!(await confirmBox(`Скопировать каждый работающий адсет с лидами и CPL до ${F.moneyShort(ov.rules.max_cpl)} по Keitaro? Копии встанут на паузу и запустятся в 00:00.`))) return;
      b.disabled = true;
      try { await api('/api/fb/autopilot/copy-now', { body: { per_adset: 1 } }); toast('Делаю копии: отчёт придёт владельцу в личку', 'good'); hap('success'); } catch (e) { toast(e.message, 'bad'); b.disabled = false; }
    };
    handlers.toggle = async () => {
      if (ov.enabled && !(await confirmBox('Выключить автопилот? Проверки, стопы и задания 00:00 / 03:00 / 14:00 прекратятся.'))) return;
      try { await api('/api/fb/autopilot/settings', { body: { on: !ov.enabled } }); render(); } catch (e) { toast(e.message, 'bad'); }
    };
    handlers.ans = async (ds, b) => {
      b.disabled = true;
      try { const r = await api('/api/fb/autopilot/answer', { body: { id: ds.id, op: ds.op } }); toast(r.line, 'good'); hap('success'); render(); } catch (e) { toast(e.message, 'bad'); hap('error'); b.disabled = false; }
    };
    handlers.dup = async (ds, el) => {
      const c = camps.find((x) => x.campaign_id === ds.id) || {};
      const want = el.checked;
      if (want && !(await confirmBox('Каждый день в 14:00 копировать лучшие адсеты этой кампании (CPL до $1,50 по Keitaro)? Копии стартуют в 00:00 и тратят бюджет.'))) { el.checked = false; return; }
      el.disabled = true;
      try { await api('/api/fb/autopilot/duplication', { body: { campaign_id: ds.id, on: want, copies_per_day: c.copies_per_day || 1 } }); toast(want ? 'Копии включены: 14:00, старт в 00:00' : 'Копии выключены', 'good'); hap('success'); render(); } catch (e) { toast(e.message, 'bad'); el.checked = !want; el.disabled = false; }
    };
    handlers.cpd = async (ds) => {
      try { await api('/api/fb/autopilot/duplication', { body: { campaign_id: ds.id, on: true, copies_per_day: +ds.v || 1 } }); toast(`Копий в день: ${ds.v}`, 'good'); render(); } catch (e) { toast(e.message, 'bad'); }
    };
    handlers.unmanage = async (ds) => {
      const c = camps.find((x) => x.campaign_id === ds.id) || {};
      if (!(await confirmBox('Снять кампанию с автопилота? Правила перестанут её трогать, реклама продолжит крутиться.'))) return;
      try { await api('/api/fb/autopilot/manage', { body: { ...c, managed: false } }); render(); } catch (e) { toast(e.message, 'bad'); }
    };
    handlers.adset = (ds) => {
      const s = sets.find((x) => x.adset_id === ds.id);
      if (!s) return;
      const c = camps.find((x) => x.campaign_id === s.campaign_id) || {};
      const on = running(s.status);
      const parentPaused = String(s.status || '').toUpperCase() === 'CAMPAIGN_PAUSED'
        || (!on && (String(c.status || '').toUpperCase() === 'PAUSED' || !!c.stopped_reason));
      mainBtn.remember();
      sheet.open(`<b>${esc(String(c.name || '').split(' · ').pop())} · ${esc(s.label || '')}</b>
        <span class="tiny muted">адсет ${esc(s.adset_id)} · Объявления: ${esc(adsStatus(s.ad_status))} · Этап правила: ${esc((STAGE[s.stage] || [s.stage || 'нет переходов'])[0])}</span>
        ${s.creative_name ? `<span class="small">Файл креатива: ${esc(s.creative_name)}</span>` : ''}
        ${s.stage === 'wait_profit' ? `<div class="banner">Ждём подтверждённый положительный ROI. Начало паузы: ${esc(mskTime(s.profit_hold_started_at))}. Срок ожидания ROI: ${esc(mskTime(s.profit_hold_until))}. После срока убыточный адсет удаляется автоматически. Ночной запуск и копирование приостановлены.</div>` : ''}
        <div class="kv"><span>Статус FB</span><b>${esc(adsetStatus(s.status))}</b><span>Расход FB</span><b>${F.moneyShort(s.spend)}</b>
          <span>Лиды Keitaro / FB</span><b>${F.int(s.leads)} / ${F.int(s.leads_fb)}</b><span>CPL по Keitaro</span><b>${s.cpl == null ? '-' : F.moneyShort(s.cpl)}</b>
          <span>Апрувы</span><b>${F.int(s.sales)}</b><span>Доход / прибыль</span><b>${F.moneyShort(s.revenue)} / ${F.moneyShort(s.profit)}</b><span>ROI</span><b>${s.roi == null ? '-' : F.pct(s.roi, 0)}</b></div>
        <span class="small muted">Статус FB и цифры: на ${esc(mskTime(s.last_check_at || ov.last_check_at))}. Этап правила хранит результат последнего перехода. Автопилот продолжает следить за адсетом после ручного действия.</span>
        ${parentPaused ? '<div class="banner">Родительская кампания на паузе: включение отдельного адсета не возобновит показы. Проверьте состояние кампании в FBTool. Автопилот не включает родительскую кампанию автоматически.</div>' : ''}
        <div class="btns"><button class="btn line" data-close>Закрыть</button>
          ${lead && !parentPaused && s.stage !== 'wait_profit' ? `<button class="btn ${on ? 'danger' : 'good'}" id="as-go">${on ? 'Остановить адсет' : 'Включить адсет'}</button>` : ''}</div>`, (b) => {
        const g = $('#as-go', b);
        if (g) g.onclick = async () => {
          if (!(await confirmBox(on ? 'Остановить этот адсет сейчас?' : 'Включить этот адсет сейчас?'))) return;
          g.disabled = true;
          try {
            const action = on ? 'stop' : 'start', cabinet = c.ad_account || s.ad_account;
            const marker = ['manual-status', ME?.team, ME?.user?.id, c.account, cabinet, s.adset_id, action].join('.');
            const requestId = pref(marker, '') || g.dataset.requestId || crypto.randomUUID();
            g.dataset.requestId = requestId; setPref(marker, requestId);
            const receipt = await api('/api/fb/status', { body: { account: c.account, ad_account: cabinet,
              level: 'adsets', ids: [s.adset_id], action, request_id: requestId } });
            setPref(marker,'');
            sheet.close(); toast(receipt?.provider === 'bulka' ? (on ? 'Адсет остановлен' : 'Адсет включён')
              : (on ? 'Команда на остановку отправлена: статус обновится при следующей проверке' : 'Команда на включение отправлена'), 'good'); hap('success');
          } catch (e) { toast(e.message, 'bad'); hap('error'); g.disabled = false; }
        };
      });
    };

    if (!lead) return;
    const box = $('#ap-add');
    const det = box && box.closest('details');
    // loaded only when opened: it reads the account's campaigns from FBTool, and FBTool answers one request at a time
    if (det && !det.open) { det.addEventListener('toggle', () => { if (det.open && !det._loaded) { det._loaded = true; loadFree(); } }); return; }
    loadFree();
    async function loadFree() {
    try {
      const accs = (await api('/api/fb/accounts')).accounts || [];
      if (accs.length && !accs.some((a) => a.id === L.account)) L.account = accs[0].id;
      const [r, kc] = await Promise.all([api(`/api/fb/stats?account=${encodeURIComponent(L.account)}&level=campaign`), api('/api/fb/campaigns')]);
      if (!alive() || !box) return;
      const known = new Set(camps.map((c) => c.campaign_id));
      const free = (r.groups || []).filter((g) => !known.has(String(g.id)));
      box.innerHTML = free.length ? `<span class="tiny muted" style="display:block;margin:6px 0">Только для кампаний, запущенных не через мастер. Правила начнут действовать со следующей проверки.</span>
        <label class="lbl" for="ap-kt">Кампания Keitaro, куда ведёт реклама</label>
        <select class="inp" id="ap-kt"><option value="">Не знаю: сопоставлю по id объявлений</option>${(kc.campaigns || []).map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join('')}</select>
        ${free.map((g, i) => `<div class="row"><span class="stack" style="gap:0"><b class="small ellipsis">${esc(g.name || g.id)}</b>
          <span class="tiny muted">${esc(g.id)} · ${esc(String(g.status || '').toLowerCase())} · расход ${F.moneyShort(g.spend)}</span></span>
          <button class="btn xs line" data-act="take" data-i="${i}">Взять</button></div>`).join('')}`
        : '<span class="small muted">Все кампании аккаунта уже под автопилотом или их нет.</span>';
      handlers.take = async (ds) => {
        const g = free[+ds.i];
        if (!(await confirmBox(`Отдать автопилоту «${g.name || g.id}»? Он сможет останавливать её адсеты по правилам.`))) return;
        try {
          await api('/api/fb/autopilot/manage', { body: { campaign_id: String(g.id), account: L.account, ad_account: g.ad_account_id, name: g.name, keitaro_campaign_id: +($('#ap-kt').value || 0) || null, managed: true } });
          toast('Кампания под автопилотом', 'good'); render();
        } catch (e) { toast(e.message, 'bad'); }
      };
    } catch (e) { if (box) box.innerHTML = `<span class="small bad-t">${esc(e.message)}</span>`; }
    }
  };
  SCREENS.running = (arg, mount, alive) => SCREENS.autopilot(arg, mount, alive);   // old links

  // ---------- Качество данных
  SCREENS.quality = async (_, mount) => {
    setTitle('Качество данных', 'макросы и метки за 7 дней');
    const q = await api('/api/quality?period=7d');
    const html = `<div class="card small">Всего кликов за 7 дней: <b>${F.int(q.total_clicks)}</b>. Ниже доля кликов, где поле пустое или макрос FB не подставился.</div>
      ${q.checks.map((c) => `<div class="card ${c.share > 5 ? 'sev-bad' : c.share > 1 ? 'sev-warn' : 'sev-good'}"><div class="row"><b>${esc(c.label)}</b><span class="pill ${c.share > 5 ? 'bad' : c.share > 1 ? 'warn' : 'good'}">${F.pct(c.share, 2)}</span></div>
        <div class="bar ${c.share > 5 ? 'bad' : 'good'}"><i style="width:${Math.min(100, c.share)}%"></i></div><span class="tiny muted">${F.int(c.bad_clicks)} кликов без значения</span></div>`).join('')}
      <div class="card small muted">Новые поля (ID кампании и адсета FB, название объявления, площадка) заполняются только в новых запусках. У старых кампаний они пустые, это нормально.</div>`;
    mount(html);
  };

  // ---------- Команда (овнер)
  const ROLE_HELP = { owner: 'Видит и меняет всё, выдаёт роли', lead: 'Свои группы + одобряет рискованные изменения', buyer: 'Видит и меняет только свои группы', viewer: 'Только смотрит выбранные группы', pending: 'Нет доступа' };
  const ROLE_PILL = { owner: 'acc', lead: 'acc', buyer: 'good', viewer: 'gray', pending: 'warn' };
  const initials = (n) => (String(n || '?').replace(/[@(].*/, '').trim().split(/\s+/).map((x) => x[0]).join('').slice(0, 2) || '?').toUpperCase();

  SCREENS.team = async (_, mount) => {
    setTitle('Команда', 'роли, группы и приглашения');
    const [t, inv] = await Promise.all([api('/api/team'), api('/api/invites')]);
    const gname = (id) => (t.groups.find((g) => +g.id === +id) || {}).name || `#${id}`;
    const ownerGroups = t.groups.filter((g) => g.owner).map((g) => g.name);
    const pending = t.users.filter((u) => u.role === 'pending');
    const others = t.users.filter((u) => u.role !== 'pending');
    const person = (u) => `<div class="card click" data-act="edit" data-id="${esc(u.id)}" tabindex="0" role="button"><div class="person">
      <div class="ava ${u.role === 'pending' ? 'warn' : ''}">${esc(initials(u.name))}</div>
      <div class="stack" style="gap:0;flex:1;min-width:0"><b class="ellipsis">${esc(u.name)}</b>
        <span class="tiny muted ellipsis">${u.role === 'owner' ? 'все группы' : (u.groups.map(gname).join(', ') || 'группы не выбраны')} · ИИ сегодня ${F.money(u.spent_today)}</span></div>
      <span class="pill ${ROLE_PILL[u.role] || 'gray'}">${esc(u.role_label)}</span></div></div>`;
    const html = `
      <div class="card"><div class="row"><b>Пригласить по ссылке</b><button class="btn sm" data-act="invite">Создать</button></div>
        <span class="small muted">Человек открывает ссылку в Telegram и сразу получает нужную роль. Ссылка одноразовая.</span>
        ${inv.invites.length ? `<div class="list">${inv.invites.map((i) => `<div class="row" style="padding-top:8px;border-top:1px solid var(--line)">
          <div class="stack" style="gap:0;min-width:0"><b class="small ellipsis">${esc(i.label || 'Без подписи')}</b>
          <span class="tiny muted ellipsis">${esc(i.role_label)}${i.groups.length && i.role !== 'owner' ? ' · ' + esc(i.groups.join(', ')) : ''} · ${i.used_by ? 'подключился ' + esc(i.used_by) : 'ждёт'}</span></div>
          ${i.used_by ? '<span class="pill good">использовано</span>' : `<div class="btns" style="flex:none"><button class="btn sm ghost" data-act="share" data-link="${esc(i.link)}" data-label="${esc(i.label)}">Отправить</button><button class="btn sm line" data-act="revoke" data-t="${esc(i.token)}" aria-label="Отозвать">✕</button></div>`}</div>`).join('')}</div>` : ''}</div>
      ${ownerGroups.length ? `<div class="banner info">Группы овнера: ${esc(ownerGroups.join(', '))}. Остальные группы считаются баерами. Поменять можно в настройках.</div>` : ''}
      ${pending.length ? `<div class="sec-title">Ждут роли · ${pending.length}</div><div class="list">${pending.map(person).join('')}</div>` : ''}
      <div class="sec-title">В команде · ${others.length}</div><div class="list">${others.map(person).join('')}</div>`;
    if (!mount(html)) return;
    handlers.edit = (ds) => editPerson(t, t.users.find((u) => String(u.id) === ds.id));
    handlers.invite = () => inviteSheet(t);
    handlers.share = (ds) => shareLink(ds.link, ds.label);
    handlers.revoke = async (ds) => { if (await confirmBox('Отозвать приглашение? Ссылка перестанет работать.')) { await api(`/api/invites/${ds.t}`, { method: 'DELETE' }); render(); } };
  };

  function roleSeg(t, cur) {
    return `<div class="seg">${t.roles.filter((r) => r.key !== 'pending' || cur === 'pending').map((r) => `<button class="chip ${r.key === cur ? 'on' : ''}" data-role="${r.key}">${esc(r.label)}</button>`).join('')}</div>`;
  }
  function groupSeg(t, sel) {
    const many = t.groups.length > 12;
    return `${many ? '<input class="inp" type="search" placeholder="Найти группу" data-gsearch aria-label="Найти группу">' : ''}
      <div class="seg" ${many ? 'style="max-height:220px;overflow-y:auto"' : ''}>${t.groups.map((g) => `<button class="chip ${sel.includes(+g.id) ? 'on' : ''}" data-g="${g.id}" data-name="${esc(g.name.toLowerCase())}">${esc(g.name)}${g.owner ? ' · овнер' : ''}</button>`).join('')}</div>`;
  }
  function bindRoleSheet(b, state, t) {
    const sync = () => {
      $$('[data-role]', b).forEach((x) => x.classList.toggle('on', x.dataset.role === state.role));
      $('#r-help', b).textContent = ROLE_HELP[state.role] || '';
      $('#r-groups', b).hidden = state.role === 'owner' || state.role === 'pending';
    };
    $$('[data-role]', b).forEach((x) => { x.onclick = () => { state.role = x.dataset.role; hap('light'); sync(); }; });
    $$('[data-g]', b).forEach((x) => { x.onclick = () => { const g = +x.dataset.g; state.groups = state.groups.includes(g) ? state.groups.filter((y) => y !== g) : [...state.groups, g]; x.classList.toggle('on'); hap('light'); }; });
    const gs = $('[data-gsearch]', b);
    if (gs) gs.oninput = () => { const q = gs.value.trim().toLowerCase(); $$('[data-g]', b).forEach((x) => { x.hidden = !!q && !x.dataset.name.includes(q) && !x.classList.contains('on'); }); };
    sync();
  }
  function editPerson(t, u) {
    if (!u) return;
    if (u.fixed_owner) { toast('Это владелец из настроек сервера, роль не меняется'); return; }
    const state = { role: u.role === 'pending' ? 'buyer' : u.role, groups: [...u.groups] };
    mainBtn.remember();
    sheet.open(`<div class="person"><div class="ava">${esc(initials(u.name))}</div><b>${esc(u.name)}</b></div>
      <div class="lbl">Роль</div>${roleSeg(t, state.role)}<span class="small muted" id="r-help"></span>
      <div id="r-groups" class="stack"><div class="lbl">Группы кампаний</div>${groupSeg(t, state.groups)}</div>
      <div class="btns"><button class="btn line" data-close>Отмена</button><button class="btn" id="r-save">Сохранить</button></div>
      ${u.role !== 'pending' ? '<button class="btn danger sm" id="r-off">Закрыть доступ</button>' : ''}`, (b) => {
      bindRoleSheet(b, state, t);
      const save = async (role, groups) => {
        if (['buyer', 'viewer', 'lead'].includes(role) && !groups.length) { toast('Выберите хотя бы одну группу', 'bad'); hap('error'); return; }
        try { await api(`/api/team/${u.id}`, { body: { role, groups } }); sheet.close(); toast('Сохранено', 'good'); hap('success'); render(); } catch (e) { toast(e.message, 'bad'); }
      };
      $('#r-save', b).onclick = () => save(state.role, state.role === 'owner' ? [] : state.groups);
      const off = $('#r-off', b); if (off) off.onclick = () => save('pending', []);
    });
  }
  function inviteSheet(t) {
    const buyerGroups = t.groups.filter((g) => !g.owner).map((g) => +g.id);
    const state = { role: 'buyer', groups: buyerGroups.slice(0, 1) };
    mainBtn.remember();
    sheet.open(`<b>Приглашение в KT Pilot</b>
      <input class="inp" id="i-label" placeholder="Кому, например: Alex" maxlength="60">
      <div class="lbl">Роль</div>${roleSeg(t, state.role)}<span class="small muted" id="r-help"></span>
      <div id="r-groups" class="stack"><div class="lbl">Группы кампаний</div>${groupSeg(t, state.groups)}</div>
      <div class="btns"><button class="btn line" data-close>Отмена</button><button class="btn" id="i-ok">Создать ссылку</button></div>`, (b) => {
      bindRoleSheet(b, state, t);
      $('#i-ok', b).onclick = async () => {
        if (['buyer', 'viewer', 'lead'].includes(state.role) && !state.groups.length) { toast('Выберите хотя бы одну группу', 'bad'); return; }
        try {
          const label = $('#i-label', b).value.trim();
          const r = await api('/api/invites', { body: { role: state.role, groups: state.role === 'owner' ? [] : state.groups, label } });
          hap('success');
          b.innerHTML = `<b>Ссылка готова</b><div class="link-box">${esc(r.link)}</div>
            <span class="small muted">Откройте её сами или отправьте человеку. Роль выдастся при первом открытии.</span>
            <div class="btns"><button class="btn line" id="l-copy">Скопировать</button><button class="btn" id="l-share">Отправить в Telegram</button></div>
            <button class="btn line" data-close>Готово</button>`;
          $('#l-copy', b).onclick = () => copyText(r.link);
          $('#l-share', b).onclick = () => shareLink(r.link, label);
        } catch (e) { toast(e.message, 'bad'); }
      };
    });
    const orig = sheet.close; // refresh the list when the sheet is closed
    sheet.close = () => { sheet.close = orig; orig(); render(); };
  }
  function shareLink(link, label) {
    const text = `Приглашение в KT Pilot${label ? ' для ' + label : ''}: откройте ссылку, роль выдастся автоматически.`;
    const url = `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(text)}`;
    if (tg && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, '_blank');
  }
  async function copyText(s) {
    try { await navigator.clipboard.writeText(s); toast('Скопировано', 'good'); hap('success'); } catch (e) { toast('Не получилось скопировать: выделите ссылку и скопируйте вручную', 'bad'); }
  }

  // ---------- Настройки (овнер)
  SCREENS.settings = async (_, mount) => {
    setTitle('Настройки', 'только для овнера');
    const s = await api('/api/settings');
    const v = s.settings;
    const ownerSel = String(v.owner_groups || '').split(',').filter(Boolean).map(Number);
    const tog = (k, l, sub) => `<div class="row"><div class="stack" style="gap:0"><label class="small title" for="setting-${k}">${esc(l)}</label><span class="tiny muted" id="setting-${k}-help">${esc(sub)}</span></div><label class="switch"><input type="checkbox" role="switch" id="setting-${k}" data-k="${k}" aria-describedby="setting-${k}-help" ${v[k] === '1' ? 'checked' : ''}><span></span></label></div>`;
    const num = (k, l, sub) => `<div class="row"><div class="stack" style="gap:0"><label class="small title" for="setting-${k}">${esc(l)}</label><span class="tiny muted" id="setting-${k}-help">${esc(sub)}</span></div><input class="inp" style="width:96px;text-align:right" id="setting-${k}" data-k="${k}" value="${esc(v[k])}" inputmode="decimal" aria-describedby="setting-${k}-help"></div>`;
    const html = `<div class="card">${tog('write_enabled', 'Разрешить изменения', 'Выключите, чтобы KT Pilot работал только на чтение')}
      ${tog('alerts_enabled', 'Алерты в группу', 'Офферы без лидов, остановка лидов, падение CR, боты')}
      ${tog('digest_enabled', 'Утренняя сводка', 'Каждый день в группу')}
      ${num('digest_hour', 'Час сводки, МСК', '0-23')}
      ${ME.fb || v.fbtool_enabled === '0' ? tog('fbtool_enabled', 'FBTool', 'Синхронизация аккаунтов и статистики FB') : ''}
      ${num('min_clicks', 'Порог «мало данных»', 'Клики, ниже которых не делаем выводов')}
      ${num('daily_budget_usd', 'Лимит ИИ в сутки, $', 'На всю группу')}
      ${num('user_daily_budget_usd', 'Лимит ИИ на человека, $', 'В сутки')}</div>
      <div class="card"><b class="small">Группы овнера</b><span class="tiny muted">Кампании этих групп принадлежат овнеру, остальные группы считаются баерами</span>
        <div class="seg">${ME.groups.map((g) => `<button class="chip ${ownerSel.includes(+g.id) ? 'on' : ''}" data-act="og" data-g="${g.id}">${esc(g.name.replace(' (овнер)', ''))}</button>`).join('')}</div></div>
      <div class="card small"><div class="kv"><span>Модель</span><b>${esc(s.model)}</b><span>Потрачено на ИИ сегодня</span><b>${F.money(s.spent_today)}</b>${ME.fb ? `<span>Запросы FBTool сегодня</span><b>${s.fb_quota.used} использовано, осталось ${s.fb_quota.left}</b>` : ''}</div></div>
      <button class="btn" data-act="save">Сохранить</button>
      <button class="btn line" data-act="nav" data-to="team">Команда и роли</button>`;
    if (!mount(html)) return;
    handlers.nav = (ds) => go(ds.to);
    handlers.og = (ds, el) => { const g = +ds.g; const i = ownerSel.indexOf(g); if (i >= 0) ownerSel.splice(i, 1); else ownerSel.push(g); el.classList.toggle('on'); hap('light'); };
    handlers.save = async () => {
      const body = { owner_groups: ownerSel.join(',') };
      $$('[data-k]', view).forEach((el) => { body[el.dataset.k] = el.type === 'checkbox' ? (el.checked ? '1' : '0') : el.value.trim(); });
      try { await api('/api/settings', { body }); toast('Сохранено', 'good'); hap('success'); ME.write_enabled = body.write_enabled === '1'; } catch (e) { toast(e.message, 'bad'); }
    };
  };

  // ------------------------------------------------------------------ menu, back, boot
  $('#btn-menu').onclick = () => {
    const items = [['fb', 'Facebook: аккаунты и расход'], ['quality', 'Качество данных'], ['actions', 'Журнал изменений']];
    if (ME && ME.fb_launch) items.unshift(['launch', 'Запуск рекламы'], ['autopilot', 'Кампании и автопилот'], ['autorules', 'Автоправила FBTool'], ['rulepresets', 'Пресеты правил']);
    else if (ME?.bulka) items.unshift(['launch', 'Запуск через Булку']);
    if (ME && ME.can.owner) items.unshift(['team', 'Команда и приглашения'], ['settings', 'Настройки']);
    if (ME && ME.fb_agent) items.unshift(['fbagent', 'Facebook: автозалив и автоправила']);
    pickList(`${ME ? ME.user.name + ' · ' + ME.user.role_label : 'Меню'}`, items.filter(([k]) => k !== 'fb' || ME.fb || ME.bulka),
      (k) => (k === 'fbagent' ? openFbAgent() : go(k)));
  };
  function reloadLatestBuild(version) {
    const url = new URL(location.href);
    url.searchParams.set('_v', version);
    location.replace(url.href);
  }
  let versionCheck = null, lastVersionCheck = 0;
  async function checkWebVersion(reload = false) {
    if (!ME || !MY_VERSION) return false;
    if (!versionCheck) {
      lastVersionCheck = Date.now();
      versionCheck = api('/api/me', {cache: 'no-store'}).catch(() => null);
    }
    const currentCheck = versionCheck;
    const current = await currentCheck;
    if (versionCheck === currentCheck) versionCheck = null;
    if (!current?.web_version || current.web_version === MY_VERSION) return false;
    if (reload) reloadLatestBuild(current.web_version);
    else toast('Доступно обновление приложения', '', () => reloadLatestBuild(current.web_version));
    return true;
  }
  $('#btn-refresh').onclick = async () => {
    const b = $('#btn-refresh'); b.classList.add('spin');
    try { if (!await checkWebVersion(true)) await render(); }
    finally { b.classList.remove('spin'); }
  };
  window.addEventListener('focus', () => Date.now() - lastVersionCheck >= 60000 ? checkWebVersion() : undefined);

  function openFbAgent() { hap('light'); location.href = '/fb/'; }

  function startRoute(sp) {
    if (!sp) return null;
    if (sp === 'fbagent' && ME && ME.fb_agent) { openFbAgent(); return null; }
    if (sp.startsWith('r_')) return `report/${sp.slice(2)}`;
    if (sp.startsWith('c_')) return `campaign/${sp.slice(2)}`;
    if (sp.startsWith('winnerlaunch_')) {
      const id = sp.slice('winnerlaunch_'.length);
      return /^[A-Za-z0-9_-]{1,128}$/.test(id) ? `winnerlaunch/${id}` : null;
    }
    if (sp.startsWith('campaigncopy_')) {
      const id = sp.slice('campaigncopy_'.length);
      return /^[A-Za-z0-9_-]{1,128}$/.test(id) ? `campaigncopy/${id}` : null;
    }
    return { home: 'home', app: 'home', bundles: 'bundles', actions: 'actions', fb: 'fb', ai: 'ai',
      autopilot: 'autopilot', launch: 'launch', autorules: 'autorules', running: 'autopilot', rulepresets: 'rulepresets', presets: 'rulepresets', winnerlaunch: 'winnerlaunch', campaigncopy: 'campaigncopy' }[sp] || null;
  }

  const ICONS = {
    home: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2"/></svg>',
    bundles: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M12 3l9 5-9 5-9-5 9-5z"/><path d="M3 13l9 5 9-5"/></svg>',
    reports: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M9 10v10"/></svg>',
    ai: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><path d="M12 3l2 5 5 2-5 2-2 5-2-5-5-2 5-2 2-5z"/><path d="M19 16l.8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8.8-2z"/></svg>',
    actions: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M9 6h11M9 12h11M9 18h11"/><path d="M4 6l1 1 2-2M4 12l1 1 2-2M4 18l1 1 2-2"/></svg>',
  };
  $$('.tabs a').forEach((a) => { const i = $('i', a); if (i) i.outerHTML = ICONS[a.dataset.tab]; });

  async function boot() {
    applyTheme();
    const tb = $('#btn-theme');
    if (tb) tb.onclick = toggleTheme;
    if (window.matchMedia) {
      try {
        window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { if (pref('theme', 'auto') === 'auto') applyTheme(); });
      } catch (e) { /* old webview */ }
    }
    if (tg) {
      tg.ready(); tg.expand();
      applyTheme();
      try { tg.onEvent && tg.onEvent('themeChanged', applyTheme); } catch (e) { /* old clients */ }
      tg.BackButton.onClick(() => { if (!$('#sheet').hidden) sheet.close(); else if (history.length > 1) history.back(); else go(TAB_OF[current.name] || 'home'); });
    }
    if (!(tg && tg.initData) && !DEV) {
      view.innerHTML = `<div class="empty"><b>Откройте KT Pilot из Telegram</b><span class="small">Приложение работает внутри Telegram: кнопка «Открыть» в группе команды или в чате с ботом.</span></div>`;
      $('#tabs').hidden = true; return;
    }
    try {
      [ME, META] = await Promise.all([api('/api/me'), api('/api/meta')]);
    } catch (e) {
      view.innerHTML = `<div class="empty"><b>${esc(e.message)}</b></div>`; $('#tabs').hidden = true; return;
    }
    if (!ME.fb) SUGGEST = SUGGEST_ALL.filter((x) => !/потратили в FB/.test(x)).concat(['Какой ROI по моим кампаниям за неделю?']);
    if (ME.web_version && MY_VERSION && ME.web_version !== MY_VERSION) {
      let done = '';
      try { done = sessionStorage.getItem('ktp.reloaded') || ''; sessionStorage.setItem('ktp.reloaded', ME.web_version); } catch (e) { /* ignore */ }
      if (done !== ME.web_version) { reloadLatestBuild(ME.web_version); return; }
    }
    const mb = $('#btn-menu'); mb.hidden = false; mb.textContent = initials(ME.user.first_name || ME.user.name);
    const sp = (tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param) || qs.get('start') || ME.start;
    const r = startRoute(sp);
    if (r && !location.hash) history.replaceState(null, '', '#' + r);
    render();
    refreshBadge();
    api('/api/ask/active').then((r) => (r.jobs || []).forEach((j) => Jobs.watch(j.job_id, j.conv_id, j.progress))).catch(() => {});
  }
  const bulka = window.KTPBulka?.({api, esc, F, empty, localTime, confirmBox, view, setTitle, getMe: () => ME});
  const activeRuleLaunch = () => ruleLaunchContext?.actor===providerKey() && current.name==='rulepresets' && current.arg==='launch' ? ruleLaunchContext : null;
  view.addEventListener('click',event=>{
    const context=activeRuleLaunch();
    if (context?.route.startsWith('launch/bulka') && event.target.closest('a[href="#launch"]')) {event.preventDefault();go(context.route);}
  });
  const rulePresets = window.KTPRulePresets ? window.KTPRulePresets({api:(path,opts)=>activeRuleLaunch() && path.startsWith('/api/fb/launch-rule-options?') ? activeRuleLaunch().request(path,opts) : api(path,opts), esc, $, $$, view, SCREENS,
    getMe: () => ME, getHandlers: () => handlers, setTitle, go, toast, confirmBox, pref, setPref, F,
    getLaunchDraft: () => {const draft=activeRuleLaunch()?.session.draft || L;return {campaign:draft.campaign,account:draft.account,ads:[...draft.ads]};},
    selectLaunchRule: (id) => {const from=activeRuleLaunch(),draft=from?.session.draft || L;draft.ruleVersion=String(id);draft.ruleCampaign=String(draft.campaign);if(from)from.session.save();else storeLaunchDraft();go(from?.route || 'launch');}}) : null;
  const winnerLaunches = window.KTPWinnerLaunches ? window.KTPWinnerLaunches({api, esc, $, view, SCREENS,
    getMe: () => ME, getHandlers: () => handlers, setTitle, go, toast, confirmBox, F}) : null;
  const campaignCopies = window.KTPCampaignCopies ? window.KTPCampaignCopies({api, esc, SCREENS,
    getMe: () => ME, getHandlers: () => handlers, setTitle, confirmBox, F}) : null;
  if (window.KTPAutorules) SCREENS.autorules = window.KTPAutorules({api, esc, $, $$, empty, technical, errorBanner,
    getMe: () => ME, getHandlers: () => handlers, setTitle, sheet, mainBtn});
  boot();
})();

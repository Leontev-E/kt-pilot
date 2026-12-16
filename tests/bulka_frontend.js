const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const origin = 'http://127.0.0.1:18796';
const web = path.resolve(__dirname, '../web');
let browser;
test.before(async () => { browser = await chromium.launch({headless: true}); });
test.after(async () => { if (browser) await browser.close(); });

async function fixture(t, width) {
  const page = await browser.newPage({viewport: {width, height: 900}});
  t.after(() => page.close());
  const issues = [], calls = [];
  page.on('pageerror', (e) => issues.push(e.message));
  const me = {team: 'QA', user: {id: 451, first_name: 'Тест', name: 'Тест', role: 'lead'},
    groups: [], can: {write: true, approve: true}, fb: true, fb_launch: true, bulka: true, write_enabled: true};
  const state = {profiles: [{id: 'con_qa', name: 'Профиль QA'}], mine: false, losePlan: true};
  let receipt;
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url()), pathname = url.pathname;
    if (url.origin !== origin) return route.abort();
    if (!pathname.startsWith('/api/')) {
      if (pathname === '/' || /^\/assets\/[\w-]+\.(js|css)$/.test(pathname)) {
        const name = pathname === '/' ? 'index.html' : pathname.slice(1);
        return route.fulfill({body: await fs.readFile(path.join(web, name)), contentType: {'.html':'text/html; charset=utf-8','.css':'text/css','.js':'application/javascript'}[path.extname(name)]});
      }
      return route.fulfill({status: 404});
    }
    const body = route.request().postDataJSON(), params = Object.fromEntries(url.searchParams);
    calls.push({path: pathname, method: route.request().method(), body, params});
    const reply = (json, status = 200) => route.fulfill({json, status});
    switch (pathname) {
      case '/api/me': return reply(me);
      case '/api/meta': return reply({metrics: [], dimensions: [], default_metrics: []});
      case '/api/reports': return reply({reports: []});
      case '/api/actions': return reply({actions: []});
      case '/api/ask/active': return reply({jobs: []});
      case '/api/fb/overview':
        if (state.oldReport) await state.oldReport;
        return reply({enabled: true, accounts: [], active: 0, total: 0});
      case '/api/fb/report': return reply({rows: [], count: 0, currencies: []});
      case '/api/fb/state': return reply({ok: false, reason: 'FB Tool временно недоступен'});
      case '/api/fb/bulka/accounts':
        return state.deny ? reply({error: 'У команды нет доступа'}, 403) : reply({accounts: state.profiles});
      case '/api/fb/bulka/report': return reply({rows: state.noStats ? [] : [{
        id: '234', name: 'Кампания QA', currency: 'EUR', spend: 9.5, fb_clicks: 71, leads_fb: 3, roi: 12,
      }], currencies: ['EUR'], total_spend: 9.5, synced_at: '2026-12-01T10:00:00Z'});
      case '/api/fb/bulka/refresh': return reply({ok:true});
      case '/api/fb/bulka/ad-accounts': return reply({can_claim: true, ad_accounts: [
        {id:'12345',name:'Кабинет QA',currency:'EUR',available:!state.mine,mine:state.mine,owned:state.mine,can_launch:state.mine,can_release:state.mine}]});
      case '/api/fb/bulka/cabinets/claim': state.mine = true; return reply({ok:true});
      case '/api/fb/bulka/cabinets/release': state.mine = false; return reply({ok:true});
      case '/api/fb/bulka/presets': return reply({presets:[{id:state.presetId || 'preset_qa',name:'Пресет QA',
        version:state.presetVersion || 3,objective:state.objective || 'OUTCOME_TRAFFIC'}]});
      case '/api/fb/bulka/launch/plan':
        if (state.preflightStatus) return reply({error:'Проверьте выбранный пресет'}, state.preflightStatus);
        if (state.loseBeforePlan) { state.loseBeforePlan = false; return route.abort('failed'); }
        receipt = {plan_id:'plan_qa',account:body.account,ad_accounts:body.ad_accounts,preset_id:body.preset_id,
          account_name:'Профиль QA',ad_account_names:{'12345':'Кабинет QA'},preset_name:'Пресет QA',
          runtime_overrides:body.runtime_overrides || {},delivery_status:'PAUSED',can_confirm:true,status:'prepared',valid:1,total:1};
        const missing=(state.required || []).filter((name)=>!receipt.runtime_overrides[name]);
        if (missing.length) Object.assign(receipt,{can_confirm:false,status:'rejected',missing_fields:missing,detail:'Заполните параметры пресета.'});
        if (state.losePlan) { state.losePlan = false; return route.abort('failed'); }
        return reply(receipt);
      case '/api/fb/bulka/launch/confirm':
        receipt = {...receipt, can_confirm:false, status:'submitted',job_id:'job_qa'};
        return reply(receipt);
      case '/api/fb/bulka/launch/plan_qa':
        return reply(state.limited ? {plan_id:'plan_qa',status:'submitted',limited:true,can_confirm:false} : receipt);
      default:
        if (pathname.startsWith('/api/fb/bulka/launch/by-request/')) return receipt ? reply(receipt) : reply({error:'План запуска не найден'},404);
        issues.push('Лишний запрос ' + pathname);
        return reply({error:'Неожиданный маршрут'}, 404);
    }
  });
  const open = (screen) => page.goto(origin + '/?dev=1#' + screen, {waitUntil:'domcontentloaded'});
  const callsTo = (suffix) => calls.filter((r) => r.path === '/api/fb/bulka/' + suffix);
  const shot = async (name) => {
    const dir = process.env.BULKA_UI_EVIDENCE_DIR;
    if (dir) { await fs.mkdir(dir, {recursive:true}); await page.screenshot({path:path.join(dir, width+'-'+name+'.png')}); }
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, 'Горизонтальная прокрутка');
  };
  return {page, state, me, issues, calls, callsTo, open, shot};
}

for (const width of [390,1440]) test(`источники, отчёт и восстановление запуска, ${width}px`, {timeout:45000}, async (t) => {
  const {page, state, me, issues, calls, callsTo, open, shot} = await fixture(t,width);
  let releaseOld;
  state.oldReport = new Promise((resolve) => { releaseOld = resolve; });
  await open('fb');
  const tool = page.getByRole('radio',{name:'FB Tool', exact:true}), bulka = page.getByRole('radio',{name:'Булка',exact:true});
  await tool.waitFor();
  assert.equal(await tool.isChecked(),true);
  await tool.focus();
  await page.keyboard.press('ArrowRight');
  await page.getByText('Кампания QA',{exact:true}).waitFor();
  releaseOld();
  assert.equal(await bulka.isChecked(),true);
  assert.equal(await bulka.evaluate((el) => el.parentElement.getBoundingClientRect().height >= 44),true);
  await Promise.all([page.waitForResponse((r) => r.url().includes('period=yesterday') && r.ok()),
    page.getByLabel('Период').selectOption('yesterday')]);
  await page.getByText('Кампания QA',{exact:true}).waitFor();
  assert.ok(callsTo('report').some((r) => r.params.account==='con_qa' && r.params.period==='yesterday'));
  assert.equal(calls.some((r) => r.path==='/api/fb/report'),false,'Поздний ответ FB Tool запустил запрос старого экрана');
  await shot('report');

  await page.evaluate(() => { location.hash='launch'; });
  await page.getByRole('button',{name:'Закрепить кабинет Кабинет QA'}).click();
  assert.deepEqual(callsTo('cabinets/claim')[0].body,{account:'con_qa',ad_account:'12345'});
  await page.getByRole('button',{name:'Снять закрепление кабинета Кабинет QA'}).click();
  await page.getByRole('button',{name:'Нет',exact:true}).click();
  assert.equal(callsTo('cabinets/release').length,0);
  await page.getByRole('checkbox',{name:/Кабинет QA/}).check();
  await page.getByLabel('Пресет Булки',{exact:true}).selectOption('preset_qa');
  await page.getByRole('button',{name:'Подготовить план'}).click();
  await page.getByText('Проверьте состояние запроса',{exact:true}).waitFor();
  assert.equal(callsTo('launch/plan').length,1);
  assert.equal(callsTo('launch/confirm').length,0);
  const planBody=callsTo('launch/plan')[0].body;
  assert.equal(planBody.account,'con_qa');
  assert.deepEqual(planBody.ad_accounts,['12345']);
  assert.equal(planBody.preset_id,'preset_qa');
  assert.equal(planBody.expected_template_version,3);
  assert.match(planBody.request_id,/^[\da-f-]{36}$/);

  await tool.check();
  await page.getByText('FBTool недоступен',{exact:true}).waitFor();
  await bulka.check();
  await page.getByRole('button',{name:'Подтвердить создание на паузе'}).waitFor();
  assert.equal(callsTo('launch/by-request/'+planBody.request_id).length,1);
  assert.equal(callsTo('launch/plan').length,1);
  assert.equal(await page.getByText('Кабинет QA (12345)',{exact:true}).count(),1);
  await shot('preview');
  await page.getByRole('button',{name:'Подтвердить создание на паузе'}).click();
  await page.getByText('job_qa',{exact:true}).waitFor();
  await page.reload({waitUntil:'domcontentloaded'});
  await page.getByText('job_qa',{exact:true}).waitFor();
  assert.deepEqual(callsTo('launch/confirm').map((r)=>r.body),[{plan_id:'plan_qa'}]);
  assert.ok(callsTo('launch/plan_qa').length);
  await shot('receipt');
  state.limited = true;
  await page.getByRole('button',{name:'Проверить состояние'}).click();
  await page.getByText('Доступ к кабинету изменился.',{exact:false}).waitFor();
  assert.equal(await page.getByText('Пресет QA',{exact:true}).count(),0);
  assert.equal(await page.evaluate(()=>localStorage.getItem('ktp.bulka.QA.451.launch').includes('preset_qa')),false);

  me.user.id = 452;
  await page.reload({waitUntil:'domcontentloaded'});
  await page.getByText('FBTool недоступен',{exact:true}).waitFor();
  assert.equal(await tool.isChecked(),true);
  assert.equal(await page.getByText('job_qa',{exact:true}).count(),0);
  assert.deepEqual(issues,[]);
});

for (const width of [390,1440]) test(`параметры пресета, отказ, исправление и проверка квитанции, ${width}px`, {timeout:45000}, async (t) => {
  const {page, state, me, issues, callsTo, open, shot} = await fixture(t,width);
  me.fb_launch = false;
  state.mine = true;
  state.losePlan = false;
  state.required = ['destination_url','page_id','media_ids'];
  const link='https://offer.example.org/landing?variant=qa';
  await open('launch');
  await page.getByRole('checkbox',{name:/Кабинет QA/}).check();
  await page.getByLabel('Пресет Булки',{exact:true}).selectOption('preset_qa');
  await page.getByLabel('Ссылка назначения',{exact:true}).fill('http://offer.example.org/');
  await page.getByRole('button',{name:'Подготовить план'}).click();
  assert.equal(await page.locator('#bulka-destination-url').getAttribute('aria-invalid'),'true');
  assert.equal(callsTo('launch/plan').length,0);
  await page.getByLabel('Ссылка назначения',{exact:true}).fill(link);
  await page.getByLabel('ID страницы Facebook',{exact:true}).fill('778899');
  await page.reload({waitUntil:'domcontentloaded'});
  await page.locator('#bulka-destination-url:visible').waitFor();
  assert.equal(await page.locator('#bulka-destination-url').inputValue(),link);
  assert.equal(await page.getByRole('checkbox',{name:/Кабинет QA/}).isChecked(),true);
  await page.getByRole('button',{name:'Подготовить план'}).click();
  await page.getByText('Запрос отклонён',{exact:true}).waitFor();
  assert.equal(await page.getByRole('button',{name:'Подтвердить создание на паузе'}).count(),0);
  await page.getByRole('button',{name:'Исправить параметры'}).click();
  await page.locator('#bulka-runtime:visible').waitFor();
  assert.equal(await page.locator('#bulka-page-id').inputValue(),'778899');
  assert.equal(await page.locator('#bulka-destination-url').inputValue(),link);
  assert.equal(await page.locator('#bulka-preset').inputValue(),'preset_qa');
  assert.equal(await page.locator('#bulka-media-ids').getAttribute('required'),'');
  await page.getByRole('button',{name:'Подготовить план'}).click();
  assert.equal(callsTo('launch/plan').length,1);
  await page.locator('#bulka-media-ids').fill('media_qa_1,\nmedia-qa-2');
  await shot('runtime-form');
  state.losePlan = true;
  await page.getByRole('button',{name:'Подготовить план'}).click();
  await page.getByText('Проверьте состояние запроса',{exact:true}).waitFor();
  await page.getByRole('button',{name:'Проверить состояние'}).click();
  await page.getByRole('button',{name:'Подтвердить создание на паузе'}).waitFor();
  const attempts = callsTo('launch/plan');
  assert.equal(attempts.length,2);
  assert.notEqual(attempts[0].body.request_id,attempts[1].body.request_id);
  assert.deepEqual(attempts[1].body.runtime_overrides,{destination_url:link,page_id:'778899',media_ids:['media_qa_1','media-qa-2']});
  assert.equal(await page.getByText(link,{exact:true}).count(),1);
  assert.equal(await page.getByText('778899',{exact:true}).count(),1);
  assert.equal(await page.getByText('media_qa_1, media-qa-2',{exact:true}).count(),1);
  assert.equal(callsTo('launch/confirm').length,0);
  await shot('runtime-preview');
  await page.getByRole('button',{name:'Подтвердить создание на паузе'}).click();
  await page.getByText('job_qa',{exact:true}).waitFor();
  assert.deepEqual(callsTo('launch/confirm').map((r)=>r.body),[{plan_id:'plan_qa'}]);
  assert.deepEqual(issues,[]);
});

test('пресет для приложения сохраняет выбранные реквизиты до подтверждения', {timeout:30000}, async (t) => {
  const {page, state, me, issues, callsTo, open} = await fixture(t,390);
  me.fb_launch = false;
  state.mine = true;
  state.losePlan = false;
  state.objective = 'OUTCOME_APP_PROMOTION';
  await open('launch');
  await page.getByRole('checkbox',{name:/Кабинет QA/}).check();
  await page.getByLabel('Пресет Булки',{exact:true}).selectOption('preset_qa');
  assert.equal(await page.locator('#bulka-app-fields').evaluate((el)=>el.open),true);
  await page.locator('#bulka-application-id').fill('445566');
  await page.locator('#bulka-object-store-url').fill('https://apps.apple.com/us/app/id12345678');
  await page.getByRole('button',{name:'Подготовить план'}).click();
  await page.getByRole('button',{name:'Подтвердить создание на паузе'}).waitFor();
  assert.deepEqual(callsTo('launch/plan')[0].body.runtime_overrides,
    {application_id:'445566',object_store_url:'https://apps.apple.com/us/app/id12345678'});
  assert.equal(await page.getByText('445566',{exact:true}).count(),1);
  assert.equal(callsTo('launch/confirm').length,0);
  assert.deepEqual(issues,[]);
});

test('после потери запроса подготовка сохраняет прежний идентификатор', {timeout:30000}, async (t) => {
  const {page, state, me, issues, callsTo, open} = await fixture(t,390);
  me.fb_launch = false;
  state.mine = true;
  state.loseBeforePlan = true;
  state.losePlan = false;
  await open('launch');
  await page.getByRole('checkbox',{name:/Кабинет QA/}).check();
  await page.getByLabel('Пресет Булки',{exact:true}).selectOption('preset_qa');
  await page.getByRole('button',{name:'Подготовить план'}).click();
  await page.getByRole('button',{name:'Проверить состояние'}).click();
  const retry=page.getByRole('button',{name:'Повторить подготовку с теми же параметрами'});
  await retry.waitFor();
  assert.equal(await page.getByRole('button',{name:'К выбору кабинетов'}).count(),0);
  await retry.click();
  await page.getByRole('button',{name:'Подтвердить создание на паузе'}).waitFor();
  const attempts = callsTo('launch/plan');
  assert.equal(attempts.length,2);
  assert.deepEqual(attempts[0].body,attempts[1].body);
  assert.equal(callsTo('launch/confirm').length,0);
  assert.deepEqual(issues,[]);
});

for (const status of [404, 409]) test(`после отказа ${status} и отсутствующей квитанции можно выбрать обновлённый пресет`, {timeout:30000}, async (t) => {
  const {page, state, me, issues, callsTo, open} = await fixture(t,390);
  me.fb_launch = false;
  state.mine = true;
  state.losePlan = false;
  state.preflightStatus = status;
  await open('launch');
  await page.getByRole('checkbox',{name:/Кабинет QA/}).check();
  await page.getByLabel('Пресет Булки',{exact:true}).selectOption('preset_qa');
  await page.getByRole('button',{name:'Подготовить план'}).click();
  await page.getByRole('button',{name:'Проверить состояние'}).click();
  await page.getByText('План не создан',{exact:true}).waitFor();
  assert.equal(await page.getByRole('button',{name:/Повторить подготовку/}).count(),0);
  assert.equal(callsTo('launch/plan').length,1);
  state.preflightStatus = 0;
  state.presetId = 'preset_updated';
  state.presetVersion = 4;
  await page.getByRole('button',{name:'К выбору кабинетов'}).click();
  await page.getByRole('checkbox',{name:/Кабинет QA/}).check();
  await page.getByLabel('Пресет Булки',{exact:true}).selectOption('preset_updated');
  await page.getByRole('button',{name:'Подготовить план'}).click();
  await page.getByRole('button',{name:'Подтвердить создание на паузе'}).waitFor();
  const attempts = callsTo('launch/plan');
  assert.equal(attempts.length,2);
  assert.notEqual(attempts[0].body.request_id,attempts[1].body.request_id);
  assert.equal(attempts[1].body.preset_id,'preset_updated');
  assert.equal(attempts[1].body.expected_template_version,4);
  assert.equal(callsTo('launch/confirm').length,0);
  assert.deepEqual(issues,[]);
});

test('выбор при пустых данных, отказе у провайдера и в однопровайдерных командах', {timeout:40000}, async (t) => {
  const {page, me, state, calls, open, issues} = await fixture(t,390);
  me.fb_launch = me.fb = false;
  state.profiles = [];
  await open('reports');
  await page.getByRole('link',{name:/Запуск через Булку/}).click();
  await page.getByText('Нет доступных профилей Булки',{exact:true}).waitFor();
  assert.equal(await page.getByRole('radio',{name:'Булка',exact:true}).isChecked(),true);
  assert.equal(await page.getByRole('radio',{name:'FB Tool',exact:true}).isDisabled(),true);
  assert.equal(calls.some((r)=>r.path==='/api/fb/state'),false);
  me.fb_launch = me.fb = true;
  state.deny = true;
  await page.reload({waitUntil:'domcontentloaded'});
  await page.getByRole('radio',{name:'Булка',exact:true}).check();
  await page.getByText('У команды нет доступа',{exact:true}).waitFor();
  await page.getByRole('radio',{name:'FB Tool',exact:true}).check();
  await page.getByText('FBTool недоступен',{exact:true}).waitFor();
  me.bulka = false;
  await page.reload({waitUntil:'domcontentloaded'});
  await page.getByText('FBTool недоступен',{exact:true}).waitFor();
  assert.equal(await page.locator('#fb-provider').isVisible(),false);
  assert.deepEqual(issues,[]);
});

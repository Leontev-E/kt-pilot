'use strict';
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const assert = require('node:assert/strict');
const {test} = require('node:test');

function fixture(api) {
  const source = fs.readFileSync(path.join(__dirname, '../web/assets/winner-launches.js'), 'utf8');
  const timers = new Map(), events = {}, handlers = {}, screens = {};
  let n = 0, html = '', live = true;
  const window = {addEventListener(name, fn) {events[name] = fn;}};
  const context = {window, location: {hash: '#winnerlaunch/task'}, Date, Intl, URLSearchParams,
    document: {visibilityState: 'visible'},
    setTimeout(fn) {const id = ++n; timers.set(id, fn); return id;},
    clearTimeout(id) {timers.delete(id);}};
  vm.createContext(context);
  vm.runInContext(source, context);
  window.KTPWinnerLaunches({api, SCREENS: screens, esc: s => String(s ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;'),
    getHandlers: () => handlers, setTitle() {}, getMe: () => ({can:{write:true}}),
    confirmBox: async () => true, F: {money:n => '$'+Number(n).toFixed(2), int:n => String(n)}});
  return {screens, handlers, timers, events, context,
    mount(value) {html = value; return true;}, alive: () => live,
    get html() {return html;}, leave() {live = false; context.location.hash = '#ai'; events.hashchange();},
    async fire() {const [id, fn] = [...timers].at(-1); timers.delete(id); await fn();}};
}
const tick = () => new Promise(r => setImmediate(r));
const job = overrides => ({id:'task',status:'preparing',campaign_id:135,campaign_name:'Test',
  due_samara:'2026-11-04T00:00:00+04:00',budget_total:40,candidates:[],campaigns:[],...overrides});

test('status screen escapes names and distinguishes scheduled creations from delivery', async () => {
  const calls = [];
  const e = fixture(async (url, opts) => {calls.push([url,opts]); return job({status:'scheduled',
    campaign_name:'<script>bad</script>', candidates:[{filename:'<img src=x>',profit:22,leads:4,sales:1,budget:10}],
    campaigns:[{campaign_id:'123',adset_id:'456',ad_id:'789',filename:'<img src=x>',budget:10,status:'ACTIVE'}]});});
  await e.screens.winnerlaunch('task',e.mount,e.alive);
  assert.ok(e.html.includes('&lt;script>bad&lt;/script>'));
  assert.ok(e.html.includes('&lt;img src=x>'));
  assert.ok(e.html.includes('по расписанию'));
  assert.ok(e.html.includes('показы'));
  assert.equal(e.timers.size,0);
  assert.equal(calls.length,1);
  assert.ok(!calls[0][1]?.method);
});

test('active status polling is bounded and stops immediately when leaving the route',async()=>{
  let reads=0;
  const e=fixture(async()=>{reads++;return job();});
  await e.screens.winnerlaunch('task',e.mount,e.alive);
  assert.equal(e.timers.size,1);
  await e.fire();
  assert.equal(reads,2);
  e.leave();
  assert.equal(e.timers.size,0);
  const other=fixture(async()=>job());
  await other.screens.winnerlaunch('task',other.mount,other.alive);
  for(let i=0;i<65&&other.timers.size;i++)await other.fire();
  assert.equal(other.timers.size,0);
  assert.ok(other.html.includes('Обновить'));
});

test('cancel requires a user click and repeated clicks never duplicate a POST',async()=>{
  let posts=0, finish;
  const pending=new Promise(resolve=>{finish=resolve;});
  const e=fixture(async(_,opts)=>{if(opts?.method==='POST'){posts++;await pending;return job({status:'cancelled'});}return job();});
  await e.screens.winnerlaunch('task',e.mount,e.alive);
  assert.equal(posts,0);
  const button={disabled:false};
  const first=e.handlers.winnercancel({},button);await tick();
  await e.handlers.winnercancel({},button);
  assert.equal(posts,1);
  finish();await first;
  assert.equal(e.timers.size,0);
  assert.ok(e.html.includes('отменено'));
});

test('an unknown cancellation result disables POST retries until a fresh status read',async()=>{
  let posts=0;
  const e=fixture(async(_,opts)=>{if(opts?.method==='POST'){posts++;throw new Error('Disconnected');}return job();});
  await e.screens.winnerlaunch('task',e.mount,e.alive);
  await e.handlers.winnercancel({}, {disabled:false});
  await e.handlers.winnercancel({}, {disabled:false});
  assert.equal(posts,1);
  assert.ok(e.html.includes('Обновите статус'));
  assert.equal(e.timers.size,0);
});

test('a pending read cannot replace a newer route with a stale job',async()=>{
  let finish;
  const e=fixture(()=>new Promise(resolve=>{finish=resolve;}));
  const opening=e.screens.winnerlaunch('task',e.mount,e.alive);
  e.leave();finish(job());await opening;
  assert.equal(e.html,'');
  assert.equal(e.timers.size,0);
});

test('missing cabinet, rule and budget choices are readable without creating advertising',async()=>{
  let reads=0;
  const e=fixture(async()=>{reads++;return job({status:'needs_input',missing:['Выберите кабинет'],choices:{
    cabinets:[{id:'123',name:'<Cabinet>'}],rules:[{id:'rule-1',name:'<Rules>'}],budget_range:[5,30]}});});
  await e.screens.winnerlaunch('task',e.mount,e.alive);
  assert(e.html.includes('&lt;Cabinet>'));assert(e.html.includes('&lt;Rules>'));
  assert(e.html.includes('123'));assert(e.html.includes('rule-1'));
  assert(e.html.includes('$5.00'));assert(e.html.includes('$30.00'));
  assert.equal(reads,1);assert.equal(e.timers.size,0);
});

test('guarded schedule explains the paused parent and required fresh ROI check',async()=>{
  const e=fixture(async()=>job({status:'scheduled',source_guarded:true,
    campaigns:[{campaign_id:'123',adset_id:'456',ad_id:'789',filename:'file.jpg',budget:10,status:'guarded'}]}));
  await e.screens.winnerlaunch('task',e.mount,e.alive);
  assert(e.html.includes('на паузе'));
  assert(e.html.includes('свежий ROI'));
  assert(e.html.includes('сервер должен работать'));
  assert(e.html.includes('72 часа'));
  assert(e.html.includes('Ожидает проверки ROI перед стартом'));
  assert(!e.html.includes('Время запуска сохранено в Meta. Модерация'));
});

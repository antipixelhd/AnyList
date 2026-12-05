import test from 'node:test';
import assert from 'node:assert/strict';
import {mountGameBannerSettings} from '../src/lib/game-banner-settings.ts';

const primary = 'https://cdn.example/primary';
const first = 'https://cdn.example/first';
const second = 'https://cdn.example/second';
const pin = 'https://cdn.example/pin';
const key = 'game-banner:viewer:7';
const turn = () => new Promise(resolve => setImmediate(resolve));
const ready = {backdrop: primary, background_status: {state: 'ready'}};
const cycle = {...ready, banners: [first, second], cycle_banners: [first, second]};
const response = data => ({ok: true, json: async () => data});

function fixture(t, saved = {}) {
  const stored = new Map(Object.entries(saved));
  const localStorage = {getItem: name => stored.get(name), setItem: (name, value) => stored.set(name, value)};
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', {configurable: true, value: localStorage});
  t.after(() => previous ? Object.defineProperty(globalThis, 'localStorage', previous) : delete globalThis.localStorage);
  const handlers = {}, controls = {};
  for (const name of ['animated', 'cycle']) {
    controls[name] = {dataset: {bannerSetting: name}, closest: () => null,
      addEventListener: (_name, listener) => { handlers[name] = listener; }};
  }
  const root = {dataset: {}, addEventListener: (name, listener) => { handlers[name] = listener; },
    querySelectorAll: () => Object.values(controls), querySelector: () => null};
  function mount(initial = ready, mobile = false, viewer = 'viewer') {
    const controller = new AbortController(), output = [];
    t.after(() => controller.abort());
    const banner = mountGameBannerSettings(root, 7, viewer, controller.signal, data => output.push(data), mobile, initial);
    return {controller, output, banner};
  }
  return {mount, stored, localStorage, controls,
    toggle(name, checked) { controls[name].checked = checked; handlers[name](); },
    pin(url) { handlers['anylist:banner-pinned']({detail: {url}}); }};
}

test('the write response changes a ready pin and restores the prepared primary without a GET', t => {
  const read = t.mock.method(globalThis, 'fetch');
  const f = fixture(t);
  const {output} = f.mount();
  f.pin(pin);
  f.pin(null);
  assert.deepEqual(output.map(data => data.backdrop), [primary, pin, primary]);
  assert.equal(read.mock.callCount(), 0);
});

test('a pending default can still acquire the preferred image', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response({...ready, backdrop: first}));
  const {output} = fixture(t).mount({...ready, background_status: {state: 'pending'}});
  await turn();
  assert.equal(output.at(-1).backdrop, first);
  assert.equal(read.mock.callCount(), 1);
});

test('gallery intent shares a request and retains the returned rows', async t => {
  let finish;
  const read = t.mock.method(globalThis, 'fetch', () => new Promise(resolve => { finish = resolve; }));
  const {banner, output} = fixture(t).mount({...ready, pinned_banner: pin});
  assert.equal(read.mock.callCount(), 0);
  const pending = banner.load();
  assert.equal(banner.load(), pending);
  finish(response({...cycle, pinned_banner: pin}));
  await pending;
  assert.deepEqual(output.at(-1).banners, [first, second]);
  await banner.load();
  assert.equal(read.mock.callCount(), 1);
});

test('the first cycling read supplies bounded references to the next visit', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response(cycle));
  const f = fixture(t, {[key]: '{"cycle":true}'});
  const cold = f.mount();
  await turn();
  cold.controller.abort();
  const warm = f.mount();
  assert.equal(read.mock.callCount(), 1);
  assert.equal(cold.output.at(-1).backdrop, first);
  assert.equal(warm.output.at(-1).backdrop, second);
  f.pin(pin);
  f.pin(null);
  assert.equal(warm.output.at(-1).backdrop, second);
  assert.equal(read.mock.callCount(), 1);
  assert.equal(f.stored.get(key + ':position:false'), '0');
});

test('legacy off overrides survive shared defaults and view switching', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response(cycle));
  const f = fixture(t, {'game-banner:viewer:defaults': '{"cycle":true,"animated":true}', [key]: '{"animated":false,"cycle":false}'});
  f.mount();
  assert.equal(f.controls.animated.checked, false);
  assert.equal(f.controls.cycle.checked, false);
  f.toggle('cycle', true);
  await turn();
  assert.equal(f.stored.get(key), '{"animated":false}');
  assert.equal(f.stored.get('game-banner:viewer:defaults'), '{"animated":true,"cycle":true}');
  assert.equal(read.mock.calls[0].arguments[0].endsWith('?animated=false'), true);
  f.mount(ready, false, 'another');
  assert.equal(f.controls.cycle.checked, false);
  assert.equal(read.mock.callCount(), 1);
});

test('mobile cycles the prepared IGDB URLs even when the desktop prefers animation', async t => {
  const read = t.mock.method(globalThis, 'fetch');
  const f = fixture(t, {[key]: '{"animated":true,"cycle":true}'});
  const {banner, output} = f.mount({...ready, scenes: [first, second]}, true);
  assert.equal(output.at(-1).backdrop, first);
  await banner.load();
  assert.deepEqual(output.at(-1).banners, [first, second]);
  assert.equal(read.mock.callCount(), 0);
});

test('a late acquisition cannot replace a successful pin write', async t => {
  let finish;
  t.mock.method(globalThis, 'fetch', () => new Promise(resolve => { finish = resolve; }));
  const f = fixture(t, {[key]: '{"cycle":true}'});
  const {output} = f.mount();
  f.pin(pin);
  finish(response(cycle));
  await turn();
  assert.deepEqual(output.map(data => data.backdrop), [pin]);
});

test('a removed cached asset is skipped and a new source binding needs fresh references', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response(cycle));
  const f = fixture(t, {[key]: '{"cycle":true}'});
  const a = f.mount({...ready, seed: {binding: '2:10'}});
  await turn();
  const b = f.mount({...ready, seed: {binding: '2:10'}});
  assert.equal(read.mock.callCount(), 1);
  b.banner.forget(second);
  a.controller.abort(); b.controller.abort();
  const c = f.mount({...ready, seed: {binding: '2:10'}});
  assert.equal(c.output.at(-1).backdrop, first);
  assert.equal(read.mock.callCount(), 1);
  f.mount({...ready, seed: {binding: '2:11'}});
  await turn();
  assert.equal(read.mock.callCount(), 2);
});

test('a failed optional request keeps the prepared primary available', async t => {
  t.mock.method(globalThis, 'fetch', async () => { throw Error('offline'); });
  const f = fixture(t, {[key]: '{"cycle":true}'});
  const {output} = f.mount();
  await turn();
  assert.equal(output.at(-1).backdrop, primary);
});

test('a pending first optional choice never requests the provisional primary before the retry', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  let pending = true;
  t.mock.method(globalThis, 'fetch', async () => response(pending
    ? {backdrop: primary, background_status: {state: 'deferred', retry_after: 2}} : cycle));
  const {output} = fixture(t, {[key]: '{"cycle":true}'}).mount();
  await turn();
  assert.deepEqual(output, []);
  pending = false;
  t.mock.timers.tick(2000);
  await turn();
  assert.deepEqual(output.map(data => data.backdrop), [first]);
});

test('a provider outage displays the prepared primary during the retry cooldown', async t => {
  t.mock.method(globalThis, 'fetch', async () => response({backdrop: primary,
    background_status: {state: 'deferred', error: 'unavailable', retry_after: 60}}));
  const {output} = fixture(t, {[key]: '{"animated":true}'}).mount();
  await turn();
  assert.equal(output.at(-1).backdrop, primary);
});

test('a fresh shared animation starts with an empty browser cache and ignores an older browser miss', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response({...ready, banners: []}));
  const f = fixture(t, {[key]: '{"animated":true}'});
  const seed = {binding: '2:10'};
  const staleBrowser = f.mount({...ready, seed});
  await turn();
  assert.equal(staleBrowser.output.at(-1).backdrop, primary);
  const current = f.mount({...ready, seed: {...seed, animation: first, until: Date.now()+60_000}});
  assert.equal(current.output.at(-1).backdrop, first);
  assert.equal(read.mock.callCount(), 1);
  current.banner.forget(first);
  const recovered = f.mount({...ready, seed: {...seed, animation: first, until: Date.now()+60_000}});
  assert.equal(recovered.output.at(-1).backdrop, primary);
  assert.equal(read.mock.callCount(), 1);
});

test('first hydration of a missing Steam binding starts animation directly', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response({...cycle, backdrop: first}));
  const f = fixture(t, {[key]: '{"animated":true}'});
  const {banner, output} = f.mount({...ready, seed: {binding: '2:'}, primaryPending: true});
  assert.equal(read.mock.callCount(), 0);
  assert.deepEqual(output, []);
  banner.updatePrimary({...ready, game_banner: {binding: '2:10'}});
  await turn();
  assert.deepEqual(output.map(data => data.backdrop), [first]);
  assert.equal(read.mock.calls[0].arguments[0].endsWith('?animated=true'), true);
});

test('animation plus cycling uses the cycle list and verified empty results use the prepared static', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response(cycle));
  const f = fixture(t, {[key]: '{"animated":true,"cycle":true}'});
  const seed = {binding: '2:10', until: Date.now()+60_000};
  const {output} = f.mount({...ready, seed: {...seed, animation: first}});
  await turn();
  assert.equal(output.at(-1).backdrop, first);
  assert.equal(read.mock.callCount(), 1);
  const empty = f.mount({...ready, seed: {...seed, animation: null}});
  assert.equal(empty.output.at(-1).backdrop, primary);
  assert.equal(read.mock.callCount(), 1);
});

test('switching to cycling after a failed shared animation can acquire an eligible alternate', async t => {
  const read = t.mock.method(globalThis, 'fetch', async () => response(cycle));
  const f = fixture(t, {[key]: '{"animated":true}'});
  const {banner, output} = f.mount({...ready, seed: {binding: '2:10', animation: first, until: Date.now()+60_000}});
  banner.forget(first);
  f.toggle('cycle', true);
  await turn();
  assert.equal(read.mock.callCount(), 1);
  assert.equal(output.at(-1).backdrop, second);
});

test('late gallery fallback fills an empty banner and preserves an available animation', async t => {
  t.mock.method(globalThis, 'fetch', async () => response({background_status: {state: 'unavailable'}}));
  const f = fixture(t, {[key]: '{"animated":true}'});
  const missing = f.mount({});
  await turn();
  missing.banner.updateFallback(primary);
  assert.equal(missing.output.at(-1).backdrop, primary);
  const selected = f.mount({seed: {binding: '2:10', animation: first, until: Date.now()+60_000}});
  selected.banner.updateFallback(primary);
  assert.deepEqual(selected.output.map(data => data.backdrop), [first]);
});

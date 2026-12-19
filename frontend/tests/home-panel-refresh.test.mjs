import assert from 'node:assert/strict';
import test from 'node:test';
import {createHomePanelRefresh} from '../src/lib/home-panel-refresh.ts';

function fixture(t) {
  const controller = new AbortController();
  const replacements = [];
  const commits = [];
  const parsed = {sidebar: 'fresh'};
  let busy = false, calls = 0, finish, revision=0;
  const originalDocument = globalThis.document;
  globalThis.document = {createElement(tag) {
    assert.equal(tag, 'template');
    return {content: parsed, set innerHTML(html) { assert.equal(html, '<aside>fresh</aside>'); }};
  }};
  t.after(() => { globalThis.document = originalDocument; });
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    calls++;
    assert.equal(url, '/partials/home-sidebar'); assert.equal(options.cache, 'no-store');
    assert.equal(options.signal, controller.signal);
    assert.equal(options.headers['X-AnyList-Home-Sidebar'], 'screen:upcoming:games:2');
    const status = await new Promise(resolve => { finish = resolve; });
    return new Response(status === 204 ? null : '<aside>fresh</aside>', {status:status ?? 200, headers:{'content-type':'text/html'}});
  });
  const refresh = createHomePanelRefresh({signal:controller.signal, isBusy:()=>busy, getRevision:()=>revision,
    getValidator:()=> 'screen:upcoming:games:2', replace:(fresh,afterCommit)=>{replacements.push(fresh); commits.push(afterCommit);}});
  return {controller, replacements, commits, parsed, refresh, setBusy:value=>{busy=value;}, advance:()=>{revision++;},
    finish:status=>finish(status), calls:()=>calls};
}

test('concurrent structural refreshes share one request and replace only the supplied panel', async t => {
  const f = fixture(t);
  const first = f.refresh(), second = f.refresh();
  assert.equal(f.calls(), 1);
  f.finish(); await Promise.all([first, second]);
  assert.deepEqual(f.replacements, [f.parsed]);
});

test('a departing page cannot be overwritten by a late response', async t => {
  const f = fixture(t); const pending = f.refresh();
  f.controller.abort(); f.finish(); await pending;
  assert.deepEqual(f.replacements, []);
  await f.refresh(); assert.equal(f.calls(), 1);
});

test('pending progress writes prevent both starting and applying refreshes', async t => {
  const f = fixture(t); f.setBusy(true); await f.refresh(); assert.equal(f.calls(), 0);
  f.setBusy(false); const pending = f.refresh(); f.setBusy(true); f.finish(); await pending;
  assert.deepEqual(f.replacements, []);
});

test('a write completed during a refresh queues a coalesced read after discarding the old snapshot',async t=>{
  const f=fixture(t);const old=f.refresh();
  f.setBusy(true);f.advance();f.setBusy(false);
  const fresh=f.refresh(), shared=f.refresh(true);
  assert.equal(f.calls(),1);
  f.finish();await old;
  assert.deepEqual(f.replacements,[]);
  assert.equal(f.calls(),2);
  f.finish();await Promise.all([fresh,shared]);
  assert.deepEqual(f.replacements,[f.parsed]);
  assert.deepEqual(f.commits,[true]);
});

test('an unchanged snapshot leaves the mounted sidebar alone',async t=>{
  const f=fixture(t);const pending=f.refresh();f.finish(204);await pending;
  assert.deepEqual(f.replacements,[]);
});

test('a failed refresh leaves the mounted sidebar alone and can be retried', async t => {
  t.mock.method(console,'debug',()=>{});
  const f=fixture(t);const failed=f.refresh(true);f.finish(503);await failed;
  assert.deepEqual(f.replacements,[]);
  const retry=f.refresh();f.finish();await retry;
  assert.deepEqual(f.replacements,[f.parsed]);
});

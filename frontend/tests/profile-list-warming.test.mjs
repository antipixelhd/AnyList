import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {test} from 'node:test';
import {runInNewContext} from 'node:vm';

const source = readFileSync(new URL('../src/lib/virtual-profile-list.ts', import.meta.url), 'utf8');
const admission = source.slice(source.indexOf('  function requestIndex('), source.indexOf('  async function warmIndex('));

function fixture(size, connection = {}) {
  const requested = [];
  const context = {
    navigator: {connection}, root: {dataset: {statusCounts: JSON.stringify({planning: size})}},
    signal: {aborted: false}, panel: {}, panelActive: () => true,
    warming: undefined, warmTimer: undefined, warmAttempts: 0, indexDisabled: false, indexRequested: false,
    editorStore: {hasPendingWrites: () => false}, index: {ready: false},
    query: new URLSearchParams(),
    setTimeout: (callback, delay) => requested.push([callback, delay]),
  };
  runInNewContext(stripTypeScriptTypes(admission), context);
  return {context, requested};
}

test('list hydration and synthetic input do not request the entire index', () => {
  const {context, requested} = fixture(11);
  context.queueWarm();
  context.requestIndex({isTrusted: false});
  assert.equal(requested.length, 0);
  context.requestIndex({isTrusted: true});
  context.queueWarm();
  assert.equal(requested.length, 1);
  assert.equal(requested[0][1], 1000);
});

test('resident title filters skip the index request and another sort can upgrade after intent', () => {
  const {context, requested} = fixture(11);
  context.index = {ready: true, resident: true};
  context.requestIndex({isTrusted: true});
  assert.equal(requested.length, 0);
  context.query.set('sort', 'progress');
  context.queueWarm();
  assert.equal(requested.length, 1);
});

test('filter interaction keeps empty, oversized and data-saving lists on windows', () => {
  for (const {context, requested} of [fixture(0), fixture(10001), fixture(11, {saveData: true})]) {
    context.requestIndex({isTrusted: true});
    assert.equal(requested.length, 0);
  }
});

test('year input previews only a locally supported query and release submits the selection', () => {
  const submit = source.slice(source.indexOf('  function submit('), source.indexOf('  function resetFiltersOnReturn('));
  const resets = [];
  const context = {
    URLSearchParams, form: {}, FormData: class extends Array {constructor(){super(['year', '2024']);}},
    profileListQuery: values=>values, adapter: {}, defaultSort: 'title', root: {dataset: {}},
    index: {resident: true, select: ()=>({ids: []})}, checkedAt: 0, profileRefreshAge: 1,
    residentListFresh: ()=>false, query: new URLSearchParams(), previewingYear: false,
    searchTimer: undefined, clearTimeout(){}, preview: {hide(){}}, controls: {sync(){}},
    reset: ()=>resets.push(context.previewingYear),
  };
  runInNewContext(stripTypeScriptTypes(submit), context);
  context.submit(undefined, true);
  context.residentListFresh = ()=>true;
  context.index.select = ()=>null;
  context.submit(undefined, true);
  assert.deepEqual(resets, []);
  context.submit();
  context.index.select = ()=>({ids: []});
  context.submit(undefined, true);
  assert.equal(context.query.get('year'), '2024');
  context.submit();
  assert.deepEqual(resets, [false, true, false]);
});

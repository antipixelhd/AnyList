import assert from 'node:assert/strict';
import test from 'node:test';
import {BROWSE_FACET_TTL, browseResultTtl, createBrowseCache, createBrowseSharedRequests, clearStoredBrowseCache, waitForBrowseRequest, waitWithBrowsePreview} from '../src/lib/browse-cache.ts';

test('local grid results publish during debounce and obsolete replies are ignored', async () => {
  for (const path of ['browse?q=Alien', 'games/browse?q=Alien']) {
    const owner = new AbortController(), rows = [];
    const pending = waitWithBrowsePreview(300, owner.signal, path, async url => {
      rows.push(url);
      return {results:['Alien']};
    }, results => rows.push(...results));
    await Promise.resolve();
    assert.deepEqual(rows,[path+'&preview=true','Alien']);
    owner.abort();
    await assert.rejects(pending,{name:'AbortError'});
    const next = new AbortController();
    const stale = waitWithBrowsePreview(300, next.signal, path, async () => ({results:['old']}), () => rows.push('old'));
    next.abort();
    await assert.rejects(stale,{name:'AbortError'});
    assert.equal(rows.includes('old'),false);
  }
});

test('expanded searches, pagination and unsupported filters skip speculative reads', async () => {
  const reads = [];
  for (const suffix of ['unfiltered=true','cursor=abc','timeline=true','provider=8','status=released','cinema=1','min_metacritic=70']) {
    await waitWithBrowsePreview(1,new AbortController().signal,'browse?q=Alien&'+suffix,
      async url => {reads.push(url);return {results:[]};},()=>{});
  }
  assert.deepEqual(reads,[]);
});

test('stable browse selections outlive release-sensitive views without crossing a UTC date boundary', () => {
  const midday = Date.UTC(2026, 9, 27, 12);
  assert.equal(browseResultTtl('browse?sort=popular', midday), 60 * 60_000);
  assert.equal(browseResultTtl('browse/sections?media_type=movie', midday), 30 * 60_000);
  assert.equal(browseResultTtl('browse?sort=upcoming', Date.UTC(2026, 9, 27, 23, 50)), 10 * 60_000);
  assert.equal(BROWSE_FACET_TTL, 6 * 60 * 60_000);
});

test('reloads reuse only the same viewer’s unexpired results and invalidation removes them', () => {
  let now = 0;
  const data = new Map();
  const storage = {getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key)};
  const cache = viewer => createBrowseCache(() => now, 100, 2, {storage, name: 'results', viewer});
  cache('alice').set('filtered', {results: ['one']});
  assert.deepEqual(cache('alice').get('filtered'), {results: ['one']});
  assert.equal(cache('bob').get('filtered'), undefined);
  now = 80;
  const reloaded = cache('alice');
  reloaded.set('filtered', reloaded.get('filtered'), false);
  now = 100;
  assert.equal(cache('alice').get('filtered'), undefined);
  now = 101;
  cache('alice').set('filtered', {results: ['two']});
  clearStoredBrowseCache(storage);
  assert.equal(cache('alice').get('filtered'), undefined);
});

test('unavailable session storage does not break browsing', () => {
  const storage = {getItem() { throw Error('unavailable'); }, setItem() { throw Error('unavailable'); }, removeItem() { throw Error('unavailable'); }};
  const cache = createBrowseCache(undefined, undefined, undefined, {storage, name: 'results', viewer: 'alice'});
  cache.set('one', {results: [1]});
  assert.deepEqual(cache.get('one'), {results: [1]});
  clearStoredBrowseCache(storage);
});

test('results saved before Upcoming honored exclusions are discarded while facets are retained', () => {
  const data = new Map([
    ['anylist:browse:v2:results', JSON.stringify({viewer: 'alice', entries: [
      ['browse?sort=upcoming', {value: {results: ['excluded title']}, expires: 100}],
    ]})],
    ['anylist:browse:v2:facets', JSON.stringify({viewer: 'alice', entries: [
      ['facets', {value: {genres: ['Drama']}, expires: 100}],
    ]})],
  ]);
  const storage = {getItem: key => data.get(key) ?? null, setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key)};
  const results = createBrowseCache(() => 0, 100, 2, {storage, name: 'results', viewer: 'alice'});
  const facets = createBrowseCache(() => 0, 100, 2, {storage, name: 'facets', viewer: 'alice'});
  assert.equal(results.get('browse?sort=upcoming'), undefined);
  assert.equal(data.has('anylist:browse:v2:results'), false);
  assert.deepEqual(facets.get('facets'), {genres: ['Drama']});
});

test('queries and pages cache independently, expire, and remain bounded', () => {
  let now = 0;
  const cache = createBrowseCache(() => now, 100, 2);
  const movies = {results: ['movie']}, series = {results: ['series']};
  cache.set('movies?page=1', movies);
  cache.set('series?page=1', series);
  assert.equal(cache.get('movies?page=1'), movies);
  assert.equal(cache.get('movies?q=Tenet'), undefined);
  cache.set('movies?page=2', {results: ['next']});
  assert.equal(cache.get('series?page=1'), undefined); // Least recently used.
  assert.equal(cache.get('movies?page=1'), movies);
  now = 100;
  assert.equal(cache.get('movies?page=1'), undefined);
  assert.equal(cache.get('movies?page=2'), undefined);
  assert.equal(createBrowseCache().get('movies?page=1'), undefined); // Another page/viewer.
});

test('cached item state stays editable without resetting cache expiry on reads', () => {
  let now = 0;
  const cache = createBrowseCache(() => now, 100);
  cache.set('movie', {results: [{score: null}]});
  now = 80;
  for (const response of cache.values()) response.results[0].score = 9;
  assert.equal(cache.get('movie').results[0].score, 9);
  now = 100;
  assert.equal(cache.get('movie'), undefined);
});

test('rapid search input aborts the debounce before a stale request can start', async t => {
  t.mock.timers.enable({apis: ['setTimeout']});
  const controller = new AbortController();
  const pending = waitForBrowseRequest(220, controller.signal);
  controller.abort();
  await assert.rejects(pending, {name: 'AbortError'});
  const active = waitForBrowseRequest(220, new AbortController().signal);
  t.mock.timers.tick(220);
  await active;
});

test('switching away and back reuses one pending Browse request and keeps its result', async () => {
  let calls = 0;
  let finish;
  const lifetime = new AbortController();
  const results = new Map();
  const shared = createBrowseSharedRequests(() => {
    calls++;
    return new Promise(resolve => { finish = resolve; });
  }, (key, value) => results.set(key, value), lifetime.signal);
  const first = new AbortController();
  const abandoned = shared.consume('browse/sections?media_type=movie', first.signal);
  first.abort();
  await assert.rejects(abandoned, {name: 'AbortError'});
  const resumed = shared.consume('browse/sections?media_type=movie', new AbortController().signal);
  finish({sections: ['movie']});
  assert.deepEqual(await resumed, {sections: ['movie']});
  await Promise.resolve();
  assert.equal(calls, 1);
  assert.deepEqual(results.get('browse/sections?media_type=movie'), {sections: ['movie']});
  lifetime.abort();
});

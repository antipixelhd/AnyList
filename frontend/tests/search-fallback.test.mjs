import assert from 'node:assert/strict';
import test from 'node:test';
import {createSearchExpansion, shouldBroadenSearch, broadSearchParams, quickBroadenParams} from '../src/lib/search-fallback.ts';
import {readQuickTitles, quickSearchRequests, createQuickSearchReader} from '../src/lib/quick-search-data.ts';

const empty = {results: [], has_more: false};
const values = () => new URLSearchParams({q: 'Specific title', media_type: 'movie', sort: 'popular', genres: '18', region: 'DE'});

test('only an exhausted healthy text search can broaden; empty discovery and explicit filters stay intact', () => {
  const input = values();
  assert.equal(shouldBroadenSearch(input, empty), true);
  assert.equal(shouldBroadenSearch(input, {...empty, partial: true}), true);
  for (const data of [{...empty, has_more: true}, {...empty, notice: 'Provider unavailable'},
    {...empty, verification_pending: true}, {results: [1]}]) assert.equal(shouldBroadenSearch(input, data), false);
  assert.equal(shouldBroadenSearch(new URLSearchParams(), empty), false);
  input.set('cursor', 'curated-cursor'); input.set('source', 'remote'); input.set('page', '6');
  const broad = broadSearchParams(input);
  assert.deepEqual([...broad], [...new URLSearchParams({q: 'Specific title', media_type: 'movie', sort: 'popular', genres: '18', region: 'DE', page: '1', unfiltered: 'true'})]);
  assert.equal(shouldBroadenSearch(broad, empty), false);
});

test('automatic browse expansion lasts through pagination but resets on every query/filter/type/layout change', () => {
  for (const [name, value] of [['q', 'New title'], ['media_type', 'series'], ['genres', '35'],
    ['region', 'US'], ['sort', 'title'], ['view', 'timeline'], ['provider', '8'], ['min_score', '8']]) {
    const state = createSearchExpansion(), input = values();
    state.activate(input);
    const next = broadSearchParams(input); next.set('page', '2'); next.set('cursor', 'next');
    assert.equal(state.forSearch(next), true);
    next.set(name, value);
    assert.equal(state.forSearch(next), false, name);
    assert.equal(state.forSearch(input), false, 'returning does not restore an old override');
  }
});

test('empty Upcoming text searches retry with the same release selection in Movies and Series', () => {
  for (const mediaType of ['movie', 'series']) {
    for (const selector of ['sort', 'status']) {
      const input = values();
      input.set('media_type', mediaType);
      input.set(selector, 'upcoming');
      assert.equal(shouldBroadenSearch(input, empty), true);
      assert.equal(broadSearchParams(input).get(selector), 'upcoming');
      input.delete('q');
      assert.equal(shouldBroadenSearch(input, empty), false);
    }
  }
});

test('explicit return to curated results suppresses another automatic retry for that context', () => {
  const state = createSearchExpansion(), input = values();
  state.activate(input); state.suppress(input);
  assert.equal(state.forSearch(input), false);
  assert.equal(state.allowed(input), false);
  input.set('genres', '35');
  assert.equal(state.allowed(input), true);
});

function fixture(responder) {
  const calls = [];
  const controller = new AbortController();
  const reader = createQuickSearchReader(new AbortController().signal, async url => {
    const params = new URL(url, 'https://anylist.test').searchParams;
    const call = {
      type: params.get('media_type'),
      broad: params.get('broaden') === 'true',
      unfiltered: params.get('unfiltered') === 'true',
      q: params.get('q'),
    };
    calls.push(call);
    return {ok: true, json: () => responder(call)};
  });
  return {
    calls,
    controller,
    run: (query = 'Specific title', combined = true, shouldBroaden, unfiltered = false) =>
      readQuickTitles(
        quickSearchRequests(query, undefined, true, true, true, unfiltered),
        controller.signal,
        reader.read,
        combined,
        shouldBroaden,
      ),
  };
}

test('quick search auto-broadening relaxes floors via broaden=true without turning off category exclusions', async () => {
  const f = fixture(({type, broad}) => ({...empty, results: broad ? [type] : []}));
  assert.deepEqual(await f.run(), {movie: ['movie'], series: ['series'], failed: 0, incomplete: false});
  assert.deepEqual(f.calls.map(row => row.broad), [false, false, true, true]);
  assert.ok(f.calls.every(row => !row.unfiltered), 'auto-broadening never sets unfiltered=true');
  assert.equal(f.calls.length, 4, 'people/studio requests are not retried');
  const params = quickBroadenParams(new URLSearchParams({q: 'Doomsday', media_type: 'series', unfiltered: 'true', page: '3'}));
  assert.equal(params.get('broaden'), 'true');
  assert.equal(params.get('unfiltered'), null);
  assert.equal(params.get('page'), '1');
});

test('explicit Show all passes unfiltered=true to movies, series, and contributors without a redundant retry', async () => {
  const requests = quickSearchRequests('Countdown to Doomsday', 'DE', true, true, true, true);
  for (const request of requests) {
    const params = new URL(request.url, 'https://anylist.test').searchParams;
    if (request.kind === 'game') assert.equal(params.get('unfiltered'), null);
    else assert.equal(params.get('unfiltered'), 'true', request.kind);
  }
  const f = fixture(() => empty);
  assert.deepEqual(await f.run('Countdown to Doomsday', false, undefined, true), {movie: [], series: [], failed: 0, incomplete: false});
  assert.equal(f.calls.length, 2, 'explicit Show all does not trigger a second auto-broadening pass');
  assert.ok(f.calls.every(row => row.unfiltered && !row.broad));
});

test('movie/series opt-out skips the entire fallback batch while Games and shared contributors remain independent',async()=>{
  const requests=quickSearchRequests('Elden R',undefined,false,true);
  assert.deepEqual(requests.map(request=>request.kind),['game','contributors','contributors']);
  const result=await readQuickTitles(requests,new AbortController().signal,async()=>assert.fail('Disabled movie/series provider invoked'));
  assert.deepEqual(result,{movie:[],series:[],failed:0,incomplete:false});
});

test('movie/series broadening never requests Games or changes its query or access boundary',async()=>{
  const requests=quickSearchRequests('Elden R','DE',true,true),calls=[];
  const game=requests.find(request=>request.kind==='game');
  await readQuickTitles(requests,new AbortController().signal,async(request,signal,publish)=>{
    assert.ok(['movie','series'].includes(request.kind));calls.push(request.url);publish(empty);
  });
  assert.equal(calls.length,4);
  assert.equal(game.url,'/api/proxy/tracking/games/search?q=Elden+R');
  assert.ok(calls.every(url=>new URL(url,'https://anylist.test').searchParams.get('region')==='DE'));
});

test('one curated hit prevents broadening in both combined and separate-tab modes, and sibling hits also prevent broadening', async () => {
  const f = fixture(({type, broad}) => ({...empty, results: type === 'series' || broad ? [type] : []}));
  assert.deepEqual(await f.run(), {movie: [], series: ['series'], failed: 0, incomplete: false});
  assert.equal(f.calls.length, 2);
  assert.deepEqual(await f.run('Specific title', false), {movie: [], series: ['series'], failed: 0, incomplete: false});
  assert.equal(f.calls.length, 2, 'cached curated pair reused without broadening empty movie tab');
  const siblingHit = fixture(({broad}) => ({...empty, results: broad ? ['broad'] : []}));
  assert.deepEqual(await siblingHit.run('Elden Ring', false, () => false), {movie: [], series: [], failed: 0, incomplete: false});
  assert.equal(siblingHit.calls.length, 2, 'game/contributor hits prevent title auto-broadening');
});

test('failed, pending and unscanned curated scopes are never treated as a verified negative', async () => {
  for (const reason of ['failure', 'notice', 'pending', 'has_more']) {
    const f = fixture(({type}) => {
      if (type === 'movie') return empty;
      if (reason === 'failure') throw new Error('Offline');
      return {...empty, ...(reason === 'notice' ? {notice: 'Unavailable'} :
        reason === 'pending' ? {verification_pending: true} : {has_more: true})};
    });
    const result = await f.run();
    assert.equal(result.failed, reason === 'failure' ? 1 : 0);
    assert.equal(result.incomplete, reason !== 'failure');
    assert.equal(f.calls.length, 2, reason);
  }
});

test('aborting during the hidden retry cannot return stale expanded results', async () => {
  const releases = [];
  const f = fixture(({broad}) => broad ? new Promise(resolve => releases.push(resolve)) : empty);
  const pending = f.run();
  for (let attempt = 0; releases.length < 2 && attempt < 20; attempt++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(releases.length, 2);
  f.controller.abort();
  const rejected = assert.rejects(pending, {name: 'AbortError'});
  releases.forEach(resolve => resolve({results: ['old query']}));
  await rejected;
});

test('new quick search terms always start curated and cannot inherit the old expansion', async () => {
  const f = fixture(({q, broad}) => ({...empty, results: q === 'Next title' || broad ? [q] : []}));
  await f.run();
  const result = await f.run('Next title');
  assert.deepEqual(result.movie, ['Next title']);
  assert.deepEqual(f.calls.slice(-2).map(row => row.broad), [false, false]);
});

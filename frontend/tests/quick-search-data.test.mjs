import assert from 'node:assert/strict';
import test from 'node:test';
import {quickSearchRequests,rankCombinedMedia,createQuickTitleBatch,createQuickSearchReader,quickSearchBrowseHref,quickSearchTabOrder,availableQuickSearchTabs,resolvedQuickSearchTab,steppedQuickSearchTab,mergeContributorResults,readQuickSearch} from '../src/lib/quick-search-data.ts';

test('quick-search category links preserve the trimmed query on the matching Browse route', () => {
  assert.equal(quickSearchBrowseHref('all', '  Dune & Co  '), '/browse?q=Dune+%26+Co');
  assert.equal(quickSearchBrowseHref('movie', 'Dune & Co'), '/browse?type=movie&q=Dune+%26+Co');
  assert.equal(quickSearchBrowseHref('series', 'Dune & Co'), '/browse?type=series&q=Dune+%26+Co');
  assert.equal(quickSearchBrowseHref('game', 'Dune & Co'), '/browse/games?q=Dune+%26+Co');
  assert.equal(quickSearchBrowseHref('people', 'Dune & Co'), '/browse/staff?q=Dune+%26+Co');
  assert.equal(quickSearchBrowseHref('studio', 'Dune & Co'), '/browse/studios?q=Dune+%26+Co');
  assert.equal(quickSearchBrowseHref('all', '  '), '/browse');
});

test('local preview is immediate, scoped to enabled domains and discarded after cancellation or invalidation',async()=>{
  const calls = [];
  const lifetime = new AbortController();
  const reader = createQuickSearchReader(lifetime.signal, async url => {
    calls.push(new URL(url, 'https://example.test'));
    return {ok:true, json:async()=>({people:[{name:'Tom Hanks'}]})};
  });
  const current = new AbortController();
  const read = (games=false) => reader.preview('Tom & Co', true, games, current.signal);
  const first = read();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].searchParams.get('q'), 'Tom & Co');
  assert.equal(calls[0].searchParams.get('games'), 'false');
  assert.deepEqual(await first, await read());
  assert.equal(calls.length, 1);
  await reader.preview('Tom & Co', true, false, current.signal, 'contributors');
  assert.equal(calls[1].searchParams.get('area'), 'contributors');
  await reader.preview('Tom & Co', true, true, current.signal, 'all');
  assert.equal(calls[2].searchParams.get('area'), 'all');
  const late = read(true);
  reader.clear();
  assert.equal(await late, undefined);
  const cancelled = read();
  current.abort();
  assert.equal(await cancelled, undefined);
  assert.equal(calls.length, 5);
  lifetime.abort();
  assert.equal(await reader.preview('Tom', true, true, new AbortController().signal), undefined);
});

test('active search generations are shared by sections and isolated between windows',async()=>{
  const calls=[];
  const fetcher=async(url,options)=>{calls.push([new URL(url,'https://example.test'),options]);return {ok:true,json:async()=>({results:[],partial:true})};};
  const reader=createQuickSearchReader(new AbortController().signal,fetcher);
  const signal=new AbortController();
  const requests=quickSearchRequests('Beyond Two').filter(r=>r.kind==='contributors');
  await Promise.all(requests.map(r=>reader.read(r,signal.signal,()=>{})));
  assert.equal(calls[0][0].searchParams.get('search_id'),calls[1][0].searchParams.get('search_id'));
  assert.equal(calls[0][0].searchParams.get('search_generation'),calls[1][0].searchParams.get('search_generation'));
  signal.abort();
  assert.equal(calls[2][1].method,'DELETE');
  await reader.read(requests[0],new AbortController().signal,()=>{});
  assert.equal(calls[3][0].searchParams.get('search_generation'),'2');
  const other=createQuickSearchReader(new AbortController().signal,fetcher);
  await other.read(requests[0],new AbortController().signal,()=>{});
  assert.notEqual(calls[3][0].searchParams.get('search_id'),calls[4][0].searchParams.get('search_id'));
});

test('category completion publishes even when rows and overall verification are unchanged',async()=>{
  const states=[{people:true,studio:true},{people:false,studio:true}];
  let calls=0;const seen=[];
  const signal=new AbortController();
  await readQuickSearch({kind:'contributors',url:'/people'},signal.signal,data=>{
    seen.push(data.section_pending);if(seen.length===2)signal.abort();
  },async()=>({ok:true,json:async()=>({results:[],verification_pending:true,section_pending:states[calls++]})}),async()=>{});
  assert.deepEqual(seen,states);
});

test('contributor discovery follows enabled domains instead of revealing hidden game studios',()=>{
  for(const [movies,games,domain] of [[true,true,'all'],[true,false,'movies_series'],[false,true,'game']]){
    const requests=quickSearchRequests('Supergiant',undefined,movies,games).filter(row=>row.kind==='contributors');
    assert.equal(requests.length,2);
    for(const request of requests)assert.equal(new URL(request.url,'https://example.test').searchParams.get('work_domain'),domain);
  }
});

test('movie/series opt-out rejects title fan-out and title tabs together, retaining shared people search',()=>{
  const requests=quickSearchRequests('Troy',undefined,false,false);
  assert.equal(requests.length,2);assert.ok(requests.every(request=>request.kind==='contributors'));
  const counts={all:1,movie:1,series:0,people:2,studio:0};
  const order=quickSearchTabOrder(true,false,false);
  assert.deepEqual(order,['people','studio']);
  assert.deepEqual(availableQuickSearchTabs(order, counts, new Set(['all','game'])),['people']);
});

test('warm titles reuse private dialog cache until expiry, invalidation or unmount',async()=>{
  let calls=0, now=0;
  const lifetime=new AbortController(), query=new AbortController();
  const fetcher=async()=>({ok:true,json:async()=>({results:[++calls]})});
  const reader=createQuickSearchReader(lifetime.signal,fetcher,()=>now);
  const request={kind:'movie',url:'/movie?q=below&region=DE'};
  const rows=[];
  await reader.read(request,query.signal,data=>rows.push(data.results));
  await reader.read(request,query.signal,data=>rows.push(data.results));
  assert.deepEqual(rows,[[1],[1]]);
  await reader.read({...request,url:'/movie?q=below&region=US'},query.signal,()=>{});
  assert.equal(calls,2);
  now=60001;
  await reader.read(request,query.signal,()=>{});
  assert.equal(calls,3);
  reader.clear();
  await reader.read(request,query.signal,()=>{});
  assert.equal(calls,4);
  lifetime.abort();
  await reader.read(request,query.signal,()=>assert.fail('unmounted reader must not publish'));
  const other=createQuickSearchReader(new AbortController().signal,fetcher,()=>now);
  await other.read(request,query.signal,()=>{});
  assert.equal(calls,5);
});

test('invalidated in-flight responses cannot refill the title cache',async()=>{
  let release, calls=0;
  const reader=createQuickSearchReader(new AbortController().signal,async()=>{
    calls++;
    if(calls===1)await new Promise(resolve=>release=resolve);
    return {ok:true,json:async()=>({results:[]})};
  });
  const request={kind:'series',url:'/series?q=war'}, signal=new AbortController().signal;
  const pending=reader.read(request,signal,()=>{});
  reader.clear();release();await pending;
  await reader.read(request,signal,()=>{});
  assert.equal(calls,2);
});

test('search cache stays bounded, skips degraded results and retains completed contributors',async()=>{
  let calls=0;
  const reader=createQuickSearchReader(new AbortController().signal,async url=>({ok:true,json:async()=>{
    calls++;
    return {results:[],...(url.includes('degraded')?{notice:'Local matches only'}:{})};
  }}));
  const signal=new AbortController().signal;
  for(let i=0;i<41;i++)await reader.read({kind:'movie',url:`/movie?q=${i}`},signal,()=>{});
  await reader.read({kind:'movie',url:'/movie?q=0'},signal,()=>{});
  assert.equal(calls,42);
  for(const request of [{kind:'movie',url:'/degraded'},{kind:'contributors',url:'/people'}]){
    await reader.read(request,signal,()=>{});
    await reader.read(request,signal,()=>{});
  }
  assert.equal(calls,45);
});

test('combined title ordering publishes once after both categories settle in either order', () => {
  for (const first of ['movie', 'series']) {
    const settle = createQuickTitleBatch();
    const second = first === 'movie' ? 'series' : 'movie';
    assert.equal(settle(first, [{title:first, search_rank:1}]), undefined);
    const batch = settle(second, [{title:second, search_rank:2}]);
    assert.deepEqual(rankCombinedMedia(batch.movie, batch.series).map(row => row.title), [second, first]);
    assert.equal(settle(first, [{title:'late replacement'}]), undefined);
    assert.equal(batch[first][0].title, first);
  }
});

test('a failed title source settles empty rather than suppressing the successful category', () => {
  const settle = createQuickTitleBatch();
  assert.equal(settle('series', [{title:'Below'}]), undefined);
  assert.deepEqual(settle('movie'), {movie:[], series:[{title:'Below'}]});
});

test('pending contributor evidence renders immediately and refreshes only its own request',async()=>{
  const values=[],requests=[];
  const fetcher=async url=>{requests.push(url);return {ok:true,json:async()=>({verification_pending:requests.length<2,results:{studio:[requests.length]}})};};
  const pause=async()=>{assert.equal(values.length,1);};
  await readQuickSearch({kind:'contributors',url:'/studios'},new AbortController().signal,data=>values.push(data.results.studio),fetcher,pause);
  assert.deepEqual(values,[[1],[2]]);
  assert.deepEqual(requests,['/studios','/studios']);
});

test('healthy verification continues past twenty reads and cancels on query change',async()=>{
  const controller=new AbortController();let calls=0;
  const updates=[];
  const fetcher=async()=>({ok:true,json:async()=>({results:{actor:['saved']},verification_pending:++calls<25})});
  await readQuickSearch({kind:'contributors',url:'/people'},controller.signal,data=>updates.push(data),fetcher,async()=>{});
  assert.equal(calls,25);
  assert.equal(updates.at(-1).verification_pending,false);
  assert.ok(updates.every(data=>!data.partial));
  calls=0;
  await readQuickSearch({kind:'contributors',url:'/studios'},controller.signal,()=>controller.abort(),fetcher);
  assert.equal(calls,1);
});

test('cold people can settle after the old seven-second polling window',async()=>{
  let calls=0;const updates=[];
  await readQuickSearch({kind:'contributors',url:'/people'},new AbortController().signal,data=>updates.push(data),
    async()=>({ok:true,json:async()=>({results:{actor:++calls>=8?['verified person']:[]},verification_pending:calls<8})}),async()=>{});
  assert.equal(calls,8);
  assert.deepEqual(updates.at(-1).results.actor,['verified person']);
  assert.equal(updates.at(-1).verification_pending,false);
});

test('long retry deadlines preserve usable results without inventing a failure',async()=>{
  let calls=0;const updates=[],delays=[];
  await readQuickSearch({kind:'contributors',url:'/people'},new AbortController().signal,data=>updates.push(data),
    async()=>({ok:true,json:async()=>({results:{actor:['existing person']},verification_pending:++calls<2,retry_after:60})}),
    async(_signal,delay)=>{delays.push(delay);});
  assert.deepEqual(delays,[60000]);
  assert.equal(calls,2);
  assert.ok(updates.every(data=>!data.partial));
  assert.deepEqual(updates.at(-1).results.actor,['existing person']);
});

test('real provider partial results and transport failures remain failures',async()=>{
  const updates=[];
  await readQuickSearch({kind:'contributors',url:'/people'},new AbortController().signal,data=>updates.push(data),
    async()=>({ok:true,json:async()=>({results:{actor:['saved']},partial:true,verification_pending:false})}));
  assert.equal(updates[0].partial,true);
  await assert.rejects(readQuickSearch({kind:'contributors',url:'/people'},new AbortController().signal,()=>{},async()=>({ok:false})),/Search unavailable/);
});

test('query cancellation aborts a scheduled verification deadline',async()=>{
  const controller=new AbortController();let calls=0;
  const pending=readQuickSearch({kind:'contributors',url:'/people'},controller.signal,()=>queueMicrotask(()=>controller.abort()),
    async()=>{calls++;return {ok:true,json:async()=>({verification_pending:true,retry_after:60})};});
  await assert.rejects(pending);
  assert.equal(calls,1);
});

test('a transient verification poll failure keeps published results and resumes with backoff', async () => {
  const updates = [], delays = [];
  let calls = 0;
  await readQuickSearch({kind:'contributors',url:'/people'},new AbortController().signal,data=>updates.push(data),async()=>{
    calls++;
    if (calls === 2) return {ok:false,status:503};
    if (calls === 3) throw new TypeError('Failed to fetch');
    return {ok:true,json:async()=>({results:{actor:['saved']},verification_pending:calls===1})};
  },async (_signal, delay) => delays.push(delay));
  assert.deepEqual(delays,[1500,1500,3000]);
  assert.deepEqual(updates.map(update=>update.results.actor),[['saved'],['saved']]);
  assert.equal(updates.at(-1).verification_pending,false);
});

test('repeated verification failures stop after two retries', async () => {
  let calls = 0;
  await assert.rejects(readQuickSearch({kind:'contributors',url:'/people'},new AbortController().signal,()=>{},async()=>{
    if (++calls > 1) return {ok:false,status:503};
    return {ok:true,json:async()=>({results:{actor:['saved']},verification_pending:true})};
  },async()=>{}),/Search unavailable/);
  assert.equal(calls,4);
});

test('desktop searches both media types and all contributors without duplicating people requests',()=>{
  const requests=quickSearchRequests('James & Co');
  assert.deepEqual(requests.map(row=>row.kind),['movie','series','game','contributors','contributors']);
  const params=new URL(requests[3].url,'https://anylist.test').searchParams;
  assert.equal(params.get('q'),'James & Co');assert.equal(params.get('kind'),'people');
  assert.equal(params.get('group_people'),'true');
  assert.equal(new URL(requests[4].url,'https://anylist.test').searchParams.get('kind'),'studio');
});

test('independent studio verification never erases people, regardless of response order',()=>{
  for(const order of [['studio','people'],['people','studio']]){
    let values={people:[],studio:[]};
    for(const scope of order)values=mergeContributorResults(values,scope==='studio'?{studio:['DC']}:{people:['Actor','Director']},scope);
    assert.deepEqual(values,{people:['Actor','Director'],studio:['DC']});
  }
});
test('mobile tabs share the same simultaneous media and contributor requests',()=>{
  const requests=quickSearchRequests('James');
  assert.deepEqual(requests.map(row=>row.kind),['movie','series','game','contributors','contributors']);
  assert.deepEqual(requests.slice(3).map(row=>new URL(row.url,'https://anylist.test').searchParams.get('kind')),['people','studio']);
});
test('combined movie and series results follow shared relevance instead of alternating types',()=>{
  const movies=[{title:'War movie',search_rank:305},{title:'War stories',search_rank:210}];
  const series=[{title:'War series',search_rank:314},{title:'War report',search_rank:208}];
  assert.deepEqual(rankCombinedMedia(movies,series).map(row=>row.title),
    ['War series','War movie','War stories','War report']);
});
test('enabled sections start together and leave as their sources settle empty',()=>{
  const counts={all:3,movie:1,series:2,people:2,studio:0};
  const combined=quickSearchTabOrder(true);
  assert.deepEqual(availableQuickSearchTabs(combined, {}, new Set(combined)),['all','game','people','studio']);
  assert.deepEqual(availableQuickSearchTabs(combined, counts, new Set(['studio'])),['all','people','studio']);
  assert.deepEqual(availableQuickSearchTabs(combined, counts, new Set()),['all','people']);
  assert.deepEqual(availableQuickSearchTabs(quickSearchTabOrder(false), counts, new Set()),['movie','series','people']);
});

test('separate mobile lists navigate movies and series independently through loading and empty results',()=>{
  const empty={all:0,movie:0,series:0,people:0,studio:0};
  const order=quickSearchTabOrder(false);
  assert.deepEqual(order,['movie','series','game','people','studio']);
  assert.deepEqual(availableQuickSearchTabs(order, empty, new Set(['movie','series'])),['movie','series']);
  const counts={...empty,all:2,series:2,people:1};
  const available=availableQuickSearchTabs(order, counts, new Set());
  assert.deepEqual(available,['series','people']);
  assert.equal(resolvedQuickSearchTab('movie',available),'series');
  assert.equal(steppedQuickSearchTab('series',available,1),'people');
  assert.equal(steppedQuickSearchTab('people',available,1),'series');
  assert.equal(resolvedQuickSearchTab('series',availableQuickSearchTabs(quickSearchTabOrder(true),counts,new Set())),'all');
});

test('mobile navigation removes empty tabs, recovers selection, and wraps through available results',()=>{
  const counts={all:0,movie:0,series:0,people:2,studio:1};
  const order=quickSearchTabOrder(true);
  const available=availableQuickSearchTabs(order, counts, new Set());
  assert.deepEqual(available,['people','studio']);
  assert.deepEqual(availableQuickSearchTabs(order, counts, new Set(['all'])),['all','people','studio']);
  assert.equal(resolvedQuickSearchTab('all',available),'people');
  assert.equal(steppedQuickSearchTab('people',available,-1),'studio');
  assert.equal(steppedQuickSearchTab('studio',available,1),'people');
  assert.equal(steppedQuickSearchTab('people',['people'],1),null);
  assert.equal(resolvedQuickSearchTab('studio',[]),'all');
});


test('completed empty contributor results are cached and invalidation immediately restores discovery', async () => {
  let calls=0, now=0;
  const reader=createQuickSearchReader(new AbortController().signal,async()=>{
    calls++;return {ok:true,json:async()=>({results:{studio:[]},verification_pending:false})};
  },()=>now);
  const request={kind:'contributors',url:'/studio?q=obscure'}, signal=new AbortController().signal;
  await reader.read(request,signal,()=>{});
  await reader.read(request,signal,()=>{});
  assert.equal(calls,1);
  now=60001;
  await reader.read(request,signal,()=>{});
  assert.equal(calls,2);
  reader.clear();
  await reader.read(request,signal,()=>{});
  assert.equal(calls,3);
});

test('unchanged contributor rows publish completion so pending responses never become a false terminal cache', async () => {
  let calls=0;
  const updates=[];
  await readQuickSearch({kind:'contributors',url:'/studio'},new AbortController().signal,
    data=>updates.push(data.verification_pending),async()=>({ok:true,json:async()=>({results:{studio:[]},verification_pending:++calls===1})}),async()=>{});
  assert.deepEqual(updates,[true,false]);
});

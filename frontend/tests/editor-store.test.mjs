import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import test from 'node:test';
import {commitDetailHero,nextDetailHero,publishDetailArtwork} from '../src/lib/detail-hero.ts';
import {artworkIdentity} from '../src/lib/responsive-artwork.ts';
import {rememberGameHero} from '../src/lib/game-hero-choice.ts';

const source = readFileSync(new URL('../src/lib/editor-store.ts', import.meta.url), 'utf8')
  .replace("'./detail-artwork.ts'", JSON.stringify(new URL('../src/lib/detail-artwork.ts', import.meta.url).href))
  .replace("'./game-hero-choice.ts'", JSON.stringify(new URL('../src/lib/game-hero-choice.ts', import.meta.url).href))
  .replace("'./decoded-artwork.ts'", JSON.stringify(new URL('../src/lib/decoded-artwork.ts', import.meta.url).href))
  .replace("'./responsive-artwork'", JSON.stringify(new URL('../src/lib/responsive-artwork.ts', import.meta.url).href))
  .replace("'./date-time'", JSON.stringify(new URL('../src/lib/date-time.ts', import.meta.url).href));
const {EditorStore} = await import(`data:text/javascript;base64,${Buffer.from(stripTypeScriptTypes(source)).toString('base64')}`);
const turn = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => { let resolve, reject; const promise = new Promise((yes,no) => {resolve=yes;reject=no;}); return {promise,resolve,reject}; };
const draft = () => ({id:null,tmdb_id:123,type:'movie',title:'Film',poster:'/poster.jpg',backdrop:'/backdrop.jpg',entry:null,editor_library:{available:true,desired:false}});

test('series intent preparation shares a cold read and reuses its ready cache',async()=>{
  const pending=deferred(),calls=[];
  const store=new EditorStore((path)=>{calls.push(path);return pending.promise;});
  const signal=new AbortController().signal;
  const one=store.prepareSeries(42,signal),two=store.prepareSeries(42,signal);
  const summary={ready:true,revision:'first',seasons:[{season_number:1,episodes:[]}]};
  pending.resolve(summary);
  assert.equal(await one,summary);assert.equal(await two,summary);
  assert.equal(await store.prepareSeries(42,signal),summary);
  assert.deepEqual(calls,['entry/42/series-editor']);
});

test('an intent read cannot overwrite the series summary returned by a newer write',async()=>{
  const cold=deferred(),current={ready:true,revision:'new',seasons:[]};
  const store=new EditorStore((path,options)=>options?.method==='PATCH'
    ?Promise.resolve({id:42,status:'watching',progress:2,series_editor:current}):cold.promise);
  const title=store.seed({...draft(),id:42,type:'series',entry:{status:'watching',progress:1}});
  const warming=store.prepareSeries(42,new AbortController().signal);
  await store.write(title,{progress:2});
  cold.resolve({ready:true,revision:'old',seasons:[]});
  assert.equal(await warming,current);
  assert.equal(store.cachedSeries(42),current);
});

test('series preparation waits for a pending write instead of issuing a stale read',async()=>{
  const write=deferred(),calls=[];
  const summary={ready:true,revision:'saved',seasons:[]};
  const store=new EditorStore((path,options)=>{calls.push([path,options?.method]);return write.promise;});
  store.scope('one');
  const title=store.seed({...draft(),id:42,type:'series',entry:{status:'watching',progress:1}});
  const saving=store.write(title,{progress:2});
  const prepared=store.prepareSeries(42,new AbortController().signal);
  await turn();assert.equal(calls.length,1);
  write.resolve({id:42,status:'watching',progress:2,series_editor:summary});
  await saving;assert.equal(await prepared,summary);assert.equal(calls.length,1);
  store.scope('two');assert.equal(store.cachedSeries(42),undefined);
});

test('series preparation cannot publish an in-flight private summary after account changes',async()=>{
  const pending=deferred();
  const store=new EditorStore(()=>pending.promise);
  store.scope('one');
  const prepared=store.prepareSeries(42,new AbortController().signal);
  store.scope('two');
  pending.resolve({ready:true,revision:'private-one',seasons:[]});
  await assert.rejects(prepared,{name:'AbortError'});
  assert.equal(store.cachedSeries(42),undefined);
});

test('external saves and changed page seeds invalidate prepared series state',async()=>{
  let revision=0;
  const store=new EditorStore(async()=>({ready:true,revision:String(++revision),seasons:[]}));
  store.seed({...draft(),id:42,type:'series',entry:{status:'watching',progress:1}});
  const signal=new AbortController().signal;
  await store.prepareSeries(42,signal);
  store.acceptSaved({id:42,status:'watching',progress:2});
  assert.equal(store.cachedSeries(42),undefined);
  await store.prepareSeries(42,signal);
  store.seed({...draft(),id:42,type:'series',entry:{status:'watching',progress:3}});
  assert.equal(store.cachedSeries(42),undefined);
  assert.equal((await store.prepareSeries(42,signal)).revision,'3');
});

const gameState = (id=7, extra={}) => ({subject:{kind:'game',catalogue_id:id},title:'Game',image_url:'/game.jpg',
  game_class:'game',listed:false,status:null,revision:null,favorite:false,...extra});
const gameTitle = state => ({id:state.subject.catalogue_id,subject:state.subject,type:'game',title:state.title,
  poster:state.image_url,game_class:state.game_class,base_work_id:state.base_work_id,game_state:state,
  entry:state.listed?state:null,favorite:state.favorite});

test('lightweight details retain cached list-editor progress without waiting for episode rows',()=>{
  const store=new EditorStore(async()=>{});
  const title=store.seed({id:42,tmdb_id:99,type:'series',title:'Series',progress_positions:['S1E1','S1E2','S1E3'],
    entry:{status:'watching',progress:2,released_episodes:3,season_position:'S1E2'}});
  store.seed({id:42,tmdb_id:99,type:'series',title:'Series',episodes_loaded:false,seasons:[],
    entry:{status:'watching',progress:2}});
  assert.equal(title.entry.released_episodes,3);
  assert.equal(title.entry.season_position,'S1E2');
  assert.deepEqual(title.progress_positions,['S1E1','S1E2','S1E3']);
  store.seed({id:42,tmdb_id:99,type:'series',title:'Series',entry:{status:'watching',progress:1}});
  assert.equal(title.entry.released_episodes,3);
  assert.equal(title.entry.season_position,undefined,'a changed progress must not retain its older position');
  store.seed({id:42,tmdb_id:99,type:'series',title:'Series',entry:null});
  assert.equal(title.entry,null,'removed membership must still clear private state');
});

test('detail artwork publishing keeps colliding game/movie identities and pending tracking separate',async()=>{
  const pending=deferred(),calls=[];
  const store=new EditorStore(path=>{calls.push(path);return pending.promise;});
  const movie=store.seed({...draft(),id:7,entry:{score:6,status:'completed'}});
  const game=store.seed(gameTitle(gameState(7,{listed:true,status:'playing',score:8,revision:1})));
  const write=store.write(game,{score:9});
  publishDetailArtwork(store,{id:7,type:'game'},{poster:'/game-cover.jpg',backdrop:'/game-fallback.jpg'});
  assert.equal(game.entry.score,9);assert.equal(game.backdrop,'/game-fallback.jpg');assert.equal(game.poster,'/game-cover.jpg');
  assert.equal(movie.poster,'/poster.jpg');assert.equal(movie.backdrop,'/backdrop.jpg');assert.equal(movie.entry.score,6);
  publishDetailArtwork(store,{id:7,type:'movie'},{backdrop:'/movie-fallback.jpg'});
  assert.equal(movie.backdrop,'/movie-fallback.jpg');assert.equal(game.backdrop,'/game-fallback.jpg');
  await turn();pending.resolve(gameState(7,{listed:true,status:'playing',score:9,revision:2}));await write;
  assert.deepEqual(calls,['games/entries/7']);assert.equal(game.backdrop,'/game-fallback.jpg');
});

test('hero recovery skips failed image identities across sizes and stops when alternatives are exhausted',()=>{
  const asset=size=>`https://images.igdb.com/igdb/image/upload/t_${size}/ar123.jpg`;
  const alternative='https://images.igdb.com/igdb/image/upload/t_thumb/ar456.jpg';
  const failed=new Set([artworkIdentity(asset('1080p'))]);
  assert.equal(nextDetailHero([undefined,asset('thumb'),asset('720p'),alternative],failed),alternative);
  failed.add(artworkIdentity(alternative));assert.equal(nextDetailHero([asset('thumb'),alternative],failed),undefined);
});

test('game catalogue ids cannot collide with legacy Media ids across reads writes or artwork',async()=>{
  const calls=[];
  const store=new EditorStore(async(path,options)=>{
    calls.push([path,options]);
    if(path==='games/works/7')return gameState();
    if(path==='games/entries/7')return gameState(7,{listed:true,status:'playing',revision:1});
    throw new Error('Unexpected request '+path);
  });
  const movie=store.seed({...draft(),id:7,entry:{status:'watching',progress:4}});
  const game=await store.loadSubject({kind:'game',catalogue_id:7});
  assert.equal(store.find(7),movie);
  assert.equal(await store.load(7),movie);
  assert.equal(store.findSubject({kind:'game',catalogue_id:7}),game);
  store.updateArtwork(7,{poster:'/movie-choice.jpg'});
  assert.equal(game.poster,'/game.jpg');
  store.updateSubjectArtwork({kind:'game',catalogue_id:7},{poster:'/game-choice.jpg'});
  assert.equal(movie.poster,'/movie-choice.jpg');
  await store.write(game,{status:'playing'});
  assert.equal(game.entry.status,'playing');
  assert.equal(movie.entry.status,'watching');
  assert.equal(movie.entry.progress,4);
  store.acceptSaved({id:7,status:'completed'});
  assert.equal(game.entry.status,'playing');
  assert.equal(movie.entry.status,'completed');
  assert.deepEqual(calls.map(([path])=>path),['games/works/7','games/entries/7']);
});

test('queued game writes use committed revisions and preserve completed status during hours updates',async()=>{
  const pending=deferred();const calls=[];
  const store=new EditorStore(async(path,options)=>{
    const body=JSON.parse(options.body);calls.push({path,body});
    if(calls.length===1)return pending.promise;
    return gameState(7,{listed:true,status:'completed',revision:3,total_seconds:7200,completion_seconds:3600});
  });
  const title=store.seed(gameTitle(gameState(7,{listed:true,status:'completed',revision:1,total_seconds:3600,completion_seconds:3600})));
  const score=store.write(title,{score:9});
  const hours=store.write(title,{total_seconds:7200});
  assert.equal(title.entry.status,'completed');
  assert.equal(title.entry.completion_seconds,3600);
  await turn();pending.resolve(gameState(7,{listed:true,status:'completed',revision:2,total_seconds:3600,completion_seconds:3600,score:9}));
  await Promise.all([score,hours]);
  assert.deepEqual(calls.map(c=>c.body.revision),[1,2]);
  assert.ok(calls.every(c=>c.path==='games/entries/7'));
  assert.equal(title.entry.total_seconds,7200);
});

test('game achievement summaries update optimistically, preserve zero and roll back failed writes',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const original={mode:'percentage',percentage:40,count:null,total:null,exact_count:7};
  const title=store.seed(gameTitle(gameState(7,{listed:true,status:'completed',revision:1,achievements:original})));
  const write=store.write(title,{achievement_mode:'percentage',achievement_percentage:0});
  assert.equal(title.entry.achievements.percentage,0);
  assert.equal(title.entry.achievements.exact_count,7);
  assert.equal(original.percentage,40);
  await turn();pending.reject(new Error('Retry save'));
  await assert.rejects(write,/Retry save/);
  assert.equal(title.entry.achievements.percentage,40);
  assert.equal(title.entry.achievements.mode,'percentage');
});

test('unlisted expansion editor uses retained revision without creating an independent entry',async()=>{
  const calls=[];const store=new EditorStore(async(path,options)=>{
    calls.push({path,body:JSON.parse(options.body)});
    return gameState(8,{game_class:'expansion',base_work_id:7,listed:true,status:'completed',score:8,revision:5});
  });
  const title=store.seed(gameTitle(gameState(8,{game_class:'expansion',base_work_id:7,status:'completed',score:8,revision:4})));
  assert.equal(title.entry,null);
  await store.write(title,{score:8});
  assert.equal(calls[0].path,'games/children/8');
  assert.equal(calls[0].body.revision,4);
  assert.equal(title.entry.listed,true);
});

test('targeted achievement optimism uses exact evidence instead of the previous simplified count',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const original={mode:'count',count:8,percentage:80,total:10,exact_count:2};
  const title=store.seed(gameTitle(gameState(7,{listed:true,status:'playing',revision:1,achievements:original})));
  const write=store.write(title,{achievement_mode:'targeted',unlock_updates:{13:true},expected_achievement_total:10});
  assert.equal(title.entry.achievements.count,3);
  assert.equal(title.entry.achievements.percentage,30);
  assert.equal(original.count,8);
  await turn();pending.resolve(gameState(7,{listed:true,status:'playing',revision:2,achievements:{...original,mode:'targeted',count:3,exact_count:3,percentage:30}}));
  await write;
  assert.equal(title.entry.achievements.count,3);
});

test('game favorite actions do not create list membership and never use the streaming library',async()=>{
  const calls=[];const store=new EditorStore(async(path,options)=>{
    calls.push({path,method:options.method});return gameState(7,{favorite:true});
  });
  const title=store.seed(gameTitle(gameState()));
  await store.write(title,{favorite:true});
  assert.equal(title.entry,null);assert.equal(title.favorite,true);
  assert.deepEqual(calls,[{path:'games/favorites/7',method:'PUT'}]);
  await assert.rejects(store.writeLibrary(title,true));
  assert.equal(calls.length,1);
});

test('predicted metadata preserves pending list edits and existing artwork',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,entry:{status:'planning',progress:0},favorite:true});
  const write=store.write(title,{status:'watching'});
  store.warmMetadata({...draft(),overview:'Preview',runtime:120,poster:'/different.jpg',entry:null,favorite:false});
  assert.equal(title.entry.status,'watching');assert.equal(title.favorite,true);
  assert.equal(title.poster,'/poster.jpg');assert.equal(title.overview,'Preview');
  await turn();pending.resolve({status:'watching',progress:1});await write;
  assert.equal(title.entry.progress,1);assert.equal(title.runtime,120);
});

test('favorites preserve absent list membership and roll back independently on errors',async()=>{
  let pending=deferred();
  const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1});
  const first=store.write(title,{favorite:true});
  assert.equal(title.entry,null);assert.equal(title.favorite,true);
  await turn();pending.resolve({id:1,status:null,favorite:true});await first;
  assert.equal(title.entry,null);assert.equal(title.favorite,true);
  pending=deferred();const failed=store.write(title,{favorite:false});
  assert.equal(title.entry,null);assert.equal(title.favorite,false);
  await turn();pending.reject(new Error('Unavailable'));await assert.rejects(failed);
  assert.equal(title.entry,null);assert.equal(title.favorite,true);
});

test('favoriting tracked titles preserves status, progress and dates',async()=>{
  const entry={status:'paused',progress:7,start_date:'2025-01-01',finish_date:null,favorite:false};
  const store=new EditorStore(async()=>({...entry,favorite:true}));
  const title=store.seed({...draft(),id:1,entry});
  const saved=store.write(title,{favorite:true});
  assert.equal(title.entry.status,'paused');assert.equal(title.entry.progress,7);
  await saved;assert.equal(title.entry.start_date,'2025-01-01');assert.equal(title.entry.status,'paused');
});

test('commit notifications follow successful writes and removals, never optimistic or failed writes',async()=>{
  let pending=deferred();const commits=[];
  const store=new EditorStore(()=>pending.promise,()=>{},(title,patch)=>commits.push({entry:title.entry&&{...title.entry},patch}));
  const title=store.seed({...draft(),id:1,entry:{status:'planning',progress:0}});
  const first=store.write(title,{status:'completed'});
  assert.equal(commits.length,0);
  await turn();pending.resolve({status:'completed',progress:5});await first;
  assert.equal(commits[0].entry.progress,5);
  assert.deepEqual(commits[0].patch,{status:'completed'});
  pending=deferred();const failed=store.write(title,{status:'watching'});
  await turn();pending.reject(new Error('Unavailable'));await assert.rejects(failed);
  assert.equal(commits.length,1);
  assert.equal(title.entry.status,'completed');
  pending=deferred();const removed=store.remove(title);
  await turn();pending.resolve({});await removed;
  assert.deepEqual(commits[1],{entry:null,patch:null});
});

test('episode writes and entry deletion commit in the same order',async()=>{
  const pending=deferred(),calls=[];
  const store=new EditorStore(async()=>{calls.push('delete');return {};});
  const title=store.seed({...draft(),id:42,type:'series',entry:{status:'watching',progress:1,updated_at:'2026-01-01T10:00:00'}});
  const watching=store.queueEpisodeWrite(title,()=>{calls.push('watch');return pending.promise;});
  const deleting=store.remove(title);
  await turn();
  assert.deepEqual(calls,['watch']);
  pending.resolve({id:42,status:'watching',progress:2,updated_at:'2026-01-01T10:01:00'});
  await Promise.all([watching,deleting]);
  assert.equal(title.entry,null);
  assert.deepEqual(calls,['watch','delete']);
  await store.queueEpisodeWrite(title,async()=>({id:42,status:'watching',progress:3,updated_at:'2026-01-01T10:00:00'}));
  assert.equal(title.entry.progress,3);
});

test('seeded editor snapshots open without reads, preserve all fields and share the displayed poster', async () => {
  const calls=[];
  const store=new EditorStore(path => {calls.push(path);throw Error('unexpected read');});
  const title=store.seed({...draft(),id:1,entry:{status:'paused',manual_score:8,notes:'Keep me',season_scores:{1:8},progress:3,favorite:true}});
  store.rememberPoster(title,'https://image.tmdb.org/t/p/w185/poster.jpg');
  store.rememberPoster(title,'https://image.tmdb.org/t/p/w500/other-poster.jpg');
  assert.equal((await store.load(1)).entry.notes,'Keep me');
  assert.equal(store.artwork(title).poster,'https://image.tmdb.org/t/p/w185/poster.jpg');
  assert.equal(store.artwork(title).backdrop,undefined);
  assert.deepEqual(calls,[]);
});

test('unrelated details artwork cannot overwrite a quick-search poster or its cold backdrop fallback', () => {
  const store=new EditorStore(()=>{throw Error('unexpected read');});
  const title=store.seed(draft());
  const searchPoster='https://image.tmdb.org/t/p/w185/poster.jpg';
  store.warmArtwork(title,searchPoster);
  // Quick search restores focus to the global search trigger on a different details page.
  store.warmArtwork(title,'https://image.tmdb.org/t/p/w500/other-poster.jpg','https://image.tmdb.org/t/p/original/other-backdrop.jpg');
  assert.equal(store.artwork(title).poster,searchPoster);
  assert.equal(store.artwork(title).backdrop,undefined);
  const cold=store.seed({...draft(),tmdb_id:456,poster:'/cold.jpg',backdrop:null});
  store.warmArtwork(cold,'https://image.tmdb.org/t/p/w500/other-poster.jpg');
  assert.equal(store.artwork(cold).poster,'https://image.tmdb.org/t/p/w342/cold.jpg');
});

test('drafts import only on write; rapid changes paint immediately and save in order', async () => {
  const calls=[], pending=[];
  const store=new EditorStore((path,options)=>{calls.push([path,options]);const job=deferred();pending.push(job);return job.promise;});
  const title=store.seed(draft());
  assert.equal(calls.length,0);
  const first=store.write(title,{status:'planning'});
  const second=store.write(title,{status:'watching'});
  assert.equal(title.entry.status,'watching');
  assert.ok(title.entry.start_date);
  await turn();
  assert.equal(calls[0][0],'catalog/movie/123');
  pending[0].resolve({id:7});await turn();
  pending[1].resolve({id:7,status:'planning',notes:'server note'});await first;await turn();
  assert.equal(title.entry.status,'watching');
  store.acceptSaved({id:7,status:'planning'});
  assert.equal(title.entry.status,'watching');
  pending[2].resolve({id:7,status:'watching',notes:'server note'});await second;
  assert.equal(store.find(7).entry.status,'watching');
  assert.equal(calls.filter(([path])=>path.startsWith('catalog/')).length,1);
  assert.deepEqual(calls.slice(1).map(([,options])=>JSON.parse(options.body).status),['planning','watching']);
});

test('failed writes roll back without erasing a newer intent and allow a retry', async () => {
  const pending=[];
  const store=new EditorStore(()=>{const job=deferred();pending.push(job);return job.promise;});
  const title=store.seed({...draft(),id:7,entry:{status:'paused',notes:'Original',score:8}});
  const first=store.write(title,{status:'planning'});
  const failure=assert.rejects(first,/offline/);
  const second=store.write(title,{status:'watching'});
  await turn();pending[0].reject(Error('offline'));await failure;await turn();
  assert.equal(title.entry.status,'watching');
  assert.equal(title.entry.notes,'Original');
  pending[1].reject(Error('offline'));await assert.rejects(second,/offline/);
  assert.equal(title.entry.status,'paused');
  const retry=store.write(title,{status:'watching'});await turn();pending[2].resolve({id:7,status:'watching'});await retry;
  assert.equal(title.entry.status,'watching');
});

test('deletion waits for draft import and queued saves and clears the shared entry', async () => {
  const calls=[], pending=[];
  const store=new EditorStore((path,options)=>{calls.push([path,options]);const job=deferred();pending.push(job);return job.promise;});
  const title=store.seed(draft());
  const first=store.write(title,{status:'planning'});
  const second=store.write(title,{status:'watching'});
  await turn();
  const removed=store.remove(title);
  assert.equal(title.entry,null);
  assert.equal(calls.length,1);
  pending[0].resolve({id:7});await turn();
  pending[1].resolve({id:7,status:'planning'});await first;await turn();
  assert.equal(title.entry,null);
  pending[2].resolve({id:7,status:'watching'});await second;await turn();
  assert.deepEqual(calls.map(([path])=>path),['catalog/movie/123','entry/7','entry/7','entry/7?confirmed=true']);
  assert.equal(calls[3][1].method,'DELETE');
  pending[3].resolve({});assert.equal(await removed,7);
  assert.equal(store.find(7).entry,null);
});

test('failed deletion restores the saved entry and can be retried', async () => {
  const pending=[];
  const store=new EditorStore(()=>{const job=deferred();pending.push(job);return job.promise;});
  const title=store.seed({...draft(),id:7,entry:{status:'watching',notes:'Keep me'}});
  const removed=store.remove(title);
  const failure=assert.rejects(removed,/offline/);
  await turn();pending[0].reject(Error('offline'));await failure;
  assert.equal(title.entry.notes,'Keep me');
  const retry=store.remove(title);await turn();pending[1].resolve({});await retry;
  assert.equal(title.entry,null);
});

test('library clicks remain optimistic and ordered when the editor closes or another write runs', async () => {
  const calls=[],pending=[];
  const store=new EditorStore((path,options)=>{calls.push([path,options]);const job=deferred();pending.push(job);return job.promise;});
  const title=store.seed({...draft(),id:7});
  const first=store.writeLibrary(title,true);
  const second=store.writeLibrary(title,false);
  const entry=store.write(title,{status:'watching'});
  assert.equal(title.editor_library.desired,false);
  assert.equal(title.entry.status,'watching');
  await turn();pending[0].resolve({desired:true});await first;await turn();
  assert.equal(title.editor_library.desired,false);
  pending[1].resolve({desired:false});await second;await turn();
  pending[2].resolve({id:7,status:'watching'});await entry;
  assert.deepEqual(calls.map(([path])=>path),['library/7','library/7','entry/7']);
});

test('cold reads are deduplicated; changing viewers discards data and prevents queued writes', async () => {
  const read=deferred();let requests=0;
  const store=new EditorStore(()=>{requests++;return read.promise;});
  store.scope('one');
  const first=store.load(7), second=store.load(7);
  assert.equal(requests,1);
  read.resolve({...draft(),id:7});await Promise.all([first,second]);
  const save=store.write(store.find(7),{status:'watching'});
  store.scope('two');
  await assert.rejects(save,/account changed/);
  assert.equal(store.find(7),undefined);
  assert.equal(requests,1);
});

test('saved ratings and deletions update every retained reference without losing notes', () => {
  const store = new EditorStore(()=>{});
  const title = store.seed({...draft(),id:7,entry:{status:'planning',notes:'Keep me'}});
  store.acceptSaved({id:7,status:'planning',notes:'Keep me',score:9,manual_score:9});
  assert.equal(store.find(7),title);
  assert.equal(title.entry.score,9);
  assert.equal(title.entry.notes,'Keep me');
  store.acceptSaved({id:7,status:null});
  assert.equal(title.entry,null);
});

test('cold artwork notifies the open editor when decoded, and navigation unsubscribes', async () => {
  const ready=deferred();const previous=globalThis.Image;
  globalThis.Image=class {decode(){return ready.promise;}};
  try {
    const store=new EditorStore(()=>{}), title=store.seed(draft());
    const controller=new AbortController();let shown,updates=0;
    store.onArtworkReady(()=>{shown=store.artwork(title).backdrop;updates++;},controller.signal);
    const warming=store.warmArtwork(title,'https://image.tmdb.org/t/p/w185/poster.jpg');
    assert.equal(shown,undefined);
    ready.resolve();await turn();
    await warming;
    assert.equal(shown,'https://image.tmdb.org/t/p/w1280/backdrop.jpg');
    controller.abort();const before=updates;
    await store.warmArtwork(title);assert.equal(updates,before);
  } finally {globalThis.Image=previous;}
});

test('preparation waits for decoded landscape artwork and ready reopening starts no image request',async()=>{
  const ready=deferred(),previous=globalThis.Image;let images=0;
  globalThis.Image=class {constructor(){images++;}decode(){return ready.promise;}};
  try{
    const store=new EditorStore(()=>{throw Error('Unexpected metadata read');}),title=store.seed({...draft(),id:7});
    let prepared=false;const waiting=store.prepareArtwork(title).then(()=>{prepared=true;});
    await turn();assert.equal(prepared,false);assert.equal(store.artwork(title).backdrop,undefined);
    ready.resolve();await waiting;
    assert.equal(store.artwork(title).backdrop,'https://image.tmdb.org/t/p/w1280/backdrop.jpg');
    await store.prepareArtwork(title);assert.equal(images,1);
  }finally{globalThis.Image=previous;}
});

test('reseed invalidates a previous decoded source and pending projections preserve resolved artwork',async()=>{
  const previous=globalThis.Image;
  globalThis.Image=class {decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore(()=>{}),title=store.seed({...draft(),id:7});
    await store.prepareArtwork(title);
    store.seed({...title,backdrop:'/replacement.jpg',background_status:{state:'ready'}});
    assert.equal(store.artwork(title).backdrop,undefined);await store.prepareArtwork(title);
    store.seed({...title,backdrop:'/stale.jpg',background_status:{state:'pending'}});
    assert.equal(title.backdrop,'/replacement.jpg');
    assert.equal(store.artwork(title).backdrop,'https://image.tmdb.org/t/p/w1280/replacement.jpg');
  }finally{globalThis.Image=previous;}
});

test('seeding a list row starts no artwork work and editor opens share one read and decode',async()=>{
  const previous=globalThis.Image,requests=[],read=deferred();let reads=0;
  globalThis.Image=class {set src(value){requests.push(value);}decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore(async()=>{reads++;return read.promise;}),title=store.seed({...draft(),id:7,backdrop:null,background_status:{state:'pending'}});
    await turn();assert.equal(reads,0);assert.deepEqual(requests,[]);
    const first=store.prepareArtwork(title),second=store.prepareArtwork(title);
    assert.equal(reads,1);assert.deepEqual(requests,[]);
    read.resolve({backdrop:'/canonical.jpg',background_status:{state:'ready'}});await Promise.all([first,second]);
    assert.deepEqual(requests,['https://image.tmdb.org/t/p/w1280/canonical.jpg']);
  }finally{globalThis.Image=previous;}
});

test('mobile editor decodes smaller backdrops and explicit opens share a predicted image',async()=>{
  const previousImage=globalThis.Image,previousMedia=globalThis.matchMedia,requests=[];
  globalThis.Image=class {set src(value){requests.push(value);}decode(){return Promise.resolve();}};
  globalThis.matchMedia=()=>({matches:true});
  try{
    const store=new EditorStore(()=>{throw Error('Unexpected artwork lookup');});
    const movie=store.seed({...draft(),id:7,backdrop:'/movie.jpg',background_status:{state:'ready'}});
    const game=store.seed({...gameTitle(gameState()),backdrop:'https://images.igdb.com/igdb/image/upload/t_1080p/game.jpg',background_status:{state:'ready'}});
    const hover=store.predictListHero(movie);
    await Promise.all([hover,store.prepareArtwork(movie,undefined,undefined,undefined,true),store.prepareArtwork(game,undefined,undefined,undefined,true)]);
    assert.deepEqual(requests,['https://image.tmdb.org/t/p/w780/movie.jpg','https://images.igdb.com/igdb/image/upload/t_720p/game.jpg']);
  }finally{globalThis.Image=previousImage;globalThis.matchMedia=previousMedia;}
});

test('list prediction and opening share the prepared SteamGrid hero while the detail editor uses the original',async()=>{
  const previous=globalThis.Image,requests=[];
  globalThis.Image=class {set src(value){requests.push(value);}decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore(()=>{throw Error('Unexpected artwork lookup');});
    const selected='https://cdn2.steamgriddb.com/hero/d1fcdf15cb97c47d0ed1e1e10773ae36.png';
    const thumb=selected.replace('/hero/','/hero_thumb/').replace('.png','.jpg');
    const game=store.seed({...gameTitle(gameState()),backdrop:selected,editor_hero:thumb,background_status:{state:'pending'}});
    await store.predictListHero(game);
    await store.prepareArtwork(game,undefined,undefined,undefined,true);
    assert.deepEqual(requests,[thumb]);
    assert.equal(store.artwork(game,undefined,true).backdrop,thumb);
    await store.warmArtwork(game);
    assert.deepEqual(requests,[thumb,selected]);
  }finally{globalThis.Image=previous;}
});

test('opening during a failed prediction retrieves the canonical hero',async()=>{
  const previous=globalThis.Image,requests=[],compact=deferred();
  globalThis.Image=class {
    set src(value){this.url=value;requests.push(value);}
    decode(){return this.url.includes('/w780/')?compact.promise:Promise.resolve();}
  };
  try{
    const store=new EditorStore(()=>{throw Error('Unexpected artwork lookup');});
    const title=store.seed({...draft(),id:7,backdrop:'/movie.jpg',background_status:{state:'ready'}});
    const hover=store.predictListHero(title),open=store.prepareArtwork(title,undefined,undefined,undefined,true);
    compact.reject(new Error('Unavailable size'));await Promise.all([hover,open]);
    assert.deepEqual(requests,['https://image.tmdb.org/t/p/w780/movie.jpg','https://image.tmdb.org/t/p/w1280/movie.jpg']);
    assert.equal(store.artwork(title,undefined,true).backdrop,requests[1]);
  }finally{globalThis.Image=previous;}
});

test('mobile list prefers its prepared SteamGrid hero and respects a remembered alternate',async()=>{
  const previousImage=globalThis.Image,previousMedia=globalThis.matchMedia,requests=[];
  globalThis.Image=class {set src(value){requests.push(value);}decode(){return Promise.resolve();}};
  globalThis.matchMedia=()=>({matches:true});
  try{
    const store=new EditorStore(()=>{throw Error('Unexpected artwork lookup');});
    const base='https://cdn2.steamgriddb.com';
    const title={...gameTitle(gameState()),backdrop:`${base}/hero/${'a'.repeat(32)}.png`,
      editor_hero:`${base}/hero_thumb/${'a'.repeat(32)}.png`,
      backdrop_mobile:'https://images.igdb.com/igdb/image/upload/t_1080p/scene.jpg'};
    store.scope('mobile-hero-test');
    let game=store.seed(title);
    await store.prepareArtwork(game,undefined,undefined,undefined,true);
    assert.deepEqual(requests,[title.editor_hero]);
    rememberGameHero('mobile-hero-test',game.id,true,`${base}/hero/${'b'.repeat(32)}.png`,null);
    game=store.seed(title);
    await store.prepareArtwork(game,undefined,undefined,undefined,true);
    assert.deepEqual(requests,[title.editor_hero,`${base}/hero_thumb/${'b'.repeat(32)}.jpg`]);
  }finally{globalThis.Image=previousImage;globalThis.matchMedia=previousMedia;}
});

test('reopening a missing backdrop immediately replaces the closed editor lookup',async()=>{
  const previous=globalThis.Image,requests=[];
  globalThis.Image=class {decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore((_path,{signal})=>{
      const read={...deferred(),signal};requests.push(read);return read.promise;
    });
    const title=store.seed({...draft(),id:7,backdrop:null});
    const first=new AbortController(),second=new AbortController();
    const old=store.prepareArtwork(title,undefined,undefined,first.signal,true);
    await turn();assert.equal(requests.length,1);
    first.abort();
    const current=store.prepareArtwork(title,undefined,undefined,second.signal,true);
    await turn();assert.equal(requests.length,2);
    requests[0].reject(new DOMException('Aborted','AbortError'));await old;
    const joined=store.prepareArtwork(title,undefined,undefined,second.signal,true);
    await turn();assert.equal(requests.length,2);
    requests[1].resolve({backdrop:'/current.jpg',background_status:{state:'ready'}});
    await Promise.all([current,joined]);
    assert.equal(store.artwork(title,undefined,true).backdrop,'https://image.tmdb.org/t/p/w780/current.jpg');
  }finally{globalThis.Image=previous;}
});

test('a canceled transport completion does not put the next open on cooldown',async()=>{
  const previous=globalThis.Image,requests=[];
  globalThis.Image=class {decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore(()=>{
      const read=deferred();requests.push(read);return read.promise;
    });
    const title=store.seed({...draft(),id:7,backdrop:null});
    const controller=new AbortController();
    const old=store.prepareArtwork(title,undefined,undefined,controller.signal,true);
    await turn();controller.abort();
    requests[0].resolve({backdrop:'/canceled.jpg'});await old;
    const current=store.prepareArtwork(title,undefined,undefined,undefined,true);
    await turn();assert.equal(requests.length,2);
    requests[1].resolve({backdrop:'/current.jpg',background_status:{state:'ready'}});
    await current;
    assert.equal(store.artwork(title,undefined,true).backdrop,'https://image.tmdb.org/t/p/w780/current.jpg');
  }finally{globalThis.Image=previous;}
});

test('an empty game projection rechecks on intent and reveals a newly published background without reload',async()=>{
  const previous=globalThis.Image;globalThis.Image=class {decode(){return Promise.resolve();}};
  try{
    for(const state of ['ready','unavailable']){
      let reads=0;const store=new EditorStore(async()=>{reads++;return {backdrop:'/published.jpg',background_status:{state:'ready'}};});
      const title=store.seed({...gameTitle(gameState()),backdrop:null,background_status:{state}});
      assert.equal(reads,0);
      await store.prepareArtwork(title);assert.equal(reads,1);
      assert.equal(store.artwork(title).backdrop,'https://image.tmdb.org/t/p/w1280/published.jpg');
    }
  }finally{globalThis.Image=previous;}
});

test('a game without SteamGridDB heroes joins primary publication and survives a stale empty row',async()=>{
  const previous=globalThis.Image;globalThis.Image=class {decode(){return Promise.resolve();}};
  try{
    const paths=[],store=new EditorStore(async path=>{
      paths.push(path);return path.includes('/metadata?')?{primary_ready:true,primary:{backdrop:'/igdb-published.jpg',background_status:{state:'ready'}}}
        :{backdrop:null,background_status:{state:'unavailable'}};
    });
    const row={...gameTitle(gameState()),backdrop:null,pinned_banner:null,background_status:{state:'unavailable'}};
    const title=store.seed(row);await store.prepareArtwork(title);
    assert.deepEqual(paths,['games/works/7/background','games/works/7/metadata?primary=true']);
    store.seed(row);assert.equal(title.backdrop,'/igdb-published.jpg');
    assert.equal(store.artwork(title).backdrop,'https://image.tmdb.org/t/p/w1280/igdb-published.jpg');
  }finally{globalThis.Image=previous;}
});

test('reopening a game with a published primary reuses artwork without another read',async()=>{
  const previous=globalThis.Image;globalThis.Image=class {decode(){return Promise.resolve();}};
  try{
    const paths=[],store=new EditorStore(async path=>{
      paths.push(path);return path.includes('/metadata?')?{primary_ready:true,primary:{backdrop:'/published.jpg',background_status:{state:'ready'}}}
        :{backdrop:null,background_status:{state:'ready'}};
    });
    const title=store.seed({...gameTitle(gameState()),backdrop:null,background_status:{state:'pending'}});
    await store.prepareArtwork(title);
    assert.deepEqual(paths,['games/works/7/background','games/works/7/metadata?primary=true']);
    assert.equal(store.artwork(title).backdrop,'https://image.tmdb.org/t/p/w1280/published.jpg');
    await store.prepareArtwork(title);assert.equal(paths.length,2);
  }finally{globalThis.Image=previous;}
});

test('detail fallback and exact source survive a subsequent list seed',async()=>{
  const previous=globalThis.Image,requests=[];
  globalThis.Image=class {set src(value){requests.push(value);}decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore(()=>{throw Error('Unexpected metadata read');});
    const row={...draft(),id:7,background_status:{state:'ready'}};
    const title=store.seed(row),src='https://image.tmdb.org/t/p/original/detail-fallback.jpg';
    publishDetailArtwork(store,{id:7,type:'movie'},{backdrop:'/detail-fallback.jpg',backdropSrc:src,primaryBackdrop:row.backdrop});
    store.seed(row);await store.prepareArtwork(title);
    assert.deepEqual(requests,[src]);assert.equal(store.artwork(title).backdrop,src);
  }finally{globalThis.Image=previous;}
});

test('a new displayed game banner wins over older tracking state on the same detail page',async()=>{
  const previous=globalThis.Image,requests=[];
  globalThis.Image=class {set src(value){requests.push(value);}decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore(()=>{throw Error('Unexpected metadata read');});
    const title=store.seed(gameTitle(gameState(7,{pinned_banner:'/old.jpg'})));
    assert.equal(title.backdrop,'/old.jpg');
    publishDetailArtwork(store,{id:7,type:'game'},{backdrop:'/next.jpg',backdropSrc:'/next.jpg',pinnedBanner:null});
    await store.prepareArtwork(title);
    assert.equal(title.pinned_banner,null);assert.deepEqual(requests,['/next.jpg']);
  }finally{globalThis.Image=previous;}
});

test('background enrichment does not download editor artwork until intent, and reuses the detail source',async()=>{
  const previous=globalThis.Image;let images=0;
  globalThis.Image=class {constructor(){images++;}decode(){return Promise.resolve();}};
  try{
    const store=new EditorStore(()=>{}),title=store.seed({...draft(),id:7});
    store.updateArtwork(7,{backdrop:'/selected.jpg'});assert.equal(images,0);
    store.warmArtwork(title,undefined,'https://image.tmdb.org/t/p/original/selected.jpg');
    await turn();
    assert.equal(store.artwork(title).backdrop,'https://image.tmdb.org/t/p/original/selected.jpg');
    store.warmArtwork(title);assert.equal(images,1);
  }finally{globalThis.Image=previous;}
});

test('a committed MetaHub fallback is reused when opening the editor without a gallery read',async()=>{
  const previous=globalThis.Image,requests=[];
  globalThis.Image=class {set src(value){this.url=value;requests.push(value);}decode(){return Promise.resolve();}};
  try{
    const original='https://images.metahub.space/background/high/tt0133093/img';
    const fallback='https://artworks.thetvdb.com/banners/fallback.jpg';
    const save=deferred(),store=new EditorStore(()=>save.promise);
    const title=store.seed({...draft(),id:7,backdrop:original});
    const pending=store.write(title,{favorite:true});
    const hero={className:'lab-hero-image',replaceWith(image){this.replacement=image;}};
    const candidate={hidden:true},button={dataset:{},hidden:true};
    commitDetailHero(hero,candidate,fallback,button,backdrop=>store.updateArtwork(7,{backdrop}));
    assert.strictEqual(hero.replacement,candidate);assert.equal(candidate.hidden,false);
    assert.equal(button.dataset.detailImage,fallback);assert.equal(title.backdrop,fallback);
    assert.equal(title.favorite,true);assert.equal(title.entry,null);
    assert.deepEqual(requests,[]);
    store.warmArtwork(title,'https://image.tmdb.org/t/p/w185/poster.jpg',fallback);await turn();
    assert.equal(store.artwork(title).backdrop,fallback);assert.deepEqual(requests,[fallback]);
    save.resolve({id:7,status:null,favorite:true});await pending;
    assert.equal(title.favorite,true);
  }finally{globalThis.Image=previous;}
});

test('curated artwork updates preserve optimistic intent and ignore an old decode',async()=>{
  const previous=globalThis.Image,old=deferred(),curated=deferred(),save=deferred();let images=0;
  globalThis.Image=class {decode(){return images++===0?old.promise:curated.promise;}};
  try {
    const store=new EditorStore(()=>save.promise),title=store.seed({...draft(),id:7});
    store.warmArtwork(title,'https://image.tmdb.org/t/p/w185/poster.jpg');
    const pending=store.write(title,{favorite:true});
    store.updateArtwork(7,{poster:'/new-poster.jpg',backdrop:'/new-background.jpg'});
    store.warmArtwork(title);
    assert.equal(title.favorite,true);assert.equal(title.entry,null);
    old.resolve();await turn();
    assert.equal(store.artwork(title).backdrop,undefined);
    curated.resolve();await turn();
    assert.equal(store.artwork(title).backdrop,'https://image.tmdb.org/t/p/w1280/new-background.jpg');
    save.resolve({id:7,status:null,favorite:true});await pending;
    assert.equal(title.poster,'/new-poster.jpg');assert.equal(title.favorite,true);
  }finally{globalThis.Image=previous;}
});


test('pending writes stay visible to page reconciliation until each queued edit settles', async () => {
  const first=deferred(), second=deferred(); let calls=0;
  const store=new EditorStore(()=> (++calls===1 ? first.promise : second.promise));
  const title=store.seed({...draft(),id:1,entry:{status:'planning',progress:0}});
  assert.equal(store.hasPendingWrites(),false);
  const a=store.write(title,{status:'watching'});
  const b=store.write(title,{manual_score:8});
  assert.equal(store.hasPendingWrites(),true);
  await turn(); first.resolve({id:1,status:'watching'}); await a;
  assert.equal(store.hasPendingWrites(),true);
  await turn(); second.resolve({id:1,status:'watching',score:8}); await b;
  assert.equal(store.hasPendingWrites(),false);
});

 test('progress writes optimistically update status, position and roll back on failure',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,type:'series',entry:{status:'planning',progress:0,released_episodes:12,season_position:null}});
  const write=store.write(title,{progress:1});
  assert.equal(title.entry.progress,1);assert.equal(title.entry.status,'watching');
  assert.equal(title.entry.season_position,null);assert.ok(title.entry.start_date);
  await turn();pending.reject(new Error('offline'));await assert.rejects(write,/offline/);
  assert.equal(title.entry.progress,0);assert.equal(title.entry.status,'planning');
 });

 test('queued progress uses latest optimistic progress and final episode marks completion',async()=>{
  const first=deferred(),second=deferred();let calls=0;
  const store=new EditorStore(()=>++calls===1?first.promise:second.promise);
  const title=store.seed({...draft(),id:1,type:'series',entry:{status:'dropped',progress:1,released_episodes:3,season_position:'S1E1'}});
  const a=store.write(title,{progress:title.entry.progress+1});
  const b=store.write(title,{progress:title.entry.progress+1});
  assert.equal(title.entry.progress,3);assert.equal(title.entry.status,'completed');
  await turn();first.resolve({id:1,status:'watching',progress:2,released_episodes:3,season_position:'S1E2'});await a;
  assert.equal(title.entry.progress,3);assert.equal(title.entry.status,'completed');
  await turn();second.resolve({id:1,status:'completed',progress:3,released_episodes:3,season_position:'S1E3'});await b;
  assert.equal(title.entry.season_position,'S1E3');
 });

 test('explicit status in the editor stays authoritative when progress changes',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,type:'series',entry:{status:'dropped',progress:1,released_episodes:10}});
  const write=store.write(title,{status:'dropped',progress:2});
  assert.equal(title.entry.status,'dropped');assert.equal(title.entry.progress,2);
  await turn();pending.resolve({id:1,status:'dropped',progress:2});await write;
 });

test('a completed editor status projects released series progress immediately',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,type:'series',entry:{status:'watching',progress:1,released_episodes:3,season_position:'S1E1'}});
  const write=store.write(title,{status:'completed'});
  assert.equal(title.entry.progress,3);assert.equal(title.entry.season_position,null);
  assert.equal(store.hasPendingEntryWrites(title),true);
  await turn();pending.resolve({id:1,status:'completed',progress:3,released_episodes:3,season_position:'S1E3'});await write;
  assert.equal(store.hasPendingEntryWrites(title),false);assert.equal(title.entry.season_position,'S1E3');
});

test('finish-date progress preserves a paused series status before the server responds',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,type:'series',entry:{status:'paused',progress:2,released_episodes:4}});
  const write=store.write(title,{series_editor:{seasons:[{season_number:2,completion_date:'2026-11-13'}]}},{progress:4});
  assert.equal(title.entry.status,'paused');assert.equal(title.entry.progress,4);
  await turn();pending.resolve({id:1,status:'paused',progress:4});await write;
});

test('a movie finish date projects watched progress without projecting Completed status',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,entry:{status:'dropped',progress:0}});
  const write=store.write(title,{status:'dropped',finish_date:'2026-11-13'});
  assert.equal(title.entry.status,'dropped');assert.equal(title.entry.progress,1);
  await turn();pending.resolve({id:1,status:'dropped',progress:1});await write;
});

test('resaving an unchanged paused movie status preserves date-driven watched progress',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,entry:{status:'paused',progress:1,finish_date:'2026-11-13'}});
  const write=store.write(title,{status:'paused',notes:'Keep this progress'});
  assert.equal(title.entry.status,'paused');assert.equal(title.entry.progress,1);
  await turn();pending.resolve({id:1,status:'paused',progress:1,finish_date:'2026-11-13'});await write;
});

test('starting a later season does not optimistically invent the overall first-season start',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,type:'series',entry:{status:'planning',progress:0,start_date:null}});
  const write=store.write(title,{status:'watching',series_editor:{action:'position',season_number:3,episode_count:0,
    seasons:[{season_number:3,start_date:'2026-11-13'}]}},{progress:4});
  assert.equal(title.entry.start_date,null);assert.equal(title.entry.status,'watching');
  await turn();pending.resolve({id:1,status:'watching',progress:4,start_date:null});await write;
});

test('movie progress and status changes project a completed watch immediately',async()=>{
  const pending=deferred();const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,entry:{status:'planning',progress:0}});
  const write=store.write(title,{progress:1});
  assert.equal(title.entry.progress,1);assert.equal(title.entry.status,'completed');
  await turn();pending.resolve({id:1,status:'completed',progress:1});await write;
});


test('optimistic progress follows ordered episodes across season boundaries and rolls back', async () => {
  const pending=deferred(); const store=new EditorStore(()=>pending.promise);
  const title=store.seed({...draft(),id:1,type:'series',progress_positions:['S1E1','S1E2','S2E1','S2E2'],entry:{status:'watching',progress:2,released_episodes:4,season_position:'S1E2'}});
  const write=store.write(title,{progress:3});
  assert.equal(title.entry.season_position,'S2E1');
  assert.equal(title.entry.released_episodes,4);
  await turn(); pending.reject(new Error('offline')); await assert.rejects(write,/offline/);
  assert.equal(title.entry.season_position,'S1E2');
  assert.equal(title.entry.released_episodes,4);
});


test('deleting an independent game clears private prefill before re-add',async()=>{
  const original=gameState(7,{listed:true,status:'playing',revision:2,score:9,notes:'erase',
    start_date:'2025-01-01',total_seconds:36000,completion_seconds:7200,replay_count:2,
    achievements:{mode:'count',count:4,total:5,exact_count:2}});
  const calls=[];const store=new EditorStore(async(path)=>{
    calls.push(path);return {deleted:true};
  });
  const title=store.seed(gameTitle(original));
  await store.remove(title);
  const reopened=await store.loadSubject(original.subject);
  assert.equal(reopened.entry,null);
  for(const key of ['score','notes','start_date','total_seconds','completion_seconds','replay_count','achievements'])
    assert.equal(reopened.game_state[key],undefined,key);
  assert.equal(reopened.game_state.favorite,false);
  assert.equal(calls.length,1);
});

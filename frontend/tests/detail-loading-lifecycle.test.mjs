import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {runInNewContext} from 'node:vm';
import {detailEntryHint,detailHints,detailLinkTitle,prepareDetailResolution} from '../src/lib/detail-loading.ts';
import {mountDetailResolution,prepareDiscoveryNavigation} from '../src/lib/detail-resolution.ts';

const tick=()=>new Promise(setImmediate);
function fixture(t){
  const originals=new Map(['document','location'].map(key=>[key,Object.getOwnPropertyDescriptor(globalThis,key)]));
  t.after(()=>{for(const [key,value] of originals)if(value)Object.defineProperty(globalThis,key,value);else delete globalThis[key];});
  const retry=new EventTarget(),nodes=new Map(['title','kind-label','series','secondary-label','poster','backdrop','status'].map(key=>[key,{hidden:true}]));
  nodes.set('retry',retry);
  const frame={dataset:{},querySelector:selector=>nodes.get(selector.match(/data-loading-(.+)\]/)?.[1])};
  const doc=new EventTarget();doc.body={dataset:{cacheUser:'loading-tests'}};
  const location={href:'https://local.test/discover-game?id=12',origin:'https://local.test',assign(){}};
  Object.defineProperty(globalThis,'document',{configurable:true,value:doc});Object.defineProperty(globalThis,'location',{configurable:true,value:location});
  const host={querySelector:()=>frame};
  return {doc,host,frame,retry,nodes};
}

test('discovery resolves the canonical page before loading any HTML',async()=>{
  for(const [path,request,canonical] of [
    ['/discover-title?type=movie&id=4#content','/api/proxy/tracking/catalog/movie/4','/title/7#content'],
    ['/discover-game?id=4','/api/proxy/tracking/games/resolve/4','/games/7'],
  ]){
    const calls=[];
    const event={to:new URL(path,'https://local.test'),signal:new AbortController().signal,
      loader:async()=>calls.push(event.to.pathname+event.to.hash)};
    assert.equal(prepareDiscoveryNavigation(event,async(url,params)=>{
      assert.equal(params.method,'POST');
      assert.equal(params.signal,event.signal);
      calls.push(url);
      return Response.json({id:7});
    }),true);
    await event.loader();
    assert.deepEqual(calls,[request,canonical]);
  }
});

test('Back or a new navigation can abort discovery during the lookup',async()=>{
  const controller=new AbortController();
  const event={to:new URL('https://local.test/discover-game?id=4'),signal:controller.signal,
    loader:async()=>assert.fail('stale destination was loaded')};
  prepareDiscoveryNavigation(event,async()=>{
    controller.abort();
    return Response.json({id:7});
  });
  await event.loader();
  assert.equal(event.to.pathname,'/discover-game');
});

test('failed discovery shows the retry page without issuing the lookup twice',async t=>{
  const f=fixture(t),event={to:new URL(location.href),signal:new AbortController().signal,
    loader:async()=>{event.newDocument={querySelector:()=>f.frame};}};
  prepareDiscoveryNavigation(event,async()=>Response.json({detail:'Temporarily unavailable'},{status:503}));
  await event.loader();
  assert.equal(event.to.pathname,'/discover-game');
  let retries=0;
  mountDetailResolution(f.host,async()=>{retries++;return '/games/7';},async()=>{},event.signal);
  assert.equal(f.nodes.get('status').textContent,'Temporarily unavailable');
  assert.equal(f.retry.hidden,false);
  assert.equal(retries,0);
  f.retry.dispatchEvent(new Event('click'));await tick();
  assert.equal(retries,1);
});

test('Browse and profile snapshots save the outgoing view before other swap listeners',t=>{
  const f=fixture(t),controller=new AbortController();
  const runtime=readFileSync(new URL('../src/components/NavigationRuntime.astro',import.meta.url),'utf8');
  const start=runtime.indexOf("    document.addEventListener('astro:before-swap', event=>");
  const end=runtime.indexOf("    document.addEventListener('astro:after-swap'",start);
  const incoming={body:f.doc.body};
  let captureListener;
  let captured=0;
  for(const path of ['/browse','/user/test/games']){
    runInNewContext(stripTypeScriptTypes(runtime.slice(start,end)),{
      document:{
        body:f.doc.body,
        addEventListener(name,fn,options){
          assert.equal(name,'astro:before-swap');
          assert.equal(options.capture,true);
          captureListener=fn;
        },
        dispatchEvent(event){
          assert.equal(event.type,'anylist:capture-return-view');
          assert.equal(event.detail.source.pathname,path);
          captured++;
        },
      },
      clearNavigationFeedback:undefined,pageEntrance:undefined,
      prepareDetailResolution(){},currentUser(){},returnViewIdentity(){return 'viewer';},
      CustomEvent,URL,location:{href:`https://local.test${path}`},
    });
    captureListener({newDocument:incoming,signal:controller.signal,navigationType:'push'});
  }
  assert.equal(captured,2);
});

test('a predicted game entrance leaves signed-in banner selection to the authorized destination',()=>{
  const url=new URL('https://local.test/games/7'),hint={kind:'game',title:'Game',backdrop:'https://cdn.example/default'};
  assert.equal(detailEntryHint(url,'viewer',hint).backdrop,undefined);
  assert.equal(detailEntryHint(url,'anonymous',hint).backdrop,hint.backdrop);
});

test('a related card preview uses its heading without its genre and year',()=>{
  const title='The SpongeBob Movie: Search for SquarePants';
  const link={dataset:{},textContent:title+'Adventure · 2025',childNodes:[],
    querySelector:()=>({textContent:title})};
  assert.equal(detailLinkTitle(link),title);
});

test('discovery renders the known title in the incoming frame before the resolver mounts',t=>{
  const f=fixture(t),url=new URL(location.href);
  detailHints.scope('loading-tests');
  detailHints.set(url,{kind:'game',title:'Known game'});
  const incoming={body:f.doc.body,querySelector:()=>f.frame};
  prepareDetailResolution(incoming,url,'different-viewer');
  assert.equal(f.nodes.get('title').textContent,undefined);
  prepareDetailResolution(incoming,url,'loading-tests');
  assert.equal(f.nodes.get('title').textContent,'Known game');
  assert.equal(incoming.title,'Known game · AnyList');
});

test('resolver shares public identity with its canonical destination and hands progress to navigation',async t=>{
  const f=fixture(t),events=[],controller=new AbortController();
  f.doc.addEventListener('anylist:route-progress-start',event=>events.push(event.type));f.doc.addEventListener('anylist:route-progress-end',event=>events.push(event.type));
  detailHints.scope('loading-tests');detailHints.set(new URL(location.href),{kind:'game',title:'Known game'});
  let requestSignal,navigated;
  mountDetailResolution(f.host,async signal=>{requestSignal=signal;return '/games/88';},async url=>{
    navigated=url;
  },controller.signal);
  await tick();assert.equal(requestSignal,controller.signal);assert.equal(navigated,'/games/88');
  assert.equal(f.nodes.get('title').textContent,'Known game');assert.equal(detailHints.get(new URL('/games/88',location.origin)).title,'Known game');
  assert.deepEqual(events,['anylist:route-progress-start']);controller.abort();
});

test('resolver error permits retry, coalesces repeated clicks and ignores a late aborted result',async t=>{
  const f=fixture(t),controller=new AbortController();let count=0,finish,navigations=0;
  mountDetailResolution(f.host,async()=>{count++;if(count===1)throw new Error('Unavailable');return new Promise(resolve=>finish=resolve);},async()=>navigations++,controller.signal);
  await tick();assert.equal(f.nodes.get('status').textContent,'Unavailable');assert.equal(f.retry.hidden,false);
  f.retry.dispatchEvent(new Event('click'));f.retry.dispatchEvent(new Event('click'));assert.equal(count,2);assert.equal(f.retry.hidden,true);
  controller.abort();finish('/games/99');await tick();assert.equal(navigations,0);
});

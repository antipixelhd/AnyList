import test from 'node:test';
import assert from 'node:assert/strict';
import {setImmediate as settle} from 'node:timers/promises';
import {revealContributor,prepareContributorPanel,loadContributorPanel,watchContributorValidation} from '../src/lib/contributor-panel.ts';

function mockDom(t) {
  globalThis.HTMLElement=class {};
  t.after(()=>delete globalThis.HTMLElement);
}

function fixture(t, request) {
  mockDom(t);
  const controller = new AbortController();
  const button = new EventTarget();
  const alert = {querySelector:()=>button};
  const mounted = [];
  const page = {body:{dataset:{cacheUser:'42'}},title:'Person',querySelector:()=>({querySelector:()=>null,querySelectorAll:()=>[],hasAttribute:()=>true})};
  const shell = {dataset:{},isConnected:true,querySelector:()=>alert,setAttribute(){},replaceWith(){this.isConnected=false;}};
  const redirects = [];
  const url = 'https://example.test/person/catalogue:1?role=staff';
  Object.assign(globalThis, {location:{href:url,replace:value=>redirects.push(value)},
    document:Object.assign(new EventTarget(),{body:{dataset:{cacheUser:'42'}}}), DOMParser:class {parseFromString(){return page;}}});
  t.after(()=>{controller.abort(); for(const key of ['location','document','DOMParser'])delete globalThis[key];});
  const fetch = t.mock.method(globalThis,'fetch',request);
  loadContributorPanel(shell,controller.signal,(root,signal)=>mounted.push(signal));
  assert.equal(fetch.mock.calls[0].arguments[0],url);
  assert.equal(fetch.mock.calls[0].arguments[1].headers['X-Contributor-Panel'],'1');
  return {controller,button,alert,mounted,page,shell,redirects,fetch};
}

test('a failed panel can retry once and activates the completed article',async t=>{
  let calls=0;
  const f=fixture(t,async()=>++calls===1?new Response('',{status:503}):new Response('panel'));
  await settle();
  assert.equal(f.alert.hidden,false);
  f.button.dispatchEvent(new Event('click'));
  f.button.dispatchEvent(new Event('click'));
  await settle();
  assert.equal(calls,2);
  assert.deepEqual(f.mounted,[f.controller.signal]);
  assert.equal(document.title,'Person');
});

test('leaving during preparation discards late results',async t=>{
  const f=fixture(t,async()=>new Response('panel'));
  f.controller.abort();
  await settle();
  assert.equal(f.shell.isConnected,true);
  assert.equal(f.mounted.length,0);
});

test('a viewer change never mounts another account’s panel',async t=>{
  const f=fixture(t,async()=>new Response('panel'));
  f.page.body.dataset.cacheUser='43';
  await settle();
  assert.deepEqual(f.redirects,[location.href]);
  assert.equal(f.mounted.length,0);
});

test('fast panels skip placeholders and publish a completed snapshot before initialization',async t=>{
  const f=fixture(t,async()=>new Response('panel'));
  const attributes=[];
  f.shell.setAttribute=name=>attributes.push(name);
  let snapshot;
  document.addEventListener('anylist:contributor-ready',()=>snapshot=[f.shell.isConnected,f.mounted.length]);
  await settle();
  assert.deepEqual(snapshot,[false,0]);
  assert.deepEqual(attributes,[]);
});

test('a slow panel is visible immediately and cannot repopulate invalidated navigation data',async t=>{
  let finish;
  const f=fixture(t,()=>new Promise(resolve=>finish=resolve));
  const attributes=[];
  f.shell.setAttribute=name=>attributes.push(name);
  let snapshots=0;
  document.addEventListener('anylist:contributor-ready',()=>snapshots++);
  document.dispatchEvent(new Event('anylist:cache-invalidated'));
  assert.deepEqual(attributes,[]);
  finish(new Response('panel'));
  await settle();
  assert.equal(snapshots,0);
  assert.equal(f.mounted.length,1);
});

test('validation only replaces changed, untouched articles',t=>{
  mockDom(t);
  globalThis.document=Object.assign(new EventTarget(),{querySelector:()=>null});
  t.after(()=>delete globalThis.document);
  for(const action of ['changed','identical','input','editor','aborted','shell']){
    const controller=new AbortController();
    const article=textContent=>Object.assign(new EventTarget(),{dataset:{},contains:()=>false,querySelectorAll:()=>[],querySelector:()=>({textContent})});
    const root=article('before'),next=article(action==='identical'?'before':'after');
    let mounted;
    watchContributorValidation(root,controller.signal,value=>mounted=value);
    if(action==='input')root.dispatchEvent(new Event('input'));
    if(action==='editor')document.dispatchEvent(new Event('anylist:editor-state'));
    if(action==='aborted')controller.abort();
    root.dispatchEvent(new CustomEvent('anylist:contributor-validated',{detail:{
      querySelector:()=>action==='shell'?null:next,title:'Updated'
    }}));
    assert.equal(mounted,action==='changed'?next:undefined,action);
    controller.abort();
  }
});

test('navigation installs a fast cold response before swapping and never probes prepared pages',async t=>{
  const shell={dataset:{},replaceWith:root=>installed=root};
  const article={};
  let installed;
  const body={dataset:{cacheUser:'42'}};
  const page={body,title:'Person',querySelector:()=>article};
  globalThis.document={querySelector:()=>null};
  globalThis.DOMParser=class {parseFromString(){return page;}};
  t.after(()=>{delete globalThis.document;delete globalThis.DOMParser;});
  const fetch=t.mock.method(globalThis,'fetch',async()=>new Response('article'));
  for(const cold of [false,true]){
    const event={loader:async()=>{},signal:new AbortController().signal,to:new URL('https://example.test/person/catalogue:1'),
      newDocument:{body,querySelector:selector=>selector==='[data-contributor-shell]'&&cold?shell:null}};
    prepareContributorPanel(event);
    await event.loader();
    assert.equal(fetch.mock.calls.length,Number(cold));
    assert.equal(installed,cold?article:undefined);
  }
});

test('visible works share the media scale entrance and skip reduced motion and offscreen cards',()=>{
  const controller=new AbortController();
  const calls=[];
  let reduced=true,cancelled=0;
  const card=top=>({
    getBoundingClientRect:()=>({width:200,top,bottom:top+180}),
    animate:(frames,options)=>{
      calls.push({frames,options});
      return {cancel:()=>cancelled++,finished:new Promise(()=>{})};
    },
  });
  const root={ownerDocument:{defaultView:{innerHeight:800,matchMedia:()=>({matches:reduced})}},
    querySelectorAll:selector=>selector.includes('browse-card-body')?[card(500),card(900)]:[]};
  revealContributor(root,controller.signal);
  assert.equal(calls.length,0);
  reduced=false;
  revealContributor(root,controller.signal);
  assert.equal(calls.length,1);
  assert.equal(calls[0].frames[0].scale,'0.92');
  assert.equal(calls[0].options.duration,300);
  controller.abort();
  assert.equal(cancelled,1);
});

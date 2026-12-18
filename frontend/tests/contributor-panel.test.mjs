import test from 'node:test';
import assert from 'node:assert/strict';
import {setImmediate as settle} from 'node:timers/promises';
import {loadContributorPanel} from '../src/lib/contributor-panel.ts';

function fixture(t, request) {
  const controller = new AbortController();
  const button = new EventTarget();
  const alert = {querySelector:()=>button};
  const mounted = [];
  const page = {body:{dataset:{cacheUser:'42'}},title:'Person',querySelector:()=>({hasAttribute:()=>true})};
  const shell = {isConnected:true,querySelector:()=>alert,setAttribute(){},replaceWith(){this.isConnected=false;}};
  const redirects = [];
  const url = 'https://example.test/person/catalogue:1?role=staff';
  Object.assign(globalThis, {location:{href:url,replace:value=>redirects.push(value)},
    document:{body:{dataset:{cacheUser:'42'}}}, DOMParser:class {parseFromString(){return page;}}});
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

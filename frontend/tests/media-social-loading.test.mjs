import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {runInNewContext} from 'node:vm';
const source=readFileSync(new URL('../src/lib/media-detail.ts',import.meta.url),'utf8');
const start=source.indexOf('  const loadSocial=()=>{');
const state=source.indexOf('  let socialPending:');
const snippet=source.slice(state,source.indexOf('  root.addEventListener',state))+
  source.slice(start,source.indexOf("  document.addEventListener('anylist:editor-committed'",start));
const tick=()=>new Promise(setImmediate);
function fixture(){
  const host={children:[],querySelector:()=>null,querySelectorAll(){return this.children;},contains:()=>false,replaceChildren(...nodes){this.children=nodes;}};
  const skeleton={hidden:false};
  const panel={busy:true,querySelector:selector=>selector==='[data-detail-social]'?host:skeleton,
    setAttribute(){this.busy=true;},removeAttribute(){this.busy=false;}};
  const content={kind:'activity'},controller=new AbortController();let fail=true,stylesReady,skeletonReady,hold=false,reveals=0;
  const context={root:{querySelector:()=>panel},signal:controller.signal,
    info:{id:1,type:'game'},location:{href:'https://example.test/games/1'},Error,
    fetch:async()=>{if(fail)throw new Error('Network failed');return {ok:true,url:'https://example.test/games/1/social',text:async()=>'<activity>'};},
    DOMParser:class{parseFromString(){return {querySelector:()=>content};}},
    document:{createElement:tag=>({tag,addEventListener(type,handler){this[type]=handler;}}),importNode:node=>node},localizeDateTimes(){},
    preparePanelStyles:()=>new Promise(resolve=>stylesReady=resolve),
    beginDetailTabLoading:()=>{
      skeleton.hidden=false;
      controller.signal.addEventListener('abort',()=>{skeleton.hidden=true;},{once:true});
      return async()=>{
        if(hold)await new Promise(resolve=>skeletonReady=resolve);
        skeleton.hidden=true;return !controller.signal.aborted;
      };
    },
    revealReadyContent:()=>{reveals++;},
  };
  runInNewContext(stripTypeScriptTypes(snippet)+';this.load=loadSocial;this.loaded=()=>socialLoaded;this.refresh=()=>{socialLoaded=false;loadSocial();};',context);
  return {context,host,content,skeleton,panel,controller,fail:()=>fail=true,succeed:()=>fail=false,ready:()=>stylesReady(),
    hold:()=>{hold=true;},finishSkeleton:()=>skeletonReady(),reveals:()=>reveals};
}
test('cold Social failure hides the skeleton and retry brings it back until content is ready',async()=>{
  const f=fixture();f.context.load();await tick();
  assert.equal(f.skeleton.hidden,true);assert.equal(f.panel.busy,false);
  assert.equal(f.host.children[0].textContent,'Network failed');assert.equal(f.host.children[1].textContent,'Try again');
  f.succeed();f.host.children[1].click();await tick();assert.equal(f.host.children.length,0);
  assert.equal(f.skeleton.hidden,false);assert.equal(f.panel.busy,true);
  f.ready();await tick();assert.equal(f.host.children[0],f.content);assert.equal(f.context.loaded(),true);
  assert.equal(f.skeleton.hidden,true);assert.equal(f.panel.busy,false);
});
test('navigation during activity style preparation cannot insert late content',async()=>{
  const f=fixture();f.succeed();f.context.load();await tick();f.controller.abort();f.ready();await tick();
  assert.equal(f.host.children.length,0);assert.equal(f.context.loaded(),false);
});

test('Social keeps a visible skeleton until the shared minimum completes before revealing content',async()=>{
  const f=fixture();f.hold();f.succeed();f.context.load();await tick();f.ready();await tick();
  assert.equal(f.skeleton.hidden,false);assert.equal(f.host.children.length,0);assert.equal(f.reveals(),0);
  f.finishSkeleton();await tick();
  assert.equal(f.skeleton.hidden,true);assert.equal(f.host.children[0],f.content);assert.equal(f.reveals(),1);
});

test('failed background activity refresh keeps already usable social content',async()=>{
  const f=fixture();f.succeed();f.context.load();await tick();f.ready();await tick();
  f.fail();f.host.querySelector=selector=>selector==='.media-social-grid'?f.content:null;
  f.context.refresh();await tick();assert.equal(f.host.children[0],f.content);assert.equal(f.skeleton.hidden,true);
});

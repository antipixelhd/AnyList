import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {runInNewContext} from 'node:vm';

test('detail tab feedback skips quick waits and holds a visibly painted skeleton',async()=>{
  const source=readFileSync(new URL('../src/lib/detail-tab-loading.ts',import.meta.url),'utf8')
    .replace(/^import .*$/gm,'').replace('export function','function');
  let show,settle,track=0;
  const skeleton={hidden:true,getClientRects(){return this.hidden?[]:[{}];}};
  const context={LOADING_REVEAL_WAIT_MS:100,setTimeout(callback,delay){assert.equal(delay,100);show=callback;return 1;},
    clearTimeout(){show=undefined;},trackBrowseSkeleton(){track++;return {painted:true,stop(){},settle(){return new Promise(resolve=>settle=resolve);}};}};
  runInNewContext(stripTypeScriptTypes(source)+';globalThis.begin=beginDetailTabLoading;',context);
  const host={querySelector:()=>skeleton},controller=new AbortController();
  await context.begin(host,controller.signal)();
  assert.equal(show,undefined);assert.equal(track,0);assert.equal(skeleton.hidden,true);
  const finish=context.begin(host,controller.signal);
  show();
  const ready=finish();
  assert.equal(skeleton.hidden,false);assert.equal(track,1);
  settle();assert.equal(await ready,true);
  assert.equal(skeleton.hidden,true);
  skeleton.hidden=false;
  const finishDirect=context.begin(host,controller.signal);
  assert.equal(show,undefined);assert.equal(track,2);
  const directReady=finishDirect();
  assert.equal(skeleton.hidden,false);
  settle();assert.equal(await directReady,true);
  assert.equal(skeleton.hidden,true);
});

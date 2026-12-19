import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {runInNewContext} from 'node:vm';

for(const moved of [false,true])test(`empty DLC retry restores focus unless the viewer moved it: ${moved}`,async()=>{
  const document={body:{},activeElement:null,addEventListener(){}};
  const outside={},rows={},status={},tab={hidden:false,tabIndex:0,getAttribute(){return 'true';}};
  let focused=false,selected=false,release;
  const more={addEventListener(){},set disabled(value){if(value&&document.activeElement===this)document.activeElement=document.body;}};
  const overview={click(){selected=true;},focus(){focused=true;document.activeElement=this;}};
  const host={contains(node){return node===more;},querySelector(selector){return selector.includes('-rows')?rows:selector.includes('-status')?status:more;}};
  const root={hasAttribute:()=>false,addEventListener(){},querySelector(selector){return selector==='[data-game-dlc]'?host:selector.includes('"dlc"')?tab:overview;}};
  const controller=new AbortController();
  const context={document,editorStore:{},beginDetailTabLoading(){},setTimeout(){return 0;},clearTimeout(){},fetch:()=>new Promise(resolve=>release=resolve)};
  const source=readFileSync(new URL('../src/lib/media-detail-dlc.ts',import.meta.url),'utf8');
  runInNewContext(stripTypeScriptTypes(source.replace(/^import .*$/gm,'').replace(/export /g,''))+';globalThis.mount=mountDetailDlc;',context);
  document.activeElement=more;
  context.mount(root,42,controller.signal)();
  assert.equal(document.activeElement,document.body,'disabling Retry removes its native focus');
  if(moved)document.activeElement=outside;
  release(Response.json({results:[],total:0,coverage:'complete',has_more:false}));
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(tab.hidden,true);assert.equal(selected,true);
  assert.equal(focused,!moved);
  assert.equal(document.activeElement,moved?outside:overview);
});

test('DLC stays hidden until matching primary evidence confirms playable children, without fetching cards',()=>{
  const handlers={},controller=new AbortController();let requests=0;
  const tab={hidden:true,disabled:true,tabIndex:-1,dataset:{}};
  const host={querySelector:()=>({addEventListener(){}})};
  const root={hasAttribute:()=>false,querySelector:s=>s==='[data-game-dlc]'?host:tab,addEventListener:(name,fn)=>handlers[name]=fn};
  const context={document:{addEventListener(){}},location:{search:''},URLSearchParams,fetch(){requests++;}};
  const source=readFileSync(new URL('../src/lib/media-detail-dlc.ts',import.meta.url),'utf8');
  runInNewContext(stripTypeScriptTypes(source.replace(/^import .*$/gm,'').replace(/export /g,''))+';globalThis.mount=mountDetailDlc;',context);
  context.mount(root,42,controller.signal);
  const publish=data=>handlers['anylist:game-primary']({detail:data});
  publish({id:42});publish({id:42,has_game_children:false});publish({id:99,has_game_children:true});
  assert.equal(tab.hidden,true);assert.equal(tab.disabled,true);assert.equal(requests,0);
  publish({id:42,has_game_children:true});
  assert.equal(tab.hidden,false);assert.equal(tab.disabled,false);assert.equal(tab.dataset.dlcRevealed,'true');
  assert.equal(tab.tabIndex,-1,'revealing does not steal tab selection or focus');assert.equal(requests,0);
  tab.hidden=true;controller.abort();publish({id:42,has_game_children:true});assert.equal(tab.hidden,true);
});

test('a requested cold DLC tab opens once after primary publication',()=>{
  const controller=new AbortController(),handlers={};
  let calls=0,show;
  const tab={hidden:true,disabled:true,dataset:{},getAttribute:()=>null,click:()=>show()};
  const host={querySelector:()=>({addEventListener(){}})};
  const root={hasAttribute:()=>false,querySelector:s=>s==='[data-game-dlc]'?host:tab,addEventListener:(name,fn)=>handlers[name]=fn};
  const context={document:{addEventListener(){}},location:{search:'?tab=dlc'},URLSearchParams,
    beginDetailTabLoading(){},setTimeout:()=>0,clearTimeout(){},fetch(){calls++;return new Promise(()=>{});}};
  const source=readFileSync(new URL('../src/lib/media-detail-dlc.ts',import.meta.url),'utf8');
  runInNewContext(stripTypeScriptTypes(source.replace(/^import .*$/gm,'').replace(/export /g,''))+';globalThis.mount=mountDetailDlc;',context);
  show=context.mount(root,42,controller.signal);
  const publish=()=>handlers['anylist:game-primary']({detail:{id:42,has_game_children:true}});
  publish();publish();show();
  assert.equal(calls,1);
  controller.abort();
});

test('new playable-child evidence reopens an earlier verified empty section',async()=>{
  const controller=new AbortController(),handlers={};
  let calls=0;
  const tab={hidden:false,disabled:false,dataset:{},getAttribute:()=>null};
  const more={addEventListener(){}},host={querySelector:s=>s.includes('-more')?more:{},contains:()=>false};
  const root={hasAttribute:()=>false,querySelector:s=>s==='[data-game-dlc]'?host:tab,addEventListener:(name,fn)=>handlers[name]=fn};
  const context={document:{addEventListener(){}},location:{search:''},URLSearchParams,beginDetailTabLoading(){},
    fetch(){calls++;return Promise.resolve(Response.json({results:[],total:0,coverage:'complete',has_more:false}));}};
  const source=readFileSync(new URL('../src/lib/media-detail-dlc.ts',import.meta.url),'utf8');
  runInNewContext(stripTypeScriptTypes(source.replace(/^import .*$/gm,'').replace(/export /g,''))+';globalThis.mount=mountDetailDlc;',context);
  const show=context.mount(root,42,controller.signal);
  show();await new Promise(setImmediate);assert.equal(tab.hidden,true);
  handlers['anylist:game-primary']({detail:{id:42,has_game_children:true}});
  assert.equal(tab.hidden,false);
  show();show();await new Promise(setImmediate);
  assert.equal(calls,2);
  controller.abort();
});

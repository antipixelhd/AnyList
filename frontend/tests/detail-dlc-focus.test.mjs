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
  const root={addEventListener(){},querySelector(selector){return selector==='[data-game-dlc]'?host:selector.includes('"dlc"')?tab:overview;}};
  const controller=new AbortController();
  const context={document,editorStore:{},LOADING_REVEAL_WAIT_MS:100,setTimeout(){return 0;},clearTimeout(){},fetch:()=>new Promise(resolve=>release=resolve)};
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

test('a prepared DLC section binds existing cards and requests only explicit overflow',async()=>{
  const controller=new AbortController(),calls=[],handlers={};
  const button={addEventListener(){},setAttribute(){}},card={querySelector:()=>button};
  const rows={querySelector:()=>card};
  const more={addEventListener:(name,fn)=>handlers[name]=fn};
  const host={querySelector:s=>s.includes('-rows')?rows:s.includes('-more')?more:{}};
  const root={querySelector:s=>s==='[data-game-dlc]'?host:null,addEventListener(){}};
  const context={document:{addEventListener(){}},editorStore:{seed:title=>title},mountDetailsMotion(){},scoreLabel:()=>'',clearTimeout(){},
    fetch:async url=>{calls.push(url);return Response.json({results:[],total:1,has_more:false});}};
  const source=readFileSync(new URL('../src/lib/media-detail-dlc.ts',import.meta.url),'utf8');
  runInNewContext(stripTypeScriptTypes(source.replace(/^import .*$/gm,'').replace(/export /g,''))+';globalThis.mount=mountDetailDlc;',context);
  const show=context.mount(root,42,controller.signal,{results:[{id:7}],limit:1,has_more:true});
  show();show();assert.deepEqual(calls,[]);
  handlers.click();await new Promise(setImmediate);
  assert.deepEqual(calls,['/api/proxy/tracking/games/works/42/children?offset=1&limit=1']);
});


test('DLC stays hidden until matching primary evidence confirms playable children, without fetching cards',()=>{
  const handlers={},controller=new AbortController();let requests=0;
  const tab={hidden:true,disabled:true,tabIndex:-1,dataset:{}};
  const host={querySelector:()=>({addEventListener(){}})};
  const root={querySelector:s=>s==='[data-game-dlc]'?host:tab,addEventListener:(name,fn)=>handlers[name]=fn};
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
  const root={querySelector:s=>s==='[data-game-dlc]'?host:tab,addEventListener:(name,fn)=>handlers[name]=fn};
  const context={document:{addEventListener(){}},location:{search:'?tab=dlc'},URLSearchParams,
    LOADING_REVEAL_WAIT_MS:100,setTimeout:()=>0,clearTimeout(){},fetch(){calls++;return new Promise(()=>{});}};
  const source=readFileSync(new URL('../src/lib/media-detail-dlc.ts',import.meta.url),'utf8');
  runInNewContext(stripTypeScriptTypes(source.replace(/^import .*$/gm,'').replace(/export /g,''))+';globalThis.mount=mountDetailDlc;',context);
  show=context.mount(root,42,controller.signal,{results:[],limit:24,has_more:false});
  const publish=()=>handlers['anylist:game-primary']({detail:{id:42,has_game_children:true}});
  publish();publish();show();
  assert.equal(calls,1);
  controller.abort();
});

test('prepared DLC reconciles the fresh viewer row once and opens with pending edits intact',()=>{
  const controller=new AbortController(),buttonEvents={};
  const button={addEventListener:(name,fn)=>buttonEvents[name]=fn,setAttribute(){}};
  const score={},card={querySelector:s=>s==='.game-dlc-score'?score:button};
  const rows={querySelector:()=>card};
  const host={querySelector:s=>s.includes('-rows')?rows:s.includes('-more')?{addEventListener(){}}:{}};
  const root={querySelector:s=>s==='[data-game-dlc]'?host:null,addEventListener(){}};
  let latest,opened,seeds=0;
  const document={addEventListener(){},dispatchEvent:event=>{opened=event.detail.title;}};
  const context={document,CustomEvent,scoreLabel:score=>String(score),mountDetailsMotion(){},
    gameCategoryName:status=>status,editorStore:{seed:title=>{
      seeds++;latest=title;
      return {...title,entry:{status:'completed',score:9,revision:2}};
    }}};
  const source=readFileSync(new URL('../src/lib/media-detail-dlc.ts',import.meta.url),'utf8');
  runInNewContext(stripTypeScriptTypes(source.replace(/^import .*$/gm,'').replace(/export /g,''))+';globalThis.mount=mountDetailDlc;',context);
  const show=context.mount(root,42,controller.signal,
    {results:[{id:7,type:'game',title:'Expansion',game_class:'expansion'}],limit:24,has_more:false});
  show();show();
  assert.equal(seeds,1);
  assert.equal(latest.entry,null);
  assert(Object.hasOwn(latest,'game_state'));
  buttonEvents.click();
  assert.equal(opened.entry.score,9);
  assert.equal(score.textContent,'9');
});

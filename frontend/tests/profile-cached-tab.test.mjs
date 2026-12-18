import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {runInNewContext} from 'node:vm';
import assert from 'node:assert/strict';
import test from 'node:test';
import {profilePanelHeader} from '../src/lib/profile-panel-request.ts';
import {FrontendBuildChanged,routeAssetUnavailable} from '../src/lib/frontend-build.ts';

const source=readFileSync(new URL('../src/lib/profile-shell.ts',import.meta.url),'utf8');
const select=source.slice(source.indexOf('  function select('),source.indexOf('  const target='));
const readPage=source.slice(source.indexOf('  async function readPage('),source.indexOf('  async function read('));
const tabs=['overview','movies','series','games','favorites','social','stats','stats/games','library'];
const settle=()=>new Promise(setImmediate);

function fixture(owner=false){
  const changes=[],requests=[],waiting=[],redirects=[],events=[],motions=[];
  const root=()=>({dataset:{},dispatchEvent(){},querySelector(){return null;},querySelectorAll(){return [];},prepend(){}});
  const outgoing={root:root(),ready:true,kind:'overview',summary:'saved'};
  const panels=new Map(tabs.map(key=>[key,{root:root(),ready:true,kind:key,title:key,checkedAt:Date.now()}]));
  panels.set('source',outgoing);
  const frame=root();
  const context={URL,Date,Event,CustomEvent,AbortSignal,AbortController,owner,viewer:'viewer',selection:0,refreshFlight:undefined,
    signal:new AbortController().signal,active:'source',wanted:'source',shown:outgoing.root,panels,progressRunning:false,
    host:{querySelector(){return null;}},nav:{setAttribute(){},removeAttribute(){},getBoundingClientRect(){return {top:0};}},
    isProfileList:key=>['movies','series','list','games'].includes(key),isProfileSummary:key=>['overview','favorites','social','library'].includes(key),
    profileLoadingFrame:()=>frame,setPanelWaiting:(node,on)=>waiting.push([node,on]),stopProgress(){},update(){},pruneLists(){},forget(){},scheduleRefresh(){},queueWarm(){},profileRefreshAge:60000,summaryRevision:0,
    location:{href:'https://example.test/user/other/movies',assign:url=>redirects.push(url)},window:{scrollTo(){}},scrollY:0,history:{state:{},replaceState(){}},visibilityPath:'/api/proxy/tracking/people/other/header',
    document:{body:{dataset:{cacheUser:'viewer'},toggleAttribute(){}},dispatchEvent:event=>events.push(event.type),title:'',
      createElement:()=>({dataset:{},setAttribute(){},addEventListener(){},append(){}})},
    fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve:(status=200,redirected=false)=>resolve({status,ok:status===200,redirected}),reject})),
    show:node=>{context.shown=node;changes.push(node);},profileTabDirection:(fromNav,from,to)=>Math.sign(tabs.indexOf(to)-tabs.indexOf(from)),settleProfileTab:(node,direction)=>motions.push([node,direction]),
    ProfileAccessChanged:class extends Error{},FrontendBuildChanged,routeAssetUnavailable,navigator:{onLine:true},
  };
  runInNewContext(stripTypeScriptTypes(select)+';this.select=select;',context);
  return {context,outgoing,frame,changes,requests,waiting,redirects,events,motions,
    switchTab:key=>context.select(key,`https://example.test/user/other/${key}`,false,true)};
}

for(const tab of tabs)test(`a ready visitor ${tab} tab opens immediately without another access request`,()=>{
  const f=fixture();f.switchTab(tab);
  assert.equal(f.context.shown,f.context.panels.get(tab).root);
  assert.deepEqual(f.changes,[f.context.panels.get(tab).root]);
  assert.equal(f.events.includes('anylist:route-progress-start'),false);
  assert.equal(f.requests.length,0);
  assert.deepEqual(f.motions,[[f.context.panels.get(tab).root,1]]);
  assert.deepEqual(f.waiting,[[f.outgoing.root,true],[f.outgoing.root,false]]);
});

test('switching back uses the previously displayed tab',()=>{
  const f=fixture();
  f.switchTab('favorites');f.switchTab('overview');
  assert.deepEqual(f.motions.map(([,direction])=>direction),[1,-1]);
});

test('a cached list animates its rows and stays still on reselection',()=>{
  const f=fixture(true),rows=[{},{}];
  f.context.panels.get('series').root.querySelectorAll=()=>rows;
  f.switchTab('series');f.switchTab('series');
  assert.deepEqual(f.motions,[[rows[0],1],[rows[1],1]]);
  assert.equal(f.changes.length,1);
});

test('a statistics tab switch animates results without moving its controls',()=>{
  const f=fixture(),results={};
  f.context.panels.get('stats').root.querySelector=()=>({querySelector:()=>results});
  f.switchTab('stats');
  assert.deepEqual(f.motions,[[results,1]]);
});

test('a non-tab selection leaves ready content settled',()=>{
  const f=fixture();
  f.context.select('movies','https://example.test/user/other/movies',false,false);
  assert.deepEqual(f.motions,[]);
});

for(const [status,redirected] of [[401,false],[403,false],[404,false],[200,true]])test(`fresh tab reads still reject access response ${status}, redirected=${redirected}`,async()=>{
  const ProfileAccessChanged=class extends Error{};
  const context={AbortSignal,signal:new AbortController().signal,ProfileAccessChanged,profilePanelHeader,
    fetch:async()=>({status,ok:status===200,redirected})};
  runInNewContext(stripTypeScriptTypes(readPage)+';this.readPage=readPage;',context);
  await assert.rejects(context.readPage('/user/other/movies',context.signal),ProfileAccessChanged);
});

test('a tab still being prepared cannot replace a newer ready selection',async()=>{
  const f=fixture();let finish;
  const first=f.context.panels.get('movies');first.preparing=new Promise(resolve=>finish=resolve);
  f.context.prepare=panel=>panel.preparing;
  f.switchTab('movies');assert.equal(f.context.shown,f.frame);
  f.switchTab('series');
  const latest=f.context.panels.get('series').root;
  assert.equal(f.context.shown,latest);
  finish();await settle();
  assert.equal(f.context.shown,latest);assert.deepEqual(f.changes,[f.frame,latest]);
});

test('ready owner tabs still switch immediately without a visibility request',()=>{
  const f=fixture(true);f.switchTab('movies');
  assert.equal(f.context.shown,f.context.panels.get('movies').root);
  assert.equal(f.requests.length,0);assert.equal(f.changes.includes(f.frame),false);
});

for(const cause of [new FrontendBuildChanged(),new TypeError('Failed to fetch dynamically imported module: /_astro/game-list.old.js')]){
  test(`an unusable runtime opens the selected profile URL in a new document (${cause.constructor.name})`,async()=>{
    const f=fixture(true);
    f.context.panels.get('games').ready=false;
    f.context.read=async()=>{throw cause;};
    f.switchTab('games');
    await settle();
    assert.deepEqual(f.redirects,['https://example.test/user/other/games']);
  });
}

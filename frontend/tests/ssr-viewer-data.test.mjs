import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {runInNewContext} from 'node:vm';
import {needsPageContext,resolveViewerContext} from '../src/lib/viewer-context.ts';
const read=path=>readFileSync(new URL(path,import.meta.url),'utf8');
const deferred=()=>{let resolve;const promise=new Promise(done=>resolve=done);return {promise,resolve};};
const fullContext = (id, rest={}) => ({user:{id}, settings:{has_rpdb_key:true}, profile:{}, preferences:{}, ...rest});

test('SSR profile consumers share one private read per request, including failures and anonymous defaults',async()=>{
  const requests=[];
  const source=stripTypeScriptTypes(read('../src/lib/viewer-profile-preferences.ts')).replace(/^import .*;$/gm,'').replace('export function','function');
  const load=runInNewContext(source+';viewerProfilePreferences',{api:{profile:{get:token=>{
    requests.push(token);return token==='failed'?Promise.reject(new Error('unavailable')):Promise.resolve({avatar_url:token});
  }}}});
  const a={token:'a'},b={token:'b'},failed={token:'failed'};
  assert.equal(load(a),load(a));assert.equal((await load(b)).avatar_url,'b');
  assert.equal((await load(a)).avatar_url,'a');
  assert.equal(await load(failed),null);assert.equal(await load(failed),null);
  assert.equal(await load({}),null);assert.deepEqual(requests,['a','b','failed']);
});

test('optional notifications coalesce per request and failure does not reject essential page data',async()=>{
  const source=stripTypeScriptTypes(read('../src/lib/viewer-notifications.ts')).replace(/^import .*;$/gm,'').replace('export function','function');
  const requests=[],pending=deferred();
  const load=runInNewContext(source+';viewerNotifications',{tracker:(_,token)=>{requests.push(token);return token==='failed'?Promise.reject(new Error('optional unavailable')):pending.promise;}});
  const locals={token:'a',user:{id:1}};
  assert.equal(load(locals),load(locals));
  assert.equal(await load({user:{id:2},token:'failed'}),null);
  assert.equal(await load({}),null);
  pending.resolve({results:[]});await load(locals);
  assert.deepEqual(requests,['a','failed']);
});

test('page requests select full/essential context or session-only validation',async()=>{
  for(const [pathname,profilePanel,isStaticAsset,expected] of [
    ['/title/1',false,false,'full'],['/user/a',true,false,'essential'],
    ['/login',false,false,'me'],['/register',false,false,'me'],['/logout',false,false,'me'],
    ['/api/proxy/tracking/notifications',false,false,'me'],['/asset.js',false,true,'me'],
  ]){
    const calls=[],context=fullContext(1);
    const auth={pageContext:async(_,notifications)=>{calls.push(notifications?'full':'essential');return context;},
      me:async()=>{calls.push('me');return context.user;}};
    const result=await resolveViewerContext(auth,'private',{pathname,profilePanel,isStaticAsset});
    assert.deepEqual(calls,[expected]);assert.equal(result.user,context.user);
    assert.equal(result.pageContext,expected==='me'?undefined:context);
    assert.equal(needsPageContext(pathname,isStaticAsset),expected!=='me');
  }
});

test('context failures preserve session validation and propagate actual auth rejection',async()=>{
  const calls=[],auth={pageContext:async()=>{calls.push('context');throw new Error('unavailable');},
    me:async()=>{calls.push('me');return {id:1};}};
  assert.equal((await resolveViewerContext(auth,'a',{pathname:'/browse',isStaticAsset:false})).user.id,1);
  assert.deepEqual(calls,['context','me']);
  auth.me=async()=>{throw new Error('API 401 invalid');};
  await assert.rejects(resolveViewerContext(auth,'a',{pathname:'/browse',isStaticAsset:false}),/API 401/);
});

test('only title and requested profile pages opt in to library availability',async()=>{
  const choices=[];
  const auth={pageContext:async(_token,_notifications,availability)=>{
    choices.push(availability);return fullContext(1);
  },me:async()=>{throw new Error('unexpected auth retry');}};
  for(const [pathname,profilePanel] of [
    ['/title/1',false],['/user/alex/movies',false],['/user/alex/movies',true],
    ['/user/alex/library',true],['/browse',false],
  ]){
    const url=new URL(pathname,'https://example.test');
    await resolveViewerContext(auth,'private',{url,pathname,isStaticAsset:false,profilePanel});
  }
  assert.deepEqual(choices,[true,'alex',undefined,'alex',undefined]);
});

test('Overview reuses authenticated context and treats target denial as a page result',async()=>{
  const calls=[];
  const overview={status_code:200,data:{screen_activity:[{rating_breakdown:{series_score:9,season_scores:{1:8}}}]}};
  const denied={status_code:403,data:null};
  const unavailable={status_code:503,data:null};
  const auth={profileOverviewPageContext:async(token,name,params)=>{
    calls.push([token,name,params]);
    return name!=='alex'
      ? {user:{id:42},profile:null,settings:null,preferences:null,viewer_revision:'known',overview:name==='other'?denied:unavailable}
      : fullContext(42,{viewer_revision:'known',overview});
  },pageContext:async()=>assert.fail('separate page context'),me:async()=>assert.fail('separate session check')};
  const visit=(pathname,profilePanel)=>resolveViewerContext(auth,'overview-fixture',{
    url:new URL(pathname,'https://example.test'),pathname,isStaticAsset:false,profilePanel
  });
  assert.equal((await visit('/user/alex',false)).pageContext.overview,overview);
  const second=await visit('/user/other',true);
  assert.equal(second.pageContext.overview,denied);
  assert.equal(second.pageContext.settings.has_rpdb_key,true);
  assert.equal((await visit('/user/unavailable',true)).pageContext.overview,unavailable);
  assert.deepEqual(calls,[
    ['overview-fixture','alex',{include_notifications:true,include_library_availability:true,viewer_revision:undefined}],
    ['overview-fixture','other',{include_notifications:false,viewer_revision:'known'}],
    ['overview-fixture','unavailable',{include_notifications:false,viewer_revision:'known'}]
  ]);
});

test('Overview uses an in-flight validated revision across cache expiry once',async()=>{
  const realNow=Date.now;
  const start=realNow();
  const hints=[];
  const overview={status_code:200,data:{}};
  const auth={profileOverviewPageContext:async(_token,_name,{viewer_revision})=>{
    hints.push(viewer_revision);
    if(!viewer_revision)return fullContext(42,{viewer_revision:'known',overview});
    Date.now=()=>start+60_001;
    return {user:{id:42},profile:null,settings:null,preferences:null,viewer_revision:'known',overview};
  },pageContext:async()=>assert.fail('duplicate read after expiry'),me:async()=>assert.fail('unexpected auth retry')};
  const url=new URL('https://example.test/user/alex');
  const visit=()=>resolveViewerContext(auth,'overview-expiry',{url,pathname:url.pathname,isStaticAsset:false});
  try{
    Date.now=()=>start;
    await visit();
    Date.now=()=>start+59_999;
    assert.equal((await visit()).pageContext.overview,overview);
    await visit();
  }finally{Date.now=realNow;}
  assert.deepEqual(hints,[undefined,'known',undefined]);
});

test('signed-in Statistics SSR requests its scope with the same page context',async()=>{
  const calls=[];
  const context=fullContext(1,{statistics:{status_code:200,data:{generation:7}}});
  const auth={statisticsPageContext:async(...args)=>{calls.push(args);return context;},
    pageContext:async()=>{throw new Error('separate page context');},me:async()=>{throw new Error('separate session check');}};
  for(const [path,panel,params] of [
    ['/user/alex/stats?section=actors&media=series',false,{domain:'screen',media_type:'series',include_notifications:true,include_library_availability:true}],
    ['/user/alex/stats/games?section=developers&sort=time&page=99',true,{domain:'game',section:'developers',sort:'time',include_notifications:false}],
  ]){
    const url=new URL(path,'https://example.test');
    const result=await resolveViewerContext(auth,'private',{url,pathname:url.pathname,isStaticAsset:false,profilePanel:panel});
    assert.equal(result.pageContext,context);
    assert.deepEqual(calls.shift(),['private','alex',params]);
  }
});

test('signed-in details reuse their current context and keep title data scoped to the request',async()=>{
  const calls=[];
  const auth={
    detailPageContext:async(...args)=>{
      calls.push(args);
      const [,kind,id,revision]=args;
      const status_code=id===99?404:id===98?503:200;
      const detail={status_code,data:status_code===200?{id,kind}:null};
      return revision==='known'
        ? {user:{id:42},profile:null,preferences:null,settings:null,viewer_revision:'known',detail}
        : fullContext(42,{viewer_revision:'known',detail});
    },
    pageContext:async()=>assert.fail('separate page context'),me:async()=>assert.fail('separate session check'),
  };
  const visit=path=>{
    const url=new URL(path,'https://example.test');
    return resolveViewerContext(auth,'detail-fixture',{url,pathname:url.pathname,isStaticAsset:false,deviceCountry:'DE'});
  };
  for(const [path,kind,id,revision,country,requirements,status_code] of [
    ['/title/12','title',12,undefined,undefined,undefined,200],['/games/34/','game',34,'known','DE',false,200],
    ['/games/34/?tab=requirements','game',34,'known','DE',true,200],
    ['/title/99','title',99,'known',undefined,undefined,404],['/games/98','game',98,'known','DE',false,503],
  ]){
    const result=await visit(path);
    assert.deepEqual(calls.shift(),['detail-fixture',kind,id,revision,country,requirements]);
    assert.equal(result.pageContext.settings.has_rpdb_key,true);
    assert.deepEqual(result.pageContext.detail,{status_code,data:status_code===200?{id,kind}:null});
  }
});

test('signed-in contributor pages use one combined response with route-specific query parameters',async()=>{
  const calls=[];
  const auth={
    contributorPageContext:async(token,kind,key,params,revision)=>{
      calls.push([kind,key,Object.fromEntries(params),revision]);
      const contributor={status_code:200,data:{key}};
      return revision === 'contributor-revision'
        ? {user:{id:42},profile:null,preferences:null,settings:null,viewer_revision:revision,contributor}
        : fullContext(42,{viewer_revision:'contributor-revision',contributor});
    },
    pageContext:async()=>assert.fail('separate page context'),me:async()=>assert.fail('separate session check'),
  };
  for(const [path,kind,key,params,revision,reload] of [
    ['/actors/77?domain=movies-series','person','tmdb:77',{media_type:'all',role:'actor'},undefined],
    ['/person/tmdb%3A77?role=staff&media_type=series','person','tmdb:77',{media_type:'series',role:'staff'},'contributor-revision'],
    ['/studio/catalogue:92?role=actor&list_scope=in','studio','catalogue:92',{list_scope:'in'},'contributor-revision'],
    ['/studio/catalogue:92?list_scope=in','studio','catalogue:92',{list_scope:'in'},undefined,true],
  ]){
    const url=new URL(path,'https://example.test');
    const result=await resolveViewerContext(auth,'contributor-fixture',{url,pathname:url.pathname,isStaticAsset:false,reload});
    assert.deepEqual(calls.shift(),[kind,key,{...params,defer_cold:'true'},revision]);
    assert.deepEqual(result.pageContext.contributor.data,{key});
  }
  const url=new URL('https://example.test/person/catalogue:77?role=staff');
  await resolveViewerContext(auth,'contributor-fixture',{url,pathname:url.pathname,isStaticAsset:false,completeContributor:true});
  assert.deepEqual(calls.shift()[2],{role:'staff'});
});

test('a rejected detail session skips fallback while an unavailable combined route can use normal delivery',async()=>{
  const request={pathname:'/title/1',isStaticAsset:false};
  let pageReads=0;
  const context=fullContext(1);
  const auth={detailPageContext:async()=>{throw new Error('API 404: route unavailable');},
    pageContext:async()=>{pageReads++;return context;},me:async()=>assert.fail('unexpected auth retry')};
  assert.equal((await resolveViewerContext(auth,'detail-fallback',request)).pageContext,context);
  auth.detailPageContext=async()=>{throw new Error('API 401: revoked');};
  await assert.rejects(resolveViewerContext(auth,'detail-fallback',request),/API 401/);
  assert.equal(pageReads,1);
});

test('concurrent SSR viewers keep separate context and do not repeat successful authentication',async()=>{
  const waiting=deferred(),first=fullContext(1),second=fullContext(2);
  const auth={pageContext:async token=>token==='a'?waiting.promise:second,
    me:async()=>{throw new Error('duplicate authentication');}};
  const a=resolveViewerContext(auth,'a',{pathname:'/browse',isStaticAsset:false});
  assert.equal((await resolveViewerContext(auth,'b',{pathname:'/browse',isStaticAsset:false})).pageContext,second);
  waiting.resolve(first);assert.equal((await a).pageContext,first);
});

test('SSR reuses matching private state, always using the current shell fields and notification feed',async()=>{
  const token = 'retained-viewer-session';
  const shell = value => ({user:{id:123}, profile:{country:value}, preferences:{sort:value},
    settings:{time_format_24h:value === 'DE'}, viewer_revision:value, notifications:{pending:1}});
  const calls = [];
  let current = shell('DE');
  const auth = {
    pageContext: async (session, _, availability, revision) => {
      calls.push({session, availability, revision});
      if (session !== token) return {...shell('FR'), user:{id:456}};
      return revision === current.viewer_revision
        ? {...current, profile:null, preferences:null, settings:null, notifications:{pending:2}}
        : current;
    },
    me: async () => ({id:123}),
  };
  const visit = (pathname, extras={}) => resolveViewerContext(auth, token, {pathname,isStaticAsset:false,...extras});
  await visit('/title/1');
  const hit = await visit('/browse');
  assert.equal(hit.pageContext.profile.country, 'DE');
  assert.equal(hit.pageContext.settings.time_format_24h, true);
  assert.equal(hit.pageContext.notifications.pending, 2);
  assert.equal(calls.at(-1).revision, 'DE');

  current = shell('GB');
  assert.equal((await visit('/title/1')).pageContext.profile.country, 'GB');
  assert.equal(calls.at(-1).revision, 'DE');
  assert.equal((await resolveViewerContext(auth, 'different-session', {pathname:'/browse',isStaticAsset:false}))
    .pageContext.profile.country, 'FR');
  assert.equal(calls.at(-1).revision, undefined);
  await visit('/title/1', {reload:true});
  assert.equal(calls.at(-1).revision, undefined);
  const now = Date.now;
  try {
    Date.now = () => now()+61_000;
    await visit('/browse');
    assert.equal(calls.at(-1).revision, undefined);
  } finally { Date.now = now; }
  await visit('/logout');
  await visit('/browse');
  assert.equal(calls.at(-1).revision, undefined);
});

test('SSR expiry evicts an idle context even when its wall-clock age has not changed',async t=>{
  t.mock.timers.enable({apis:['setTimeout']});
  const hints = [];
  const auth = {
    pageContext: async (_, _notifications, _availability, revision) => {
      hints.push(revision);
      return fullContext(4,{viewer_revision:'idle'});
    },
  };
  const visit = () => resolveViewerContext(auth, 'idle-expiry', {pathname:'/browse',isStaticAsset:false});
  await visit();
  t.mock.timers.tick(60_000);
  await visit();
  assert.deepEqual(hints, [undefined, undefined]);
});

test('requests started before logout, rejection or reload cannot repopulate invalidated contexts',async()=>{
  for (const invalidation of ['logout', 'rejected', 'reload']) {
    const waiting = deferred();
    const hints = [];
    const auth = {
      pageContext: async (_, _notifications, _availability, revision) => {
        hints.push(revision);
        if (hints.length === 1) return waiting.promise;
        if (hints.length === 2 && invalidation === 'rejected') throw new Error('API 401: revoked');
        return fullContext(5);
      },
      me: async () => ({id:5}),
    };
    const visit = (pathname='/browse', reload=false) => resolveViewerContext(
      auth, 'pending-'+invalidation, {pathname,isStaticAsset:false,reload});
    const old = visit();
    if (invalidation === 'logout') await visit('/logout');
    else if (invalidation === 'reload') await visit('/browse', true);
    else await assert.rejects(visit(), /API 401/);
    waiting.resolve(fullContext(5,{viewer_revision:'stale'}));
    await old;
    await visit();
    assert.equal(hints.at(-1), undefined);
  }
});

test('Statistics SSR falls back for an unavailable route and skips retries for an expired session',async()=>{
  const url=new URL('https://example.test/user/alex/stats');
  const request={url,pathname:url.pathname,isStaticAsset:false};
  const context=fullContext(1);
  let pageReads=0;
  const auth={statisticsPageContext:async()=>{throw new Error('API 404: route unavailable');},
    pageContext:async()=>{pageReads++;return context;},me:async()=>{throw new Error('unexpected auth retry');}};
  assert.equal((await resolveViewerContext(auth,'private',request)).pageContext,context);
  auth.statisticsPageContext=async()=>{throw new Error('API 401: session expired');};
  await assert.rejects(resolveViewerContext(auth,'expired',request),/API 401/);
  assert.equal(pageReads,1);
});

test('page context supplies private preferences and profile without repeat API reads',async()=>{
  const profileSource=stripTypeScriptTypes(read('../src/lib/viewer-profile-preferences.ts')).replace(/^import .*;$/gm,'').replace('export function','function');
  const profile=runInNewContext(profileSource+';viewerProfilePreferences',{api:{profile:{get:()=>{throw new Error('duplicate profile read');}}}});
  const value={avatar_url:'/private/1'},locals={token:'a',pageContext:{profile:value}};
  assert.equal(await profile(locals),value);
});

test('library availability reuses a true or false context and deduplicates legacy lookup within a request',async()=>{
  const source=stripTypeScriptTypes(read('../src/lib/streaming-library-availability.ts'))
    .replace(/^import .*;$/gm,'').replace('export function','function');
  const calls=[];
  const available=runInNewContext(source+';hasStreamingLibraryConnection',{
    api:{auth:{getConnections:async token=>{
      calls.push(token);
      if(token==='offline')throw new Error('unavailable');
      return [{type:'jellyfin'},{type:'nuvio'}];
    }}},
  });
  assert.equal(await available({token:'a',pageContext:{has_streaming_library:true}}),true);
  assert.equal(await available({token:'b',pageContext:{has_streaming_library:false}}),false);
  assert.equal(await available({}),false);
  const legacy={token:'legacy',pageContext:{}};
  assert.equal(available(legacy),available(legacy));
  assert.equal(await available(legacy),true);
  assert.equal(await available({token:'offline'}),false);
  assert.deepEqual(calls,['legacy','offline']);
});

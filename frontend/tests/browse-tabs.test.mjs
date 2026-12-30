import assert from 'node:assert/strict';
import test from 'node:test';
import {browseTab,browseTabHref,createBrowseTabContext,createBrowseTabs,setBrowsePanelUrl} from '../src/lib/browse-tabs.ts';
import {browseHomeHref,browseShortcutHref,browseListHref} from '../src/lib/browse-navigation.ts';
import {browseRequestParams} from '../src/lib/browse-view.ts';
import {gameBrowseRequest,gameBrowseValues} from '../src/lib/game-browse-data.ts';
import {mediaDomains} from '../src/lib/media-domains.ts';

test('Browse opens Movies by default and respects enabled media domains',()=>{
  const domains=mediaDomains({can_access_games:true,show_game_discovery:true});
  assert.equal(browseHomeHref(domains),'/browse');
  assert.equal(browseHomeHref({...domains,can_access_games:false}),'/browse');
  assert.equal(browseHomeHref({...domains,show_movies_series:false}),'/browse/games');
  assert.equal(browseHomeHref({...domains,show_movies_series:false,can_access_games:false,show_game_discovery:false}),'/browse');
});

test('profile empty-state links use the exact Browse route for each media type', () => {
  assert.equal(browseListHref('movie'), '/browse?type=movie');
  assert.equal(browseListHref('series'), '/browse?type=series');
  assert.equal(browseListHref('game'), '/browse/games');
  assert.equal(browseTab(new URL(browseListHref('movie'), 'https://example.test')), 'movie');
  assert.equal(browseTab(new URL(browseListHref('series'), 'https://example.test')), 'series');
  assert.equal(browseTab(new URL(browseListHref('game'), 'https://example.test')), 'game');
});

test('Browse shortcuts open the selected category with the existing ranking and timeline requests',()=>{
  for (const tab of ['movie','series','game']) {
    for (const shortcut of ['trending','newest','upcoming']) {
      const url = new URL(browseShortcutHref(tab,shortcut),'https://example.test');
      assert.equal(browseTab(url),tab);
      assert.equal(url.searchParams.get('view'),shortcut === 'trending' ? null : 'timeline');
      const today = '2026-11-25';
      if (tab === 'game') {
        const values = gameBrowseValues(url.searchParams);
        const request = new URL(gameBrowseRequest(values,24,null,today),'https://example.test').searchParams;
        assert.equal(request.get('category'),shortcut === 'upcoming' ? 'newest' : shortcut);
        assert.equal(request.get('status'),shortcut === 'upcoming' ? 'upcoming' : null);
        assert.equal(request.get('timeline'),shortcut === 'trending' ? null : 'true');
      } else {
        const request = browseRequestParams(url.searchParams,today);
        assert.equal(request.get('sort'),shortcut);
        assert.equal(request.get('end'),shortcut === 'newest' ? today : null);
        assert.equal(request.get('timeline'),shortcut === 'trending' ? null : 'true');
      }
    }
  }
});

test('cold and retained tabs share live search and layout with compatible screen filters',()=>{
  const context=createBrowseTabContext();
  context.capture('movie',new URLSearchParams('q=Alien&view=timeline&genres=18,878,53&start=1990-01-01&end=2026-12-31&provider=8&region=DE&min_score=7'),true);
  const game=context.forTab('game');
  assert.equal(browseTabHref('game',game.values),'/browse/games?q=Alien&view=timeline');
  const series=context.forTab('series');
  assert.equal(series.moreOpen,true);
  assert.equal(series.values.get('genres'),'18,10765');
  assert.equal(series.values.get('provider'),'8');
  assert.equal(series.values.get('region'),'DE');
  assert.equal(series.values.get('start'),'1990-01-01');
  assert.equal(series.values.get('end'),'2026-12-31');
  assert.equal(series.values.get('min_score'),'7');
  context.capture('series',series.values,true);
  assert.equal(context.forTab('movie').values.get('genres'),'18,878,53');
  context.capture('game',new URLSearchParams('q=Control&view=grid&genres=igdb.genre:5'),false);
  const movie=context.forTab('movie');
  const target=new URL(browseTabHref('movie',movie.values,'/browse?sort=score&view=timeline&cinema=1'),'https://example.test');
  assert.equal(target.searchParams.get('q'),'Control');
  assert.equal(target.searchParams.has('view'),false);
  assert.equal(target.searchParams.get('provider'),'8');
  assert.equal(target.searchParams.get('sort'),'score');
  assert.equal(target.searchParams.get('cinema'),'1');
  assert.equal(movie.moreOpen,true);
});

test('upcoming carries across all tabs and replaces the retained Games status',()=>{
  const context = createBrowseTabContext();
  context.capture('movie', new URLSearchParams('sort=upcoming&view=timeline'));
  const series = new URL(browseTabHref('series', context.forTab('series').values), 'https://example.test');
  assert.equal(series.searchParams.get('status'), 'upcoming');
  assert.equal(browseRequestParams(series.searchParams).get('sort'), 'upcoming');
  context.capture('series', series.searchParams);
  assert.equal(context.forTab('movie').values.get('status'), 'upcoming');

  const game = new URL(browseTabHref('game', context.forTab('game').values, '/browse/games?status=released'), 'https://example.test');
  assert.equal(game.searchParams.get('status'), 'upcoming');
  context.capture('game', game.searchParams);
  assert.equal(context.forTab('series').values.get('status'), 'upcoming');
});

test('released and finished map both ways, including over a retained upcoming sort',()=>{
  const context = createBrowseTabContext();
  context.capture('game', new URLSearchParams('status=released'));
  const series = new URL(browseTabHref('series', context.forTab('series').values, '/browse?type=series&sort=upcoming&status=upcoming'), 'https://example.test');
  assert.equal(series.searchParams.get('status'), 'finished');
  assert.equal(browseRequestParams(series.searchParams).get('sort'), 'newest');
  context.capture('series', new URLSearchParams('status=finished'));
  assert.equal(context.forTab('movie').values.get('status'), 'released');
  assert.equal(context.forTab('game').values.get('status'), 'released');
  context.capture('series', new URLSearchParams('status='));
  const movie = new URL(browseTabHref('movie', context.forTab('movie').values, '/browse?status=released'), 'https://example.test');
  assert.equal(movie.searchParams.has('status'), false);
  assert.equal(new URL(browseTabHref('game', context.forTab('game').values, '/browse/games?status=released'), 'https://example.test').searchParams.has('status'), false);
});

test('a Series-only status survives a round trip through Movies and the Games Timeline',()=>{
  const context = createBrowseTabContext();
  context.capture('series', new URLSearchParams('status=airing'));
  const movie = context.forTab('movie').values;
  assert.equal(movie.get('status'), '');
  context.capture('movie', movie);
  assert.equal(context.forTab('series').values.get('status'), 'airing');
  context.capture('game',gameBrowseValues(new URLSearchParams('view=timeline')));
  assert.equal(context.forTab('series').values.get('status'), 'airing');
});

test('a direct Games Timeline carries its default Released status to the screen tabs',()=>{
  const context = createBrowseTabContext();
  context.capture('game',gameBrowseValues(new URLSearchParams('view=timeline')));
  assert.equal(context.forTab('series').values.get('status'), 'finished');
  assert.equal(context.forTab('movie').values.get('status'), 'released');
});

test('a retained tab is returned synchronously and warming shares the demand load',async()=>{
  const controller=new AbortController();let finish,calls=0;
  const tabs=createBrowseTabs(()=>{calls++;return new Promise(resolve=>{finish=resolve;});},controller.signal);
  const movie={filters:'Drama',cards:[1,2],image:{decoded:true}};
  tabs.set('movie',movie);assert.equal(tabs.peek('movie'),movie);
  const warm=tabs.get('game'),demand=tabs.get('game');assert.equal(warm,demand);assert.equal(calls,1);
  finish({cards:[3]});await warm;
  assert.equal(await tabs.get('movie'),movie);assert.equal(calls,1);
  assert.equal(tabs.peek('movie').image,movie.image);
});

test('a failed tab load can retry and a departing shell cannot retain late data',async()=>{
  const controller=new AbortController();let calls=0,finish;
  const tabs=createBrowseTabs(async()=>{if(!calls++)throw new Error('offline');return new Promise(resolve=>{finish=resolve;});},controller.signal);
  await assert.rejects(tabs.get('series'));
  const next=tabs.get('series');controller.abort();finish({cards:[1]});
  await assert.rejects(next,{name:'AbortError'});assert.equal(tabs.peek('series'),undefined);
});

test('Browse routes resolve distinct panels without treating other pages as tab switches',()=>{
  assert.equal(browseTab(new URL('https://example.test/browse?type=series')),'series');
  assert.equal(browseTab(new URL('https://example.test/browse')),'movie');
  assert.equal(browseTab(new URL('https://example.test/browse/games')),'game');
  assert.equal(browseTab(new URL('https://example.test/browse/games/')),'game');
  assert.equal(browseTab(new URL('https://example.test/browse/?type=series')),'series');
  assert.equal(browseTab(new URL('https://example.test/title/1')),undefined);
});

test('a hidden panel can finish loading without overwriting the visible URL',t=>{
  const original=Object.getOwnPropertyDescriptor(globalThis,'history');
  const calls=[],state={astro:'retained'};
  Object.defineProperty(globalThis,'history',{configurable:true,value:{state,replaceState:(...args)=>calls.push(args)}});
  t.after(()=>{if(original)Object.defineProperty(globalThis,'history',original);else delete globalThis.history;});
  const root={dataset:{},isConnected:true,hidden:true,inert:true,dispatchEvent(){},hasAttribute:()=>false};
  setBrowsePanelUrl(root,'/browse?type=series&q=Drama');
  assert.equal(root.dataset.browseUrl,'/browse?type=series&q=Drama');assert.equal(calls.length,0);
  root.hidden=root.inert=false;
  setBrowsePanelUrl(root,'/browse?type=series&q=New');
  assert.equal(calls.length,1);assert.equal(calls[0][0],state);
});

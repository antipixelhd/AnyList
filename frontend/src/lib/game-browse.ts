import {browseElement,browsePanelActive,consumeBrowseInteractionPosition,saveBrowseReturnView,setBrowsePanelUrl} from './browse-tabs';
import {createPrediction,paginationPosition} from './predictive-loading';
import {editorStore,type EditorTitle} from './editor-store';
import {bindBrowseCardActions,bindBrowseCardTouch,paintBrowseCardState,restoreBrowseItemState,type BrowseItem} from './browse-card-actions';
import {browseCardKey,browseCardHref} from './browse-card-data';
import {createBrowseCard,retainBrowsePrefix} from './browse-card-render';
import {prepareBrowsePoster,createBrowseLoading,handoffBrowseSkeletons,trackBrowseSkeleton} from './browse-loading';
import {createBrowseCache,waitForBrowseRequest,waitWithBrowsePreview} from './browse-cache';
import {readVerifiedGamePage,gameBrowseCacheable,type GameVerificationPage} from './game-browse-verification';
import {initializeMobileBrowseFilters} from './browse-mobile-filters';
import {initializeBrowseMenus} from './browse-menus';
import {initializeBrowseRanges} from './browse-ranges';
import {initializeBrowseSort} from './browse-sort';
import {createBrowsePaginationDemand} from './browse-pagination';
import {appendBrowseTimeline} from './browse-timeline';
import {genreSelectionLabel} from './browse-view';
import {formatDate} from './date-time';
import {gameBrowseValues,gameBrowseIsCategories,gameBrowseHasFilters,gameBrowseCategory,gameBrowseSnapshot,gameBrowseRequest,gameBrowseHref,gameBrowseStatus,gamePlatformSelection,gameSourceContext,type GamePlatformGroup} from './game-browse-data';
import {createBrowseFacetLoader} from './browse-facet-loading';
import {writeReturnSeed} from './return-view-cache';

const MAX_AUTOMATIC_PAGES = 8;

type Payload=GameVerificationPage&{results:BrowseItem[];has_more:boolean;cursor?:string|null;source?:string;source_at?:number|null;fetched_at?:string|null;partial?:boolean;stale?:boolean;coverage_limited?:boolean};
type Shelf={key:string;title:string;payload:Payload|null};
class BrowseReadError extends Error {status:number;constructor(message:string,status:number){super(message);this.status=status;}}

/** Games supplies retrieval/progress semantics; the visible controls and cards are shared. */
export function initializeGameBrowse(root:HTMLElement,signal:AbortSignal){
  root.dataset.enhanced='';root.dataset.browseScripted='';
  const canEdit=document.body.dataset.gamesApproved==='true';
  if(canEdit)editorStore.scope(document.body.dataset.cacheUser||'anonymous');
  const find=<T extends HTMLElement>(selector:string)=>browseElement<T>(root,selector);
  const form=find<HTMLFormElement>('[data-browse-form]');
  const field=(name:string)=>form.elements.namedItem(name) as HTMLInputElement|HTMLSelectElement;
  const status=field('status') as HTMLSelectElement;
  initializeMobileBrowseFilters(form,signal);initializeBrowseMenus(form,signal);
  const paintRanges=()=>{
    initializeBrowseRanges(form,signal,'min_metacritic');
    initializeBrowseRanges(form,signal,'min_igdb_score');
  };
  const initial=JSON.parse(find('#game-browse-data').textContent||'{}');
  const groups=initial.facets.platform_groups as GamePlatformGroup[];
  const initialValues=new URLSearchParams(initial.values);
  const selectedPlatforms=new Set((field('platforms').value||'').split(',').filter(Boolean));
  const sections=find('[data-browse-sections]'),grid=find('[data-browse-results]'),region=find('[data-browse-region]');
  const template=find<HTMLTemplateElement>('[data-browse-template]');
  const skeleton=find('[data-browse-skeleton]'),loadingView=createBrowseLoading(region,skeleton);
  const error=find('[data-browse-error]'),notice=find('[data-browse-notice]'),empty=find('[data-browse-empty]');
  const more=find<HTMLButtonElement>('[data-browse-more]'),end=find('[data-browse-end]');
  const curated=find<HTMLButtonElement>('[data-browse-curated]');
  const shelves=new Map<string,Shelf>((initial.sections as Shelf[]).map(s=>[s.key,s]));
  const cache=createBrowseCache<Payload>(),items=new Map<HTMLElement,BrowseItem>(),readyPosters=new Set<string>();
  const prediction=createPrediction<Payload>(async(path,requestSignal)=>json(path,requestSignal),signal);
  const seen=new Set<string>();
  const edits=new Map<number,{version:number;status:string|null;score:number|null}>();
  let writeVersion=0,generation=0,request:AbortController|undefined;
  let loading=false,presentedCategories=initial.categories,paintedTimeline=initialValues.get('view')==='timeline';
  let payload=initial.payload as Payload,activeValues=initialValues.toString(),retryAppend=false,syncing=false;
  const values=()=>{
    const result=new URLSearchParams();
    for(const key of ['q','sort','genres','platforms','start','end','min_metacritic','min_igdb_score','view','status','unfiltered']){const value=field(key).value.trim();if(value)result.set(key,value);}
    return gameBrowseValues(result);
  };
  const refreshSelect=(select:HTMLInputElement|HTMLSelectElement)=>select.dispatchEvent(new Event('input',{bubbles:true}));
  const syncSort=initializeBrowseSort(root,signal,()=>changed(),undefined,{
    defaultFilteredSort:()=>status.value?'newest':'trending',hasFilters:gameBrowseHasFilters,
  });
  const syncItem=(updated:BrowseItem)=>{
    const same=(item:BrowseItem)=>item.type==='game'&&(!!item.id&&item.id===updated.id||!!item.igdb_id&&item.igdb_id===updated.igdb_id);
    const state={id:updated.id,list_status:updated.list_status,score:updated.score};
    for(const page of cache.values())for(const item of page.results)if(same(item))Object.assign(item,state);
    for(const [card,item] of items)if(same(item)){
      Object.assign(item,state);paintBrowseCardState(card,item);
      const href=browseCardHref(item);if(href)card.querySelectorAll<HTMLAnchorElement>('a').forEach(link=>link.href=href);
    }
  };
  let contextAt=Number(root.dataset.returnCheckedAt)||Date.now();
  root.dataset.returnCheckedAt=String(contextAt);
  root.addEventListener('anylist:browse-active',event=>{
    const returned=(event as CustomEvent<{restored?:boolean}>).detail?.restored;
    if(!canEdit||loading||!returned&&Date.now()-contextAt<60_000)return;
    contextAt=Date.now();const started=writeVersion;
    root.dataset.returnCheckedAt=String(contextAt);
    const candidates=returned?[...items].filter(([card])=>{const rect=card.getBoundingClientRect();return rect.bottom>0&&rect.top<innerHeight;}).map(([,item])=>item):[...items.values()];
    const ids=[...new Set(candidates.map(item=>item.id).filter((id):id is number=>!!id))];
    void(async()=>{
      for(let offset=0;offset<ids.length&&!signal.aborted;offset+=80){
        try{
          const response=await fetch('/api/proxy/tracking/games/state',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({work_ids:ids.slice(offset,offset+80)}),signal});
          if(!response.ok)continue;
          const states=await response.json();if(signal.aborted)return;
          for(const state of states){
            const id=state.subject.catalogue_id;
            if((edits.get(id)?.version||0)>started||editorStore.hasPendingSubject({kind:'game',catalogue_id:id}))continue;
            editorStore.invalidateSubject({kind:'game',catalogue_id:id});
            syncItem({type:'game',id,title:state.title,list_status:state.listed?state.status:null,score:state.score});
          }
        }catch{/* Keep mounted results usable when the background check fails. */}
      }
    })();
  },{signal});
  document.addEventListener('anylist:game-resolved',event=>{
    const resolved=(event as CustomEvent<{igdb_id:number;id:number}>).detail;
    for(const page of cache.values())for(const item of page.results)if(item.igdb_id===resolved.igdb_id)item.id=resolved.id;
    for(const [card,item] of items)if(item.igdb_id===resolved.igdb_id){item.id=resolved.id;const href=browseCardHref(item);if(href)card.querySelectorAll<HTMLAnchorElement>('a').forEach(link=>link.href=href);}
  },{signal});
  if(canEdit)document.addEventListener('anylist:editor-state',event=>{
    const title=(event as CustomEvent<EditorTitle>).detail;if(title.type!=='game'||!title.id)return;
    edits.set(title.id,{version:++writeVersion,status:title.entry?.status||null,score:title.entry?.score??null});
  },{signal});
  const reconcile=(page:Payload,started:number)=>{
    if(!canEdit)return page;
    for(const item of page.results){
      if(!item.id)continue;
      const subject={kind:'game' as const,catalogue_id:item.id},edit=edits.get(item.id);
      if(edit&&edit.version>started){item.list_status=edit.status;item.score=edit.score;continue;}
      if(editorStore.hasPendingSubject(subject)){
        const title=editorStore.findSubject(subject);if(title){item.list_status=title.entry?.status||null;item.score=title.entry?.score??null;}
      }else editorStore.invalidateSubject(subject);
    }
    return page;
  };
  const json=async(path:string,requestSignal:AbortSignal,preview=false)=>{
    const cached=cache.get(path);if(cached)return reconcile(cached,-1);
    const started=writeVersion,response=await fetch(`/api/proxy/tracking/${path}`,{signal:requestSignal,credentials:'include'});
    const body=await response.json().catch(()=>null);
    if(!response.ok)throw new BrowseReadError(typeof body?.detail==='string'?body.detail:'Unable to load games. Try again.',response.status);
    if(!Array.isArray(body?.results))throw new Error('Unable to load games. Try again.');
    if(requestSignal.aborted||signal.aborted)throw new DOMException('Aborted','AbortError');
    const page=reconcile(body,started);if(!preview&&gameBrowseCacheable(page))cache.set(path,page);return page;
  };
  const register=(container:HTMLElement,rows:BrowseItem[])=>{
    const byKey=new Map(rows.map(item=>[browseCardKey(item),item]));
    container.querySelectorAll<HTMLElement>('[data-browse-card]').forEach(card=>{
      const item=byKey.get(card.dataset.key!);if(!item)return;
      items.set(card,item);paintBrowseCardState(card,item);
      const image=card.querySelector<HTMLImageElement>('[data-poster]');if(image)prepareBrowsePoster(image,signal,readyPosters);
      if(container===grid)seen.add(browseCardKey(item));
    });
  };
  const clear=(container:HTMLElement)=>{for(const card of items.keys())if(container.contains(card))items.delete(card);container.replaceChildren();};
  const render=(rows:BrowseItem[],container:HTMLElement,timeline=false,dedupe=false,ascending=false)=>{
    const cards:HTMLElement[]=[];
    for(const item of rows){const key=browseCardKey(item);if(dedupe&&seen.has(key))continue;if(dedupe)seen.add(key);const card=createBrowseCard(item,template,signal,readyPosters);items.set(card,item);cards.push(card);}
    if(timeline)appendBrowseTimeline(container,cards,items,ascending,true);else container.append(...cards);
    return cards;
  };
  const footer=()=>{
    const current=values(),overridden=current.has('unfiltered');
    root.toggleAttribute('data-browse-override',overridden);
    curated.hidden=!overridden;
    curated.disabled=loading;
    find('[data-browse-sentinel]').hidden=presentedCategories;
    more.hidden=!payload.has_more;more.disabled=loading;
    end.hidden=loading||!error.hidden||!!payload.verification_pending||payload.has_more||!grid.querySelector('[data-browse-card]');
    end.textContent=payload.partial?'End of page':"You're all caught up";
    empty.hidden=presentedCategories||loading||!!payload.verification_pending||payload.has_more||!!grid.querySelector('[data-browse-card]')||!error.hidden;
    empty.querySelector('h2')!.textContent=payload.coverage_limited?'No verified games in this search window':'No matching games';
  };
  const paintSource=(shelf:Shelf)=>{
    const host=find(`[data-game-shelf="${shelf.key}"]`),context=shelf.payload?gameSourceContext(shelf.payload):'';
    host.querySelectorAll<HTMLElement>('[data-game-view-all]').forEach(link=>{link.title=context;link.setAttribute('aria-description',context);});
  };
  for(const shelf of shelves.values())if(shelf.payload){
    if(canEdit&&initial.restored)shelf.payload.results.forEach(restoreBrowseItemState);else reconcile(shelf.payload,-1);
    if(gameBrowseCacheable(shelf.payload))cache.set(gameBrowseRequest(new URLSearchParams({sort:shelf.key}),6),shelf.payload);
    register(find(`[data-game-shelf="${shelf.key}"]`),shelf.payload.results);paintSource(shelf);
  }
  if(!initial.categories){
    if(canEdit&&initial.restored)payload.results.forEach(restoreBrowseItemState);else reconcile(payload,-1);
    register(grid,payload.results);
    if(!initial.restored&&!initial.pending&&!initial.error&&gameBrowseCacheable(payload))cache.set(gameBrowseRequest(initialValues),payload);
  }
  if(canEdit){
    bindBrowseCardActions(region,items,signal,syncItem,message=>{notice.textContent=message;notice.hidden=false;});
    bindBrowseCardTouch(region,signal);
  }
  function updateControls(){
    syncing=true;
    const current=values(),category=gameBrowseIsCategories(current),timeline=current.get('view')==='timeline';
    const showCritic=gameBrowseCategory(current)==='trending';
    if(!showCritic){field('min_metacritic').value='0';field('min_igdb_score').value='0';paintRanges();}
    status.options[0].hidden=timeline;
    status.value=current.get('status')||'';
    refreshSelect(status);
    root.dataset.browseView=timeline?'timeline':'grid';
    syncSort(!!current.get('q'),true,gameBrowseHasFilters(current));
    find('[data-game-critic-filter]').hidden=!showCritic;
    find<HTMLButtonElement>('[data-browse-search-clear]').hidden=!field('q').value;
    root.querySelectorAll<HTMLAnchorElement>('[data-game-layout]').forEach(link=>{
      const selected=link.dataset.gameLayout===(timeline?'timeline':'grid');
      if(selected)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');
      link.href=gameBrowseHref(current,{view:link.dataset.gameLayout==='timeline'?'timeline':null});
    });
    const chips=find('[data-active-filters]');chips.replaceChildren();
    const chip=(name:string,label:string)=>{const button=document.createElement('button');button.type='button';button.textContent=label;button.append(find<HTMLTemplateElement>('[data-browse-close-icon]').content.cloneNode(true));button.setAttribute('aria-label',`Remove ${label} filter`);button.dataset.gameChip=name;chips.append(button);};
    const genres=field('genres').value.split(',');for(const genre of initial.facets.genres)if(genres.includes(String(genre.id)))chip(`genre:${genre.id}`,genre.name);
    for(const platform of gamePlatformSelection(field('platforms').value.split(','),groups))chip(`platform:${platform.id}`,platform.name);
    if(current.has('status')&&(!timeline||status.value==='upcoming'))chip('status',status.selectedOptions[0].text);
    for(const key of ['start','end'])if(current.has(key))chip(key,`${key==='start'?'After':'Before'} ${formatDate(current.get(key))}`);
    if(current.has('min_metacritic'))chip('min_metacritic',`${current.get('min_metacritic')}+ Metacritic`);
    if(current.has('min_igdb_score'))chip('min_igdb_score',`${current.get('min_igdb_score')}+ IGDB`);
    if(current.get('q'))chip('q',`“${current.get('q')}”`);
    if(chips.childElementCount){const reset=document.createElement('button');reset.type='button';reset.dataset.reset='';reset.textContent='Clear all';chips.append(reset);}
    root.toggleAttribute('data-browse-chips',!!chips.childElementCount);
    for(const group of groups){const input=form.querySelector<HTMLInputElement>(`[name=platform][value="${group.id}"]`);if(input)input.indeterminate=group.devices.some(device=>field('platforms').value.split(',').includes(device.id));}
    syncing=false;return {current,category,timeline};
  }
  const syncGenres=()=>{field('genres').value=[...form.querySelectorAll<HTMLInputElement>('[name=genre]:checked')].map(input=>input.value).join(',');find('#browse-genres-value').textContent=genreSelectionLabel(field('genres').value,initial.facets.genres);};
  const syncPlatforms=()=>{
    field('platforms').value=[...selectedPlatforms].join(',');
    form.querySelectorAll<HTMLInputElement>('[name=platform]').forEach(input=>input.checked=selectedPlatforms.has(input.value));
    const logical=gamePlatformSelection([...selectedPlatforms],groups);find('#browse-platforms-value').textContent=logical.length===1?logical[0].name:logical.length?`${logical.length} selected`:'Any';
  };
  const picker=find<HTMLDetailsElement>('[data-game-device-picker]'),deviceSearch=find<HTMLInputElement>('[data-game-device-search]');
  const deviceList=find('[data-game-device-list]'),deviceMore=find<HTMLButtonElement>('[data-game-devices-more]');
  let devices=groups.flatMap(group=>group.devices.map(device=>({...device,group:group.id})));
  let deviceLimit=40;
  const renderDevices=()=>{
    const query=deviceSearch.value.trim().toLocaleLowerCase(),matches=devices.filter(device=>device.name.toLocaleLowerCase().includes(query));
    const fragment=document.createDocumentFragment();
    for(const device of matches.slice(0,deviceLimit)){
      const label=document.createElement('label'),input=document.createElement('input'),span=document.createElement('span');
      label.dataset.gameDevice='';label.dataset.deviceGroup=device.group;input.type='checkbox';input.name='platform';input.value=device.id;input.checked=selectedPlatforms.has(device.id);span.textContent=device.name;label.append(input,span);fragment.append(label);
    }
    deviceList.replaceChildren(fragment);deviceMore.hidden=matches.length<=deviceLimit;
    if(!matches.length){const message=document.createElement('p');message.textContent='No matching devices';deviceList.append(message);}
  };
  let facetsReady=!initial.facets_pending;
  const facetMenus=[find('[data-genre-options]'),find('[data-game-platform-options]')].map(node=>node.closest('details')!);
  const setFacetBusy=(pending:boolean)=>facetMenus.forEach(menu=>{
    menu.inert=pending||!facetsReady;menu.setAttribute('aria-busy',String(pending));
  });
  const facetLoader=createBrowseFacetLoader(async(requestSignal)=>{
    const response=await fetch('/api/proxy/tracking/games/browse/facets',{signal:requestSignal,credentials:'include'});
    if(!response.ok||response.redirected)throw new Error('Filters unavailable');
    const data=await response.json();
    if(!Array.isArray(data.genres)||!Array.isArray(data.platform_groups)||data.platform_groups.some((group:any)=>!Array.isArray(group.devices)))throw new Error('Invalid filters');
    return data;
  },data=>{
    initial.facets=data;groups.splice(0,groups.length,...data.platform_groups);
    devices=groups.flatMap(group=>group.devices.map(device=>({...device,group:group.id})));
    const option=(name:string,id:string,title:string,checked:boolean)=>{
      const label=document.createElement('label'),input=document.createElement('input'),text=document.createElement('span');
      input.type='checkbox';input.name=name;input.value=id;input.checked=checked;text.textContent=title;label.append(input,text);return label;
    };
    const selectedGenres=field('genres').value.split(',');
    find('[data-genre-options]').replaceChildren(...data.genres.map((genre:any)=>option('genre',String(genre.id),genre.name,selectedGenres.includes(String(genre.id)))));
    const platformOptions=find('[data-game-platform-options]');
    platformOptions.querySelectorAll('[data-game-platform-family]').forEach(node=>node.remove());
    const fragment=document.createDocumentFragment();
    for(const group of groups){const label=option('platform',group.id,group.name,selectedPlatforms.has(group.id));label.dataset.gamePlatformFamily='';fragment.append(label);}
    platformOptions.insertBefore(fragment,picker);
    facetsReady=true;find('#browse-genres-value').textContent=genreSelectionLabel(field('genres').value,data.genres);
    syncPlatforms();updateControls();if(picker.open)renderDevices();
  },setFacetBusy,failed=>{find('[data-game-facets-error]').hidden=!failed;},signal);
  find('[data-game-facets-retry]').addEventListener('click',()=>void facetLoader.load(),{signal});
  setFacetBusy(!facetsReady);
  picker.addEventListener('toggle',()=>{
    form.querySelectorAll<HTMLElement>('[data-game-platform-family]').forEach(label=>label.hidden=picker.open);
    find('[data-game-device-label]').textContent=picker.open?'Platform groups':'Choose devices';
    if(picker.open)renderDevices();find('[data-game-platform-options]').scrollTop=0;
  },{signal});
  deviceMore.addEventListener('click',()=>{deviceLimit+=40;renderDevices();},{signal});
  function applyShelfPage(key:string,page:Payload,timing?:ReturnType<typeof trackBrowseSkeleton>){
    const shelf=shelves.get(key)!,host=find(`[data-game-shelf="${key}"]`),cards=host.querySelector<HTMLElement>('[data-game-shelf-cards]')!;
    const placeholders = [...cards.children];
    shelf.payload=page;
    const rendered = render(page.results,cards);
    handoffBrowseSkeletons(cards,rendered.map(card => card.querySelector<HTMLElement>('.browse-card-body')!),{painted:timing?.painted??false});
    placeholders.forEach(slot => slot.remove());
    paintSource(shelf);
    if(!page.results.length){const text=document.createElement('p');text.className='browse-category-empty';text.textContent=page.has_more?'No verified matches in this source segment. Use View all to continue.':'No games available from this source.';cards.append(text);}
    host.setAttribute('aria-busy','false');
  }
  async function shelfLoad(key:string,epoch:number,requestSignal:AbortSignal){
    const shelf=shelves.get(key)!,host=find(`[data-game-shelf="${key}"]`),cards=host.querySelector<HTMLElement>('[data-game-shelf-cards]')!;
    if(shelf.payload)return;
    host.setAttribute('aria-busy','true');host.querySelector<HTMLElement>('[data-game-shelf-error]')!.hidden=true;
    const timing = trackBrowseSkeleton(cards);
    try{
      const page=await json(gameBrowseRequest(new URLSearchParams({sort:key}),6),requestSignal);
      const wait = timing.settle(requestSignal);
      if (wait) await wait;
      if(signal.aborted||requestSignal.aborted||epoch!==generation)return;
      applyShelfPage(key,page,timing);
    }catch(cause){
      const wait = timing.settle(requestSignal);
      if (wait) await wait;
      if(!signal.aborted&&!requestSignal.aborted&&epoch===generation){clear(cards);host.querySelector<HTMLElement>('[data-game-shelf-error]')!.hidden=false;}
    }
    finally{timing.stop();if(!signal.aborted&&epoch===generation)host.setAttribute('aria-busy','false');}
  }
  async function loadShelves(epoch:number,requestSignal:AbortSignal){
    const missing=[...shelves.keys()].filter(key=>!shelves.get(key)!.payload);
    if(!missing.length)return;
    // Load all prepared shelves in one read first; fall back per shelf only for unready categories.
    const timings=new Map(missing.map(key=>[key,trackBrowseSkeleton(find(`[data-game-shelf="${key}"]`).querySelector<HTMLElement>('[data-game-shelf-cards]')!)]));
    try{
      const started=writeVersion;
      const response=await fetch('/api/proxy/tracking/games/browse/sections',{signal:requestSignal,credentials:'include'});
      if(response.ok){
        const body=await response.json().catch(()=>null) as {sections?:{key:string;payload:Payload|null}[]}|null;
        if(!signal.aborted&&!requestSignal.aborted&&epoch===generation&&Array.isArray(body?.sections)){
          for(const item of body.sections){
            if(!item?.payload||!shelves.has(item.key)||shelves.get(item.key)!.payload)continue;
            const timing=timings.get(item.key);
            const wait=timing?.settle(requestSignal);
            if(wait)await wait;
            if(signal.aborted||requestSignal.aborted||epoch!==generation)return;
            const page=reconcile(item.payload,started);
            if(gameBrowseCacheable(page))cache.set(gameBrowseRequest(new URLSearchParams({sort:item.key}),6),page);
            applyShelfPage(item.key,page,timing);
          }
        }
      }
    }catch{/* Fall back to per-shelf reads below if the combined sections read is unavailable. */}
    finally{
      for(const [key,timing] of timings){timing.stop();if(signal.aborted||requestSignal.aborted||epoch!==generation){
        const host=find(`[data-game-shelf="${key}"]`);host.setAttribute('aria-busy','false');
      }}
    }
    const queue=[...shelves.keys()].filter(key=>!shelves.get(key)!.payload);
    if(!queue.length)return;
    await Promise.all([0,1].map(async()=>{while(queue.length&&!requestSignal.aborted&&!signal.aborted&&epoch===generation)await shelfLoad(queue.shift()!,epoch,requestSignal);}));
  }
  const demand=createBrowsePaginationDemand(scrollY);
  let recheckSentinel: (() => void) | undefined;
  let automaticPages = 0;
  async function load(append=false,delay=0,typing=false,historyMode:'replace'|'push'='replace'){
    const outgoingPosition=consumeBrowseInteractionPosition()??{x:scrollX,y:scrollY};
    if(signal.aborted||append&&(loading||presentedCategories||!payload.has_more))return;
    if(!append)automaticPages=0;
    const config=updateControls(),current=config.current,path=gameBrowseRequest(current,24,append?payload.cursor:null);
    const cached=!!cache.get(path);
    const predictedReady=!!prediction.peek(path);
    const cachedSearch=typing&&current.has('q')&&cached;
    if(append&&activeValues!==current.toString())return;
    if(!append&&!prediction.has(path))prediction.cancel();
    request?.abort();request=new AbortController();const currentRequest=request,epoch=++generation;
    loading=true;retryAppend=append;error.hidden=true;empty.hidden=true;demand.reset(scrollY);
    if(!append){
      setBrowsePanelUrl(root,gameBrowseHref(current),historyMode,outgoingPosition);
      grid.hidden=!(payload.verification_pending&&activeValues===current.toString());sections.hidden=true;
      if(config.category){sections.hidden=false;loadingView.finish();}
      else if(cached||predictedReady) loadingView.finish();
      else if(grid.hidden) loadingView.show("replace",false,config.timeline);
    }else if(!cached&&!predictedReady){
      loadingView.show("append",false,config.timeline);
    }
    region.setAttribute('aria-busy',String(!config.category));footer();
    let previewed=false;
    try{
      if(typing && !cachedSearch){
        await waitWithBrowsePreview<BrowseItem>(delay,currentRequest.signal,path,
          (url,signal)=>json(url,signal,true), rows=>{
            if(signal.aborted||epoch!==generation)return;
            clear(grid);seen.clear();
            grid.className='browse-grid';
            const cards=render(rows,grid,false,true);
            grid.hidden=false;
            loadingView.handoff(cards.map(card=>card.querySelector<HTMLElement>('.browse-card-body')!));
            loadingView.finish();
            notice.textContent='';
            presentedCategories=false;paintedTimeline=false;
            previewed=true;
          });
      }else if(delay&&!cachedSearch)await waitForBrowseRequest(delay,currentRequest.signal);
      if(signal.aborted||currentRequest.signal.aborted||epoch!==generation)return;
      if(config.category){
        const reenter=!presentedCategories;
        presentedCategories=true;activeValues=current.toString();notice.textContent='';
        loading=false;region.setAttribute('aria-busy','false');footer();
        if(reenter)root.dispatchEvent(new Event('anylist:browse-replay'));
        await loadShelves(epoch,currentRequest.signal);return;
      }
      let painted=false;
      await readVerifiedGamePage(async()=>{
        const result = (await prediction.consume(path,currentRequest.signal)) ?? await json(path,currentRequest.signal);
        if (result.results.length || !result.verification_pending) {
          const wait = loadingView.settle(currentRequest.signal);
          if (wait) await wait;
        }
        return result;
      },result=>{
        if(signal.aborted||currentRequest.signal.aborted||epoch!==generation)return;
        if(!append){
          const existing=[...grid.querySelectorAll<HTMLElement>('[data-browse-card]')].map(card=>card.dataset.key);
          const desired=result.results.map(browseCardKey);
          const samePrefix=existing.every((key,index)=>key===desired[index]);
          const retain=previewed&&!painted&&retainBrowsePrefix(grid,items,result.results);
          if(!retain&&((!painted&&(previewed||activeValues!==current.toString()))||!samePrefix)){clear(grid);seen.clear();}
        }
        grid.className=config.timeline?'browse-timeline':'browse-grid';
        const cards = render(result.results,grid,config.timeline,true,current.get('status')==='upcoming');
        sections.hidden=true;grid.hidden=false;
        loadingView.handoff(cards.map(card => card.querySelector<HTMLElement>('.browse-card-body')!));
        painted=true;
        if(!result.verification_pending&&!result.verification_error)payload=result;
        presentedCategories=false;paintedTimeline=config.timeline;activeValues=current.toString();
        if(result.results.length||!result.verification_pending)loadingView.finish();
        notice.textContent=!result.verification_pending&&current.has('min_metacritic')&&result.partial?'Some games have no verified critic score.':'';
      },currentRequest.signal);
    }catch(cause){
      const wait = loadingView.settle(currentRequest.signal);
      if (wait) await wait;
      if(signal.aborted||currentRequest.signal.aborted||epoch!==generation)return;
      loadingView.finish();sections.hidden=!presentedCategories;grid.hidden=presentedCategories;
      root.dataset.browseView=paintedTimeline?'timeline':'grid';
      error.querySelector('span')!.textContent=cause instanceof Error?cause.message:'Unable to load games. Try again.';error.hidden=false;
      if(cause instanceof BrowseReadError&&cause.status===409)retryAppend=false;
      find('[data-browse-retry]').textContent=cause instanceof BrowseReadError&&cause.status===409?'Refresh results':'Try again';
    }finally{if(!signal.aborted&&epoch===generation){loading=false;region.setAttribute('aria-busy','false');footer();queueMicrotask(()=>recheckSentinel?.());}}
  }
  function changed(delay=0,historyMode:'replace'|'push'='push'){void load(false,delay,false,historyMode);}
  function reset(){
    saveBrowseReturnView();
    deviceSearch.value='';deviceLimit=40;picker.open=false;deviceList.replaceChildren();
    for(const key of ['q','genres','platforms','start','end','status','unfiltered'])field(key).value='';field('sort').value='all';field('min_metacritic').value='0';field('min_igdb_score').value='0';field('view').value='grid';
    selectedPlatforms.clear();form.querySelectorAll<HTMLInputElement>('[type=checkbox]').forEach(input=>input.checked=false);syncGenres();syncPlatforms();paintRanges();refreshSelect(field('sort'));changed();
  }
  form.addEventListener('submit',event=>{event.preventDefault();changed();},{signal});
  curated.addEventListener('click',()=>{field('unfiltered').value='';changed();},{signal});
  form.addEventListener('input',event=>{
    if(syncing)return;const target=event.target as HTMLInputElement;
    if(target.hasAttribute('data-game-device-search')){deviceLimit=40;renderDevices();return;}
    if(target.name==='q'&&target.value.trim())field('unfiltered').value='';
    if(target.name==='q')void load(false,300,true);
    else if(target.name==='min_metacritic'||target.name==='min_igdb_score'||target.name==='start'||target.name==='end')changed(200);
  },{signal});
  form.addEventListener('change',event=>{
    if(syncing)return;const target=event.target as HTMLInputElement;
    if(target.name==='genre'){
      if(form.querySelectorAll('[name=genre]:checked').length>12){target.checked=false;notice.textContent='Choose up to 12 genres.';return;}syncGenres();
    }else if(target.name==='platform'){
      const group=groups.find(group=>group.id===target.value);
      if(target.checked)selectedPlatforms.add(target.value);else selectedPlatforms.delete(target.value);
      if(group){for(const device of group.devices)selectedPlatforms.delete(device.id);}
      else{const parent=groups.find(group=>group.devices.some(device=>device.id===target.value));if(parent)selectedPlatforms.delete(parent.id);}
      syncPlatforms();
    }else if(!['sort','start','end','min_metacritic','min_igdb_score','status'].includes(target.name))return;
    if(target.name==='sort'&&target.value!=='all'&&target.value!=='trending'){field('min_metacritic').value='0';field('min_igdb_score').value='0';}
    paintRanges();changed();
  },{signal});
  find('[data-browse-search-clear]').addEventListener('click',()=>{field('q').value='';field('q').focus();changed();},{signal});
  root.addEventListener('click',event=>{
    const target=event.target as Element,resetButton=target.closest('[data-reset],[data-browse-clear]');if(resetButton){reset();return;}
    const link=target.closest<HTMLAnchorElement>('[data-game-layout],[data-game-view-all]');
    if(link){if(event.button!==0||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;event.preventDefault();saveBrowseReturnView();if(link.dataset.gameLayout)field('view').value=link.dataset.gameLayout;else{field('view').value='grid';field('sort').value=link.dataset.gameViewAll!;}if(field('view').value==='timeline'){field('sort').value='newest';field('min_metacritic').value='0';}refreshSelect(field('sort'));changed();return;}
    const retry=target.closest<HTMLElement>('[data-game-shelf-retry]');if(retry){request??=new AbortController();void shelfLoad(retry.dataset.gameShelfRetry!,generation,request.signal);return;}
    const chip=target.closest<HTMLElement>('[data-game-chip]');if(!chip)return;
    const key=chip.dataset.gameChip!;
    if(key.startsWith('genre:')){const id=key.slice(6);const input=form.querySelector<HTMLInputElement>(`[name=genre][value="${id}"]`);if(input)input.checked=false;syncGenres();}
    else if(key.startsWith('platform:')){const id=key.slice(9),group=groups.find(group=>group.id===id);for(const value of [id,...(group?.devices.map(device=>device.id)||[])])selectedPlatforms.delete(value);syncPlatforms();}
    else field(key).value=key==='min_metacritic'?'0':'';
    paintRanges();changed();
  },{signal});
  more.addEventListener('click',()=>{automaticPages=0;void load(true);},{signal});find('[data-browse-retry]').addEventListener('click',()=>{automaticPages=0;void load(retryAppend);},{signal});
  let near=false,frame=0,predictionScrollY=scrollY;
  // Keep the observer as the source of truth, and explicitly re-check after a
  // page appends. IntersectionObserver does not emit another entry when the
  // sentinel remains inside the root margin after the DOM grows.
  const autoLoadMore=(force=false)=>{
    if(!near||!browsePanelActive(root)||signal.aborted||loading||presentedCategories||!payload.has_more||!error.hidden)return;
    if(force){if(automaticPages>=MAX_AUTOMATIC_PAGES)return;}else if(!demand.consume())return;
    automaticPages+=1;void load(true);
  };
  recheckSentinel=()=>autoLoadMore(true);
  const observer=new IntersectionObserver(entries=>{near=entries.some(entry=>entry.isIntersecting);autoLoadMore(true);},{rootMargin:'1200px 0px'});
  observer.observe(find('[data-browse-sentinel]'));
  window.addEventListener('scroll',()=>{if(!browsePanelActive(root))return;const down=scrollY>predictionScrollY;predictionScrollY=scrollY;if(down)automaticPages=0;demand.advance(scrollY,!loading&&!presentedCategories);if(frame)return;frame=requestAnimationFrame(()=>{frame=0;if(!browsePanelActive(root))return;if(down&&!loading&&!presentedCategories&&payload.has_more&&payload.cursor&&error.hidden&&paginationPosition(region.getBoundingClientRect(),innerHeight).predict){const nextPath=gameBrowseRequest(values(),24,payload.cursor);if(!cache.get(nextPath))prediction.prefetch(nextPath);}if(near&&!loading&&!presentedCategories&&payload.has_more)autoLoadMore();});},{passive:true,signal});
  document.addEventListener('anylist:cache-invalidated',()=>{prediction.cancel();cache.clear();},{signal});
  document.addEventListener('anylist:before-snapshot',()=>{
    const snapshot=gameBrowseSnapshot({loading,failed:!error.hidden,activeValues,categories:presentedCategories,values:values().toString(),sections:[...shelves.values()],payload,
      rows:[...grid.querySelectorAll<HTMLElement>('[data-browse-card]')].map(card=>items.get(card)).filter(Boolean)});
    root.dataset.navigationSnapshotReady=String(!!snapshot);
    if(!snapshot)return;
    form.querySelectorAll<HTMLInputElement>('input').forEach(input=>{
      input.setAttribute('value',input.value);
      if(['checkbox','radio'].includes(input.type))input.toggleAttribute('checked',input.checked);
    });
    form.querySelectorAll('select').forEach(select=>[...select.options].forEach(option=>option.toggleAttribute('selected',option.selected)));
    find('#game-browse-data').textContent=JSON.stringify({...initial,...snapshot,pending:false,facets_pending:!facetsReady}).replaceAll('<','\\u003c');
  },{signal});
  signal.addEventListener('abort',()=>{request?.abort();observer.disconnect();cancelAnimationFrame(frame);},{once:true});
  if(facetsReady)syncGenres();syncPlatforms();updateControls();footer();
  if(!facetsReady)void facetLoader.load();
  if(initial.categories&&[...shelves.values()].some(shelf=>!shelf.payload)){request=new AbortController();void loadShelves(generation,request.signal);}
  else if(initial.pending||payload.verification_pending)void load(false);
  const applyContext = (incoming: URLSearchParams, _moreOpen?: boolean, replaceAll = true) => {
    const before = values().toString();
    const view = incoming.get('view') === 'timeline' ? 'timeline' : 'grid';
    const shared = ['q', 'view', 'status'];
    const all = ['q', 'sort', 'genres', 'platforms', 'start', 'end', 'min_metacritic', 'min_igdb_score', 'unfiltered'];
    for (const name of (replaceAll ? all : shared)) {
      const control = field(name); if (!control) continue;
      const fallback = name === 'sort' ? 'all' : (name === 'min_metacritic' || name === 'min_igdb_score') ? '0' : '';
      control.value = incoming.get(name) || fallback;
    }
    field('view').value = view;
    status.value = gameBrowseStatus(incoming.get('status'), view === 'timeline');
    if (replaceAll) {
      const genres = new Set((field('genres').value || '').split(',').filter(Boolean));
      form.querySelectorAll<HTMLInputElement>('[name=genre]').forEach(input => { input.checked = genres.has(input.value); });
      selectedPlatforms.clear();
      for (const id of (field('platforms').value || '').split(',').filter(Boolean)) selectedPlatforms.add(id);
      form.querySelectorAll<HTMLInputElement>('[name=platform]').forEach(input => { input.checked = selectedPlatforms.has(input.value); });
      syncGenres(); syncPlatforms();
      paintRanges(); refreshSelect(field('sort'));
    }
    updateControls();
    if (replaceAll && gameBrowseIsCategories(values()) && [...shelves.values()].some(shelf=>!shelf.payload) && !loading) {
      request?.abort(); request = new AbortController(); void loadShelves(generation, request.signal);
    }
    if (before !== values().toString()) changed(0, 'replace');
  };
  return {applyContext,capture(target:HTMLElement){
    const loadedShelves=[...shelves.values()];
    if(!facetsReady||presentedCategories&&loadedShelves.some(shelf=>!shelf.payload))return false;
    // Allow return-view capture during an in-flight infinite-scroll append:
    // the already-rendered cards and current continuation cursor are complete.
    const snapshot=gameBrowseSnapshot({loading:loading&&!retryAppend,failed:!error.hidden,activeValues,categories:presentedCategories,
      values:values().toString(),sections:loadedShelves,payload,
      rows:[...grid.querySelectorAll<HTMLElement>('[data-browse-card]')].map(card=>items.get(card)).filter(Boolean)});
    if(!snapshot)return false;
    writeReturnSeed(target,'[data-browse-id="game-browse-data"]',{...initial,...snapshot,pending:false,facets_pending:false,restored:true});
    return true;
  }};
}

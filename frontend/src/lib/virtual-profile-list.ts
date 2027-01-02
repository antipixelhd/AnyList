import {type CategoryPresentation} from './list-categories.ts';
import {acceptGameCategories} from './game-category-store.ts';
import {initializeEntryAnnotations} from './entry-annotations';
import {editorStore,type EditorTitle} from './editor-store';
import {ProfileListIndex,entryId,residentListFresh,type ListIndexResponse,type ListState} from './profile-list-index';
import {publishViewerCompareIndex} from './profile-compare-data';
import {viewerMembership} from './viewer-membership';
import {mountListCoverPreview} from './list-cover-preview';
import {mountListFilterControls} from './list-filter-controls';
import {profileListQuery} from './profile-list-query';
import {profileListPageSize,profileListPages,profileListDemand,ProfileListGeometry} from './profile-list-window';
import {panelActive,panelUrl,profileRefreshAge} from './profile-panel';
import {copyReturnForm,writeReturnSeed} from './return-view-cache';

type Page={category_presentation?:CategoryPresentation;offset:number;total:number;results:Record<string,any>[];group_counts:Record<string,number>;status_counts:Record<string,number>;genres:string[];years:string[]};
type SavedPage=Omit<Page,'results'>&{ids:number[]};
type ReturnList={query:string;checkedAt:number;index?:ListIndexResponse;pages:[number,number[]][];defaultPage?:SavedPage;staleRows:number[];ahead:number;residentDisplay?:boolean};
const stateLimit=10_000;
const stateTextBudget=4*1024*1024;
const rowNodeLimit=450;
export type ListAdapter={
  statuses:ReadonlyArray<readonly [string,string]>;
  accepts(title:EditorTitle):boolean;
  editorTitle(state:ListState):EditorTitle;
  updateState(title:EditorTitle,previous:ListState|undefined):ListState;
  paint(row:HTMLElement,state:ListState,template:HTMLTemplateElement):void;
  editorControls:string;
  onClick?(target:Element,title:EditorTitle,state:ListState):void;
  projected?(title:EditorTitle):boolean;
  revalidateRow?(state:ListState):boolean;
  mountRows?(root:HTMLElement,signal:AbortSignal):{observe?(row:HTMLElement):void;remove(row:HTMLElement):void;resetSnapshot?(target:HTMLElement):void}|undefined;
  removeChildren?:boolean;
};

export function initializeVirtualList(panel:HTMLElement,lifetime:AbortSignal,adapter:ListAdapter){
  initializeEntryAnnotations();
  const candidate=panel.querySelector<HTMLElement>('[data-virtual-list]');if(!candidate)return;
  const root:HTMLElement=candidate;
  const listeners=new AbortController(),{signal}=listeners;
  lifetime.addEventListener('abort',()=>listeners.abort(),{once:true});
  const owner=root.dataset.owner==='true';
  const domain=root.dataset.listDomain==='game'?'game':'screen';
  const scope=domain==='game'?'game':(root.dataset.screenScope||'all');
  const publishOwnerIndex=(snapshot:ListIndexResponse|undefined)=>{
    if(owner)publishViewerCompareIndex(document.body.dataset.cacheUser,domain,scope,snapshot);
  };
  if(owner)editorStore.scope(document.body.dataset.cacheUser||'anonymous');
  const filters=root.querySelector<HTMLElement>('#list-filters')!;
  const controls=mountListFilterControls(filters,signal);
  const form=filters.querySelector<HTMLFormElement>('[data-list-filter-form]')!;
  const field=(name:string)=>form.elements.namedItem(name) as HTMLInputElement;
  const defaultSort=form.dataset.defaultSort||'title';
  const defaultQuery=profileListQuery(new URLSearchParams(),adapter.statuses,defaultSort).toString();
  let groups=[...root.querySelectorAll<HTMLElement>('[data-list-window]')];
  let total=Number(root.dataset.listTotal),counts=JSON.parse(root.dataset.listCounts||'{}') as Record<string,number>;
  let query=profileListQuery(new URL(panelUrl(panel)).searchParams,adapter.statuses,defaultSort);
  let epoch=0,frame=0,searchTimer:ReturnType<typeof setTimeout>|undefined,retryTimer:ReturnType<typeof setTimeout>|undefined;
  let previousY=scrollY,previousTime=performance.now(),ahead=0,dirty=false,refreshing=false;
  let resetOnReturn=false;
  let checkedAt=Date.now(),checking=false;
  const staleRows=new Set<number>();
  let requests=new AbortController();
  const template=panel.querySelector<HTMLTemplateElement>('[data-list-row-template]')!;
  const index=new ProfileListIndex(adapter.statuses),states=new Map<number,ListState>(),rowCache=new Map<number,HTMLElement>();
  const stateSizes=new Map<number,number>();
  let stateTextSize=0;
  const endpoint=`/api/proxy/tracking/${root.dataset.listEndpoint!}`;
  let local:ReturnType<ProfileListIndex['select']>=null,writeVersion=0;
  let previewingYear=false;
  let indexRequested=false;
  let warmTimer:ReturnType<typeof setTimeout>|undefined,warming:AbortController|undefined,warmAttempts=0,indexDisabled=false;
  const pages=new Map<number,number[]>(),flights=new Set<number>(),wanted=new Set<number>(),blocked=new Set<number>();
  const layouts=new Map<string,ProfileListGeometry>();
  let anchor:{row:HTMLElement;top:number}|undefined;
  const rowSizes=new ResizeObserver(entries=>{
    if(!panelActive(panel))return;
    let changed=false;
    for(const entry of entries){
      const row=entry.target as HTMLElement,group=row.parentElement;
      if(!row.isConnected||!group?.dataset.listWindow)continue;
      const layout=layouts.get(group.dataset.listWindow);if(!layout)continue;
      const measured=layout.measure(Number(row.style.getPropertyValue('--list-row')),row.getBoundingClientRect().height);
      if(measured&&!anchor){
        const visible=[...root.querySelectorAll<HTMLElement>('[data-list-entry]')].find(node=>{const rect=node.getBoundingClientRect();return rect.bottom>0&&rect.top<innerHeight;});
        if(visible)anchor={row:visible,top:visible.getBoundingClientRect().top};
      }
      changed=measured||changed;
    }
    if(changed)schedule();
  });
  const preview=mountListCoverPreview(signal,panel);
  const rowLifecycle=adapter.mountRows?.(root,signal);
  const error=document.createElement('p');error.className='error-message virtual-list-error';error.hidden=true;error.setAttribute('role','alert');
  const retry=document.createElement('button');retry.type='button';retry.className='lab-text-button';retry.textContent='Retry';
  error.append('Unable to load this part of the list. ',retry);root.querySelector('.list-content')!.append(error);
  retry.addEventListener('click',()=>{error.hidden=true;clearTimeout(retryTimer);retryTimer=undefined;blocked.clear();if(refreshing)void acquire(0);else schedule();},{signal});
  function fromTitle(title:EditorTitle){
    return adapter.updateState(title,states.get(title.id!));
  }
  const subjectFor=(state:ListState)=>state.subject||{kind:state.type,media_id:state.id};
  function createRow(state:ListState){
    const row=template.content.querySelector<HTMLElement>('[data-list-entry]')!.cloneNode(true) as HTMLElement;
    adapter.paint(row,state,template);return row;
  }
  function remember(state:ListState){
    const id=entryId(state);
    if(states.get(id)===state)return;
    const length=JSON.stringify(state).length;
    stateTextSize+=length-(stateSizes.get(id)||0);
    stateSizes.set(id,length);
    states.delete(id);states.set(id,state);
    const row=rowCache.get(id);if(row)adapter.paint(row,state,template);
  }
  function rememberRead(state:ListState){
    const pending=owner&&editorStore.hasPendingSubject(subjectFor(state))&&editorStore.findSubject(subjectFor(state));
    remember(pending&&!adapter.projected?.(pending)?fromTitle(pending):state);
    staleRows.delete(entryId(state));
  }
  function pageIds(offset:number){
    return local?local.ids.slice(offset,offset+profileListPageSize):pages.get(offset);
  }
  const seed=panel.querySelector('#virtual-list-page')!;
  const {returnList:retained,local_filter_index,resident_rows,...initial}=JSON.parse(seed.textContent!) as Page & {
    returnList?:ReturnList;local_filter_index?:ListIndexResponse;resident_rows?:ListState[];
  };
  const panelCheckedAt=Number(panel.dataset.profileListCheckedAt);
  let residentDisplay=false;
  seed.remove();
  if(retained){
    query=new URLSearchParams(retained.query);
    ahead=retained.ahead;
    checkedAt=panel.hasAttribute('data-return-list-dirty')||document.body.dataset.returnView==='dirty'?0:retained.checkedAt;
    panel.removeAttribute('data-return-list-dirty');
    if(retained.index&&(!retained.index.title_filters_only||residentListFresh(checkedAt,profileRefreshAge))){
      index.publish(retained.index);local=index.select(query);
      publishOwnerIndex(retained.index);
      residentDisplay=!!retained.residentDisplay;
    }
    retained.pages.forEach(([offset,ids])=>pages.set(offset,ids));
    retained.staleRows.forEach(id=>staleRows.add(id));
    root.dataset.listIndex=local?'ready':'server';
  }else if(local_filter_index&&residentListFresh(panelCheckedAt,profileRefreshAge)&&
           !editorStore.hasPendingWrites()){
    checkedAt=panelCheckedAt;
    index.publish(local_filter_index);
    publishOwnerIndex(local_filter_index);
    local=index.select(query);
    root.dataset.listIndex=local?'ready':'server';
  }
  function saveDefault(data:Page):SavedPage {
    const {results,...facets}=data;
    return {...facets,ids:results.map(entryId)};
  }
  let defaultPage:SavedPage|undefined=retained?.defaultPage||(!retained&&query.toString()===defaultQuery?saveDefault(initial):undefined);
  for(const row of root.querySelectorAll<HTMLElement>('[data-list-entry]'))rowCache.set(Number(row.dataset.listEntry),row);
  initial.results.forEach(rememberRead);
  if(local&&resident_rows){resident_rows.forEach(rememberRead);residentDisplay=true;}
  if(!retained)pages.set(initial.offset,initial.results.map(state=>entryId(state)));
  else {
    retained.staleRows.forEach(id=>staleRows.add(id));
    if(!checkedAt){
      for(const state of initial.results){
        const current=editorStore.findSubject(subjectFor(state));
        if(!current||!adapter.accepts(current)||adapter.projected?.(current))continue;
        const id=entryId(state),updated=fromTitle(current);
        // Keep the restored order until the refresh can reconcile membership.
        remember({...state,...updated,status:state.status,listed:state.listed});
        if(!current.entry)staleRows.add(id);
      }
    }
  }
  function geometry(data:Page){
    total=data.total;counts=data.group_counts;
    const facets=document.createElement('div'),genres=document.createElement('select'),years=document.createElement('input');
    genres.id='genre-filter';genres.append(new Option('All genres',''),...data.genres.map(genre=>new Option(genre,genre)));
    years.id='year-filter';years.dataset.years=JSON.stringify(data.years);facets.append(genres,years);
    controls.refreshFacets(facets);
    root.dataset.listTotal=String(total);root.dataset.listCounts=JSON.stringify(counts);
    root.dataset.statusCounts=JSON.stringify(data.status_counts);
    root.querySelectorAll<HTMLElement>('[data-list-status-count]').forEach(node=>node.textContent=String(node.dataset.listStatusCount==='all'?Object.values(data.status_counts).reduce((a,b)=>a+b,0):data.status_counts[node.dataset.listStatusCount!]||0));
    root.querySelector('.list-toolbar [aria-live]')!.textContent=`${total} entries`;
    root.querySelector<HTMLElement>('#list-empty')!.hidden=total!==0;
    groups.forEach(group=>{const count=counts[group.dataset.listWindow!]||0;group.style.setProperty('--list-rows',String(count));group.closest<HTMLElement>('[data-list-group]')!.hidden=!count;});
  }
  geometry(initial);
  function schedule(){if(!frame&&!signal.aborted)frame=requestAnimationFrame(render);}
  async function acquire(offset:number){
    const version=epoch;flights.add(offset);let recoverable=true;
    try{
      const readSignal=AbortSignal.any([requests.signal,AbortSignal.timeout(15_000)]);
      if(local){
        const missing=pageIds(offset)!.filter(id=>!states.has(id)||staleRows.has(id));
        if(!missing.length)return;
        const params=new URLSearchParams();missing.forEach(id=>params.append('ids',String(id)));
        const response=await fetch(`${endpoint}/rows?${params}`,{signal:readSignal,cache:'no-store'});
        if(!response.ok){recoverable=![401,403].includes(response.status);throw new Error('List read failed');}
        const incoming:ListState[]=await response.json();
        if(signal.aborted||version!==epoch)return;
        const loaded=new Set(incoming.map(state=>entryId(state)));
        // Another tab may have changed membership since this index was acquired.
        if(missing.some(id=>!loaded.has(id))){index.invalidate();queueWarm();reset();return;}
        incoming.forEach(rememberRead);
      }else{
        const params=new URLSearchParams(query);params.set('offset',String(offset));params.set('limit',String(profileListPageSize));params.set('grouped','true');
        const response=await fetch(`${endpoint}/list?${params}`,{signal:readSignal,cache:'no-store'});
        if(!response.ok){recoverable=![401,403].includes(response.status);throw new Error('List read failed');}
        const data:Page=await response.json();
        if(signal.aborted||version!==epoch)return;
        if(data.category_presentation&&data.category_presentation.revision!==presentationRevision){applyPresentation(data.category_presentation);return;}
        if(data.offset!==offset)throw new Error('Unexpected list page');
        data.results.forEach(rememberRead);
        pages.set(offset,data.results.map(state=>entryId(state)));
        if(offset===0){
          if(query.toString()===defaultQuery)defaultPage=saveDefault(data);
          geometry(data);refreshing=false;queueWarm();
        }
      }
      blocked.delete(offset);error.hidden=blocked.size===0;
    }catch{
      if(!signal.aborted&&version===epoch&&!requests.signal.aborted){
        error.hidden=false;blocked.add(offset);clearTimeout(retryTimer);if(recoverable)retryTimer=setTimeout(()=>{retryTimer=undefined;blocked.clear();if(refreshing)void acquire(0);else schedule();},5000);
      }
    }finally{if(version===epoch){flights.delete(offset);schedule();}}
  }
  let cachedRowHeight = 0;
  const readRowHeight = () => {
    if (!cachedRowHeight) cachedRowHeight = parseFloat(getComputedStyle(root!).getPropertyValue('--list-row-height')) || 56;
    return cachedRowHeight;
  };
  window.addEventListener('resize', () => { cachedRowHeight = 0; }, { passive: true, signal });
  function render(){
    frame=0;if(signal.aborted||!panelActive(panel)||refreshing||root.dataset.compareActive==='true')return;
    const rowHeight=readRowHeight();
    // SSR rows start in flow. Carry their measured positions into virtualization
    // in the same frame, including rows that are taller than the default slot.
    if(root.hasAttribute('data-list-seeded')){
      const seeded=groups.map(group=>{
        const rows=[...group.querySelectorAll<HTMLElement>(':scope > [data-list-entry]')];
        const layout=new ProfileListGeometry(rowHeight);
        rows.forEach((row,index)=>{const height=row.getBoundingClientRect().height;if(height)layout.measure(index,height);});
        return {group,rows,layout};
      });
      for(const {group,rows,layout} of seeded){
        const key=group.dataset.listWindow!;
        layouts.set(key,layout);
        group.style.height=`${layout.offset(counts[key]||0)}px`;
        rows.forEach((row,index)=>row.style.setProperty('--list-offset',`${layout.offset(index)}px`));
        group.style.removeProperty('--list-seeded-rows');
      }
      root.removeAttribute('data-list-seeded');
    }
    // Batch all layout reads before mutating group heights or child rows
    // so every scroll frame triggers at most one layout pass instead of N.
    const groupTops=groups.map(group=>group.getBoundingClientRect().top);
    const firstGroupIndex=groups.findIndex(group=>counts[group.dataset.listWindow!]>0);
    const lead=firstGroupIndex>=0&&groupTops[firstGroupIndex]<0?Math.min(ahead,innerHeight):0;
    const visiblePages=new Set<number>();
    const mounted=new Set<number>();
    wanted.clear();let base=0;
    const active=document.activeElement?.closest<HTMLElement>('[data-list-entry]');
    const activeId=Number(active?.dataset.listEntry);
    for(let groupIndex=0;groupIndex<groups.length;groupIndex++){
      const group=groups[groupIndex],key=group.dataset.listWindow!,count=counts[key]||0,top=groupTops[groupIndex];
      let layout=layouts.get(key);
      if(!layout||layout.estimate!==rowHeight){layout=new ProfileListGeometry(rowHeight);layouts.set(key,layout);}
      group.style.height=`${layout.offset(count)}px`;
      const visible=layout.window(top,innerHeight,count,0,0);
      profileListPages(base+visible.start,base+visible.end,total).forEach(offset=>visiblePages.add(offset));
      const range=layout.window(top,innerHeight,count,lead);
      const desired:HTMLElement[]=[];
      profileListPages(base+range.start,base+range.end,total).forEach(offset=>wanted.add(offset));
      for(let index=range.start;index<range.end;index++){
        const position=base+index,offset=Math.floor(position/profileListPageSize)*profileListPageSize;
        const id=local?local.ids[position]:pages.get(offset)?.[position-offset];
        const state=id===undefined?undefined:states.get(id);
        if(id!==undefined&&state){
          const row=rowCache.get(id)||createRow(state);
          rowCache.delete(id);rowCache.set(id,row);
          row.style.setProperty('--list-row',String(index));row.style.setProperty('--list-offset',`${layout.offset(index)}px`);
          const rowKey=`${epoch}:${rowHeight}:${key}:${index}`;
          if(row.dataset.listRowKey!==rowKey){row.dataset.listRowKey=rowKey;rowSizes.unobserve(row);rowSizes.observe(row);}
          desired.push(row);
        }
      }
      if(active&&active.parentElement===group&&!desired.includes(active)&&states.get(activeId)?.status===key&&
          (local?local.ids.includes(activeId):active.dataset.listRowKey?.startsWith(`${epoch}:`)))desired.push(active);
      const keep=new Set(desired);
      for(const child of [...group.children])if(!keep.has(child as HTMLElement)){
        rowLifecycle?.remove(child as HTMLElement);
        rowSizes.unobserve(child);delete (child as HTMLElement).dataset.listRowKey;child.remove();
      }
      desired.sort((a,b)=>Number(a.style.getPropertyValue('--list-row'))-Number(b.style.getPropertyValue('--list-row')));
      let cursor=group.firstChild;
      desired.forEach(row=>{
        if(row!==cursor)group.insertBefore(row,cursor);
        cursor=row.nextSibling;
        rowLifecycle?.observe?.(row);
        mounted.add(Number(row.dataset.listEntry));
      });
      base+=count;
    }
    if(anchor){
      if(anchor.row.isConnected){const shift=anchor.row.getBoundingClientRect().top-anchor.top;if(Math.abs(shift)>.5)window.scrollBy(0,shift);}
      anchor=undefined;
    }
    preview.refresh();
    const nearbyIds=new Set<number>();
    for(const offset of profileListDemand(visiblePages,wanted)){
      const ids=pageIds(offset);
      ids?.forEach(id=>nearbyIds.add(id));
      if(!previewingYear&&flights.size<2&&!ids?.every(id=>states.has(id)&&!staleRows.has(id))&&!flights.has(offset)&&!blocked.has(offset)&&retryTimer===undefined)void acquire(offset);
    }
    for(const id of rowCache.keys()){
      if(rowCache.size<=rowNodeLimit)break;
      if(!mounted.has(id))rowCache.delete(id);
    }
    if(states.size>stateLimit||stateTextSize>stateTextBudget){
      // Keep the active window resident when row data reaches its own budget.
      const defaultIds=new Set(defaultPage?.ids);
      for(const id of nearbyIds){const state=states.get(id);if(state){states.delete(id);states.set(id,state);}}
      for(const id of states.keys()){
        if(states.size<=stateLimit&&stateTextSize<=stateTextBudget)break;
        if(mounted.has(id)||nearbyIds.has(id)||defaultIds.has(id)||(owner&&editorStore.hasPendingSubject(subjectFor(states.get(id)!))))continue;
        stateTextSize-=stateSizes.get(id)!;
        stateSizes.delete(id);states.delete(id);rowCache.delete(id);staleRows.delete(id);
      }
      for(const [offset,ids] of pages)if(!ids.some(id=>states.has(id)))pages.delete(offset);
    }

  }
  function requestIndex(event:Event){
    if(!event.isTrusted)return;
    indexRequested=true;
    queueWarm();
  }
  function needsIndex(){
    return !index.ready||(index.resident&&(query.get('sort')||'title')!=='title');
  }
  function queueWarm(){
    if(!indexRequested)return;
    const connection=(navigator as Navigator&{connection?:{saveData?:boolean;effectiveType?:string}}).connection;
    const size=Object.values(JSON.parse(root.dataset.statusCounts||'{}') as Record<string,number>).reduce((a,b)=>a+b,0);
    if(signal.aborted||!panelActive(panel)||warming||warmTimer||indexDisabled||warmAttempts>=3||editorStore.hasPendingWrites()||!needsIndex()||!size||size>10000||connection?.saveData||/^(slow-)?2g$/.test(connection?.effectiveType||''))return;
    warmTimer=setTimeout(()=>{warmTimer=undefined;void warmIndex();},warmAttempts?30000:1000);
  }
  async function warmIndex(){
    if(!panelActive(panel)||signal.aborted||editorStore.hasPendingWrites()||!needsIndex())return;
    const version=writeVersion,controller=new AbortController();warming=controller;warmAttempts++;
    try{
      const response=await fetch(`${endpoint}/index`,{signal:AbortSignal.any([controller.signal,AbortSignal.timeout(15_000)]),cache:'no-store',priority:'low'});
      if(!response.ok){
        if([401,403,404].includes(response.status)){
          indexDisabled=true;
          panel.dispatchEvent(new Event('anylist:profile-access-changed',{bubbles:true}));
        }
        throw new Error('Index read failed');
      }
      const snapshot:ListIndexResponse=await response.json();
      if(signal.aborted||controller.signal.aborted||version!==writeVersion||editorStore.hasPendingWrites())return;
      if(!snapshot.complete){indexDisabled=true;return;}
      if(snapshot.canonical_membership)viewerMembership.publish(document.body.dataset.cacheUser,snapshot.canonical_membership);
      if(snapshot.category_presentation&&snapshot.category_presentation.revision!==presentationRevision){applyPresentation(snapshot.category_presentation);return;}
      checkedAt=Date.now();
      residentDisplay=false;
      index.publish(snapshot);
      publishOwnerIndex(snapshot);
      if(refreshing||root.dataset.compareActive==='true')return;
      local=index.select(query);
      root.dataset.listIndex=local?'ready':'server';
      if(local){geometry({...local,offset:0,results:[]});schedule();}
    }catch{/* Optional warming never blocks the usable server-backed list. */}
    finally{if(warming===controller)warming=undefined;queueWarm();}
  }

  async function revalidate(){
    if(checking||warming||refreshing||!panelActive(panel)||residentListFresh(checkedAt,profileRefreshAge)||editorStore.hasPendingWrites())return;
    checking=true;
    const version=epoch,write=writeVersion,readSignal=requests.signal;
    const params=new URLSearchParams(query);
    params.set('offset','0');params.set('limit',String(profileListPageSize));params.set('grouped','true');
    try{
      const useIndex=index.ready&&!index.resident;
      const path=useIndex?'index':`list?${params}`;
      const response=await fetch(`${endpoint}/${path}`,{signal:AbortSignal.any([readSignal,AbortSignal.timeout(15_000)]),cache:'no-store'});
      const canApply=()=>!readSignal.aborted&&version===epoch&&write===writeVersion&&panelActive(panel)&&!editorStore.hasPendingWrites();
      if(!canApply())return;
      if(!index.resident)checkedAt=Date.now();
      if([401,403,404].includes(response.status)){
        index.invalidate();local=null;
        panel.dispatchEvent(new Event('anylist:profile-access-changed',{bubbles:true}));return;
      }
      if(!response.ok)return;
      if(useIndex){
        const snapshot:ListIndexResponse=await response.json();
        if(!canApply())return;
        if(!snapshot.complete){indexDisabled=true;index.invalidate();reset();return;}
        if(snapshot.canonical_membership)viewerMembership.publish(document.body.dataset.cacheUser,snapshot.canonical_membership);
        const changes=index.changedRows(snapshot);
        // The membership index cannot detect cover, note or achievement changes.
        if(residentDisplay)for(const id of states.keys())staleRows.add(id);
        if(adapter.revalidateRow)for(const offset of wanted)for(const id of pageIds(offset)??[]){
          const state=states.get(id);
          if(state&&adapter.revalidateRow(state))staleRows.add(id);
        }
        if(!changes.length&&(snapshot.category_presentation?.revision??presentationRevision)===presentationRevision){
          if(staleRows.size)schedule();
          return;
        }
        for(const id of changes)if(states.has(id))staleRows.add(id);
        residentDisplay=false;
        index.publish(snapshot);
        publishOwnerIndex(snapshot);
        defaultPage=undefined;
        if(snapshot.category_presentation&&snapshot.category_presentation.revision!==presentationRevision)applyPresentation(snapshot.category_presentation);
        else reset(true);
        return;
      }
      const data:Page=await response.json();
      if(!canApply())return;
      const ids=data.results.map(entryId),before=pageIds(0);
      const wasResident=index.resident;
      if(wasResident){index.invalidate();checkedAt=Date.now();}
      const changed=wasResident||data.total!==total||Object.keys({...counts,...data.group_counts}).some(key=>counts[key]!==data.group_counts[key])||
        JSON.stringify(ids)!==JSON.stringify(before)||
        data.results.some(item=>{
          const previous=states.get(entryId(item));
          return item.updated_at!==previous?.updated_at||item.availability_reason!==previous?.availability_reason;
        });
      if(data.category_presentation&&data.category_presentation.revision!==presentationRevision){
        applyPresentation(data.category_presentation);
      }else if(changed){
        epoch++;requests.abort();requests=new AbortController();flights.clear();blocked.clear();
        clearTimeout(retryTimer);retryTimer=undefined;layouts.clear();
        index.invalidate();local=null;root.dataset.listIndex='server';
        pages.clear();data.results.forEach(rememberRead);pages.set(0,ids);
        defaultPage=query.toString()===defaultQuery?saveDefault(data):undefined;
        geometry(data);schedule();
        warmAttempts=0;queueWarm();
      }else{
        // Keep the visible window mounted while its replacement is in flight.
        // The normal demand loop refreshes stale rows and swaps in the response.
        for(const offset of wanted)if(offset!==0)for(const id of pages.get(offset)??[])staleRows.add(id);
        schedule();
      }
    }catch{if(!readSignal.aborted&&!index.resident)checkedAt=Date.now();}
    finally{checking=false;}
  }

  function reset(preserveGeometry=false, fallback?:SavedPage, serverWindow=false){
    epoch++;requests.abort();requests=new AbortController();flights.clear();blocked.clear();pages.clear();if(!preserveGeometry)layouts.clear();anchor=undefined;clearTimeout(retryTimer);retryTimer=undefined;
    if(index.resident&&!residentListFresh(checkedAt,profileRefreshAge)){index.invalidate();fallback=undefined;}
    local=serverWindow?null:index.select(query);root.dataset.listIndex=local?'ready':'server';
    error.hidden=true;wanted.clear();refreshing=true;
    if(local){geometry({...local,offset:0,results:[]});refreshing=false;schedule();}
    else if(fallback?.ids.every(id=>states.has(id))){
      pages.set(0,fallback.ids);geometry({...fallback,results:[]});refreshing=false;schedule();queueWarm();
    }
    else if(panelActive(panel))void acquire(0);else dirty=true;
  }
  function submit(fallback?:SavedPage, yearMode?:'preview'|'commit'){
    const values=new URLSearchParams();for(const [key,value] of new FormData(form))if(typeof value==='string')values.set(key,value);
    const next=profileListQuery(values,adapter.statuses,defaultSort);
    const sameQuery=next.toString()===query.toString();
    const selection=yearMode&&(!index.resident||residentListFresh(checkedAt,profileRefreshAge))?index.select(next):null;
    const cached=selection?.ids.slice(0,profileListPageSize).every(id=>states.has(id)&&!staleRows.has(id));
    if(yearMode==='preview'&&!cached){
      // Coalesce slider movement. Keep the current rows on screen until the next window arrives.
      if(searchTimer===undefined)searchTimer=setTimeout(()=>{
        searchTimer=undefined;
        submit(undefined,refreshing&&flights.has(0)?'preview':'commit');
      },160);
      return;
    }
    clearTimeout(searchTimer);searchTimer=undefined;preview.hide();
    if(yearMode&&sameQuery){
      if(yearMode==='commit'&&previewingYear){previewingYear=false;schedule();}
      return;
    }
    previewingYear=yearMode==='preview';
    query=next;controls.sync(query.get('status')||'all',defaultSort);
    root.dataset.status=query.get('status')||'';root.dataset.sort=query.get('sort')||'title';root.dataset.favorites=String(query.has('favorites'));
    root.dispatchEvent(new CustomEvent('anylist:list-filters-changed',{detail:{query:query.toString()}}));
    if(root.dataset.compareActive==='true'){dirty=true;return;}
    reset(false,fallback,yearMode==='commit'&&!cached);
  }
  function resetFiltersOnReturn(){
    for(const name of ['q','genre','favorites','status','year'])field(name).value='';
    filters.querySelector<HTMLInputElement>('#year-filter')!.value='0';
    field('sort').value=defaultSort;
    const reload=previewingYear||dirty||refreshing||query.toString()!==defaultQuery;
    dirty=false;
    if(reload)submit(defaultPage);
    else controls.sync('all',defaultSort);
  }
  let presentationRevision = Number(JSON.parse(root.dataset.categoryPresentation || 'null')?.revision || 0);
  function applyPresentation(presentation: CategoryPresentation) {
    if (presentation.revision <= presentationRevision) return;
    const visibleAnchor = [...root.querySelectorAll<HTMLElement>('[data-list-entry]')]
      .find(row => row.getBoundingClientRect().bottom > 0);
    const anchorTop = visibleAnchor?.getBoundingClientRect().top;
    presentationRevision = presentation.revision;
    defaultPage=undefined;
    root.dataset.categoryPresentation = JSON.stringify(presentation);
    adapter.statuses = presentation.categories.map(category => [category.id, category.label] as const);
    index.setOrder(adapter.statuses);
    const statusFilters = root.querySelector('.status-filters')!;
    const sections = root.querySelector('#entry-groups');
    for (const category of presentation.categories) {
      const button = statusFilters.querySelector<HTMLElement>(`[data-status="${category.id}"]`);
      if (button) {
        button.hidden = category.hidden;
        button.querySelector('[data-category-filter-label]')!.textContent = category.label;
        statusFilters.append(button);
      }
      const section = sections?.querySelector<HTMLElement>(`[data-list-group="${category.id}"]`);
      if (section) {
        section.querySelector('h2')!.textContent = category.label;
        sections!.append(section);
      }
    }
    groups = [...root.querySelectorAll<HTMLElement>('[data-list-window]')];
    if (owner && root.dataset.listDomain === 'game') acceptGameCategories(presentation);
    if (presentation.categories.some(category => category.hidden && category.id === field('status').value)) {
      field('status').value = '';
      submit();
    } else reset(true);
    requestAnimationFrame(() => {
      if (visibleAnchor?.isConnected && anchorTop !== undefined) {
        window.scrollBy(0, visibleAnchor.getBoundingClientRect().top - anchorTop);
      }
    });
  }
  document.addEventListener(`anylist:${root.dataset.listDomain}-categories`, event => {
    if (owner) {
      applyPresentation((event as CustomEvent<CategoryPresentation>).detail);
    }
  }, {signal});
  filters.addEventListener('pointerdown',requestIndex,{signal});
  filters.addEventListener('keydown',requestIndex,{signal});
  form.addEventListener('submit',event=>{event.preventDefault();submit();},{signal});
  filters.querySelectorAll<HTMLButtonElement>('[data-status]').forEach(button=>button.addEventListener('click',()=>{field('status').value=button.dataset.status==='all'?'':button.dataset.status!;submit();},{signal}));
  form.addEventListener('input',event=>{if((event.target as Element).closest('[data-category-editor]'))return;const input=event.target as HTMLInputElement;if(input.id==='year-filter'){submit(undefined,'preview');return;}clearTimeout(searchTimer);if(input.name==='q')searchTimer=setTimeout(submit,250);else submit();},{signal});
  filters.querySelector('#year-filter')!.addEventListener('change',()=>submit(undefined,'commit'),{signal});
  window.addEventListener('scroll',()=>{
    if(!panelActive(panel))return;
    const now=performance.now();
    if(scrollY!==previousY)ahead=Math.min(innerHeight,Math.max(240,Math.abs(scrollY-previousY)/Math.max(1,now-previousTime)*250));
    previousY=scrollY;previousTime=now;schedule();
  },{signal,passive:true});
  window.addEventListener('resize',schedule,{signal});
  panel.addEventListener('anylist:panel-active',()=>{
    if(requests.signal.aborted)requests=new AbortController();
    blocked.clear();
    if(resetOnReturn){resetOnReturn=false;resetFiltersOnReturn();}
    else if(dirty){dirty=false;submit();}
    schedule();queueWarm();
  },{signal});
  panel.addEventListener('anylist:panel-revalidate',()=>void revalidate(),{signal});
  panel.addEventListener('anylist:capture-list-return',event=>{
    const capture=(event as CustomEvent<{target:HTMLElement; saved:boolean; compact?:boolean}>).detail;
    if(refreshing||dirty||searchTimer||!error.hidden||root.dataset.compareActive==='true')return;
    const mountedIds=[...root.querySelectorAll<HTMLElement>('[data-list-entry]')].map(row=>Number(row.dataset.listEntry));
    const visibleOffsets=[...wanted].slice(0,6);
    const savedPages=[...pages].filter(([offset])=>offset===0||visibleOffsets.includes(offset));
    const ids=new Set([...mountedIds,...(defaultPage?.ids||[]),...savedPages.flatMap(([,values])=>values),
      ...visibleOffsets.flatMap(offset=>pageIds(offset)||[])]);
    const retainDisplay=residentDisplay&&!!local&&!capture.compact;
    if(retainDisplay)for(const row of index.snapshot()?.results||[])ids.add(row[0]);
    const rows=[...ids].map(id=>states.get(id)).filter((row):row is ListState=>!!row);
    const target=capture.target;
    target.querySelectorAll('.compare-mode-switch,.compare-empty-state,[data-compare-group]').forEach(node=>node.remove());
    const compareBtn=target.querySelector<HTMLElement>('[data-profile-compare]');
    if(compareBtn){delete compareBtn.dataset.compareMounted;compareBtn.removeAttribute('data-compare-loading');}
    rowLifecycle?.resetSnapshot?.(target);
    copyReturnForm(root,target.querySelector('[data-virtual-list]')!);
    const script=target.ownerDocument.createElement('script');
    script.id='virtual-list-page';script.type='application/json';target.append(script);
    const {results:_initialRows,...facets}=initial;
    writeReturnSeed(target,'#virtual-list-page',{
      ...facets,offset:0,total,group_counts:counts,
      status_counts:JSON.parse(root.dataset.statusCounts||'{}'),
      genres:[...root.querySelectorAll<HTMLOptionElement>('#genre-filter option')].map(option=>option.value).filter(Boolean),
      years:JSON.parse(root.querySelector<HTMLInputElement>('#year-filter')?.dataset.years||'[]'),
      results:rows,returnList:{query:query.toString(),checkedAt,ahead,index:capture.compact?undefined:index.snapshot(),pages:savedPages,residentDisplay:retainDisplay,
        defaultPage,staleRows:[...staleRows].filter(id=>ids.has(id))},
    });
    capture.saved=true;
  },{signal});
  panel.addEventListener('anylist:panel-inactive',()=>{
    resetOnReturn=true;
    controls.close();preview?.hide();dirty=dirty||refreshing;
    clearTimeout(searchTimer);searchTimer=undefined;clearTimeout(retryTimer);retryTimer=undefined;
    requests.abort();epoch++;flights.clear();warming?.abort();clearTimeout(warmTimer);warmTimer=undefined;
    rowSizes.disconnect();
    for(const row of root.querySelectorAll<HTMLElement>('[data-list-row-key]'))delete row.dataset.listRowKey;
  },{signal});
  window.addEventListener('pageshow',event=>{
    if(event.persisted&&panelActive(panel))resetFiltersOnReturn();
  },{signal});
  async function refreshCommitted(){
    if(!panelActive(panel)){dirty=true;return;}
    const version=++epoch,write=writeVersion;
    requests.abort();requests=new AbortController();flights.clear();blocked.clear();
    clearTimeout(retryTimer);retryTimer=undefined;
    const params=new URLSearchParams(query);
    params.set('offset','0');params.set('limit',String(profileListPageSize));params.set('grouped','true');
    try{
      const response=await fetch(`${endpoint}/list?${params}`,{signal:AbortSignal.any([requests.signal,AbortSignal.timeout(15_000)]),cache:'no-store'});
      if(!response.ok||signal.aborted||version!==epoch||write!==writeVersion||!panelActive(panel))return;
      const data:Page=await response.json();
      if(signal.aborted||version!==epoch||write!==writeVersion||!panelActive(panel))return;
      if(data.category_presentation&&data.category_presentation.revision!==presentationRevision){applyPresentation(data.category_presentation);return;}
      data.results.forEach(rememberRead);
      const ids=data.results.map(entryId);
      pages.set(0,ids);
      if(query.toString()===defaultQuery)defaultPage=saveDefault(data);
      for(const offset of wanted)if(offset!==0)for(const id of pages.get(offset)??[])staleRows.add(id);
      geometry(data);schedule();queueWarm();
    }catch{/* Keep current mounted rows visible if background reconciliation fails. */}
  }
  document.addEventListener('anylist:editor-state',event=>{
    const title=(event as CustomEvent<EditorTitle>).detail;if(!owner||!adapter.accepts(title))return;
    writeVersion++;warming?.abort();warmAttempts=0;
    if(adapter.projected?.(title))return;
    const state=fromTitle(title);remember(state);index.update(state);
    // Reorder complete local membership immediately, preserving row geometry.
    if(local)reset(true);
    queueWarm();
  },{signal});
  document.addEventListener('anylist:editor-committed',event=>{
    const title=(event as CustomEvent<{title:EditorTitle}>).detail.title;if(!owner||!adapter.accepts(title))return;
    writeVersion++;warming?.abort();warmAttempts=0;
    defaultPage=undefined;
    if(adapter.projected?.(title)){
      // One canonical edit can add, move or remove both display rows.
      for(const id of [title.id!,-title.id!])if(states.has(id))staleRows.add(id);
      index.invalidate();void refreshCommitted();return;
    }
    const state=fromTitle(title);remember(state);index.update(state);
    if(adapter.removeChildren&&!title.entry)for(const child of [...states.values()])if(child.base_work_id===title.id){
      const removed={...child,listed:false};remember(removed);index.update(removed);
    }
    // State events already update a complete index. Keep mounted rows in place
    // while reconciling server-backed membership so saving never flashes the list.
    if(local){if(adapter.removeChildren&&!title.entry)reset(true);}
    else void refreshCommitted();
    queueWarm();
  },{signal});
  function seedEditor(event:Event){
    const target=event.target as Element;
    if(!owner||!target.closest(adapter.editorControls))return;
    const row=target.closest<HTMLElement>('[data-list-entry]');
    const state=row&&states.get(Number(row.dataset.listEntry));
    if(!state)return;
    const title=editorStore.seed(adapter.editorTitle(state));
    if(event.type==='click')adapter.onClick?.(target,title,state);
  }
  for(const event of ['pointerover','focusin','click'])root.addEventListener(event,seedEditor,{signal});
  signal.addEventListener('abort',()=>{warming?.abort();clearTimeout(warmTimer);states.clear();stateSizes.clear();rowCache.clear();staleRows.clear();index.invalidate();requests.abort();rowSizes.disconnect();clearTimeout(searchTimer);clearTimeout(retryTimer);cancelAnimationFrame(frame);pages.clear();layouts.clear();},{once:true});
  const compareButton = !owner ? root.querySelector<HTMLButtonElement>('[data-profile-compare]') : null;
  if(compareButton){
    let compareReady = false;
    let pendingCompareOpen = false;
    const earlyCompareClick = () => {
      if (compareReady) return;
      pendingCompareOpen = !pendingCompareOpen;
      compareButton.toggleAttribute('data-compare-loading', pendingCompareOpen);
    };
    compareButton.addEventListener('click', earlyCompareClick, {signal});
    const applyStatusCounts=(statusCounts:Record<string,number>)=>{
      const totalCount=Object.values(statusCounts).reduce((a,b)=>a+Number(b),0);
      root.querySelectorAll<HTMLElement>('[data-list-status-count]').forEach(node=>{
        node.textContent=String(node.dataset.listStatusCount==='all'?totalCount:statusCounts[node.dataset.listStatusCount!]||0);
      });
    };
    void import('./profile-compare').then(({mountProfileCompare})=>{
      compareReady = true;
      compareButton.removeEventListener('click', earlyCompareClick);
      compareButton.removeAttribute('data-compare-loading');
      if(signal.aborted)return;
      mountProfileCompare({
        root,
        panel,
        signal,
        domain,
        scope,
        endpoint,
        autoOpen: pendingCompareOpen,
        getStatuses:()=>adapter.statuses,
        getIndexSnapshot:()=>index.snapshot(),
        publishTargetIndex(snapshot){
          checkedAt=Date.now();
          residentDisplay=false;
          index.publish(snapshot);
          local=index.select(query);
          root.dataset.listIndex=local?'ready':'server';
        },
        getState:id=>states.get(id),
        rememberState:state=>rememberRead(state),
        setCompareActive(active){
          if(active){
            root.dataset.compareActive='true';
            return;
          }
          delete root.dataset.compareActive;
          if(dirty){
            dirty=false;
            reset();
          }else{
            // Compare temporarily owns the list groups and can hydrate rows
            // that were never resident in the normal virtualizer. Rebuild the
            // normal geometry when it gives control back so every original
            // row can be selected again after repeated compare cycles.
            reset(false);
          }
          if(!refreshing){
            if(frame){cancelAnimationFrame(frame);frame=0;}
            render();
          }
        },
        setStatusCounts(compareCounts){
          if(compareCounts)applyStatusCounts(compareCounts);
          else applyStatusCounts(JSON.parse(root.dataset.statusCounts||'{}'));
        },
        refreshCoverPreview:()=>preview.refresh(),
      });
    }).catch(()=>{
      compareButton.removeEventListener('click', earlyCompareClick);
      compareButton.removeAttribute('data-compare-loading');
    });
  }
  controls.sync(query.get('status')||'all',defaultSort);schedule();queueWarm();
}

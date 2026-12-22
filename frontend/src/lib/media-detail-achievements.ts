import {editorStore,type EditorTitle} from './editor-store';
import {watchAchievementCatalogue,type AchievementCatalogue,type AchievementCatalogueResponse} from './game-achievement-catalogue';
import {gameProgress} from './game-progress';
import {reveal} from './ui-motion';
import {beginDetailTabLoading} from './detail-tab-loading';

type AchievementRow = {
  id:number; app_id:string; api_name:string; name:string; description:string|null;
  icon_url:string|null; locked_icon_url:string|null; hidden:boolean;
  group_id:string|null; group_name:string|null;
  global_percentage:number|null; unlocked:boolean; steam_unlocked:boolean|null;
};

/** Catalogue evidence is shared; unlocked rows are fetched only for this viewer. */
export function mountDetailAchievements(root:HTMLElement,id:number,signal:AbortSignal,initial?:AchievementCatalogueResponse){
  const host=root.querySelector<HTMLElement>('[data-detail-achievements]');if(!host)return ()=>{};
  const tab=root.querySelector<HTMLButtonElement>('[data-detail-tab="achievements"]')!;
  const heading=host.querySelector<HTMLElement>('[data-achievement-progress]')!;
  const header=host.querySelector<HTMLElement>('[data-achievement-heading]')!;
  const status=host.querySelector<HTMLElement>('[data-achievement-status]')!;
  const rows=host.querySelector<HTMLElement>('[data-achievement-rows]')!;
  const columns=host.querySelector<HTMLElement>('[data-achievement-columns]')!;
  const template=host.querySelector<HTMLTemplateElement>('[data-achievement-row]')!;
  const more=host.querySelector<HTMLButtonElement>('[data-achievement-more]')!;
  const sentinel=host.querySelector<HTMLElement>('[data-achievement-sentinel]')!;
  const publicGame=root.hasAttribute('data-public-game');
  let title=publicGame?undefined:editorStore.findSubject({kind:'game',catalogue_id:id});
  let catalogue:AchievementCatalogue|undefined,offset=0,total=0,busy=false,loaded=false;
  let request:AbortController|undefined,generation=0,needsReset=false;
  let rowApp:string|null|undefined;
  let definitionError='',sourceStatus:AchievementCatalogueResponse['status']|undefined;
  const definitions=new Map<number,AchievementRow>();
  const groupHeaders=new Map<string,HTMLElement>();
  const storageKey=`anylist.achievement-reveals:${id}`;
  const revealed=new Set<string>();
  try {
    const saved:unknown=JSON.parse(sessionStorage.getItem(storageKey)||'[]');
    if(Array.isArray(saved))for(const key of saved)if(typeof key==='string')revealed.add(key);
  } catch { /* The mounted tab still remembers reveals when storage is disabled. */ }
  const resetRows=(clear=false)=>{
    request?.abort();generation++;busy=false;loaded=false;needsReset=true;
    if(clear){rows.replaceChildren();definitions.clear();groupHeaders.clear();offset=total=0;rowApp=undefined;columns.hidden=more.hidden=header.hidden=true;definitionError='';}
  };
  const paintStatus=()=>{
    const loading=visible()&&!loaded&&(!!sourceStatus?.pending||busy);
    status.textContent=definitionError||
      (sourceStatus?.error?'Some achievement data is temporarily unavailable.':
      loading?'':
      loaded&&!total?(catalogue?.total===0?'No achievements available.':'Achievement definitions are unavailable.'):
      catalogue?.availability==='partial'?'Achievement data is partial.':
      catalogue&&catalogue.total==null?'Achievement availability is unknown.':'');
    status.hidden=header.hidden||!status.textContent;
  };
  const state=()=>title?.entry?.achievements||title?.game_state?.achievements||{};
  const completed=(row:AchievementRow)=>state().mode==='targeted'?row.unlocked:(row.steam_unlocked ?? row.unlocked);
  const visible=()=>tab.getAttribute('aria-selected')==='true';
  const paint=()=>{
    const summary={...state(),...(catalogue?.total!=null?{total:catalogue.total}: {})};
    const progress=gameProgress({achievements:summary}).achievement;
    heading.textContent=!publicGame&&summary.mode&&progress?`Achievements · ${progress}`:'Achievements';
    columns.hidden=!definitions.size;
    for(const card of rows.querySelectorAll<HTMLElement>('[data-achievement-id]')){
      const row=definitions.get(Number(card.dataset.achievementId));
      if(!row)continue;
      const progress=completed(row);
      card.toggleAttribute('data-achievement-locked',progress===false);
      card.toggleAttribute('data-achievement-unlocked',progress===true);
      card.querySelector('.game-achievement-secret')!.setAttribute('aria-label',
        progress===false?'Reveal locked secret achievement':'Reveal secret achievement');
      card.querySelector('[data-achievement-state]')!.textContent=progress===true?'Unlocked':progress===false?'Locked':row.unlocked?'Saved selection':'';
    }
  };
  const append=(row:AchievementRow)=>{
    definitions.set(row.id,row);
    let destination:HTMLElement=rows;
    if(row.group_id||row.group_name){
      const key=row.group_id||row.group_name!;
      let group=groupHeaders.get(key);
      if(!group){
        group=document.createElement('li');group.className='game-achievement-group';group.dataset.achievementGroup=key;
        group.innerHTML='<div class="game-achievement-group-heading"><h3></h3><span data-achievement-group-count></span></div><ul></ul>';group.querySelector('h3')!.textContent=row.group_name||key;
        rows.append(group);groupHeaders.set(key,group);
      }
      destination=group.querySelector('ul')!;
      const count=group.querySelector<HTMLElement>('[data-achievement-group-count]')!;
      count.textContent=`${Number(count.dataset.count||0)+1} achievements`;count.dataset.count=String(Number(count.dataset.count||0)+1);
    }
    const card=template.content.firstElementChild!.cloneNode(true) as HTMLLIElement;
    card.dataset.achievementId=String(row.id);
    card.toggleAttribute('data-achievement-rare',row.global_percentage!=null&&row.global_percentage<5);
    const secret=card.querySelector<HTMLButtonElement>('.game-achievement-secret')!;
    const body=card.querySelector<HTMLElement>('.game-detail-achievement-body')!;
    const heading=body.querySelector('h3')!;
    const global=card.querySelector<HTMLElement>('.game-achievement-global')!;
    global.textContent=row.global_percentage==null?'—':`${Number(row.global_percentage.toFixed(1))}%`;
    global.setAttribute('aria-label',row.global_percentage==null?'Global unlock rate unavailable':`${global.textContent} global unlocks`);
    const key=`${row.app_id}:${row.api_name}`;
    const show=(animate=false)=>{
      heading.textContent=row.name;
      const description=body.querySelector('p')!;
      description.textContent=row.description;
      description.hidden=!row.description;
      const art=completed(row)===false?row.locked_icon_url||row.icon_url:row.icon_url||row.locked_icon_url;
      if(art){
        const image=document.createElement('img');
        image.alt='';image.loading='lazy';image.width=image.height=44;image.src=art;
        image.addEventListener('error',()=>image.remove(),{once:true});
        const icon=body.querySelector('[data-achievement-art]')!;
        icon.append(image);
      }
      body.hidden=false;
      if(document.activeElement===secret){heading.tabIndex=-1;heading.focus({preventScroll:true});}
      secret.hidden=true;
      if(animate)reveal(body);
    };
    if(row.hidden&&completed(row)!==true&&!revealed.has(key)){
      body.hidden=true;secret.hidden=false;
      secret.addEventListener('click',()=>{
        revealed.add(key);
        try { sessionStorage.setItem(storageKey,JSON.stringify([...revealed])); } catch { /* Session storage is optional. */ }
        show(true);
      },{once:true});
    }else show();
    destination.append(card);
  };
  const load=async()=>{
    if(signal.aborted||busy||!visible())return;
    const firstPage=!loaded&&!definitions.size;
    if(firstPage){
      if(document.activeElement===more)tab.focus({preventScroll:true});
      definitionError='';header.hidden=more.hidden=true;
    }
    busy=true;more.disabled=true;request=new AbortController();const active=generation,reset=needsReset;paintStatus();
    const finishLoading=firstPage?beginDetailTabLoading(host,request.signal):undefined;
    try{
      const query=new URLSearchParams({offset:String(reset?0:offset),limit:'50',include_store:'true',sort:'global'});
      const response=await fetch(`/api/proxy/tracking/games/works/${id}/achievements?${query}`,{signal:request.signal,cache:'no-store'});
      if(!response.ok)throw new Error('Achievements are temporarily unavailable.');
      const page=await response.json();if(finishLoading)await finishLoading();if(signal.aborted||active!==generation)return;
      if(!reset&&offset>0&&page.steam_app_id!==rowApp){resetRows(true);void load();return;}
      if(reset){rows.replaceChildren();definitions.clear();offset=0;needsReset=false;}
      rowApp=page.steam_app_id;
      for(const row of page.results)append(row);
      total=page.total;offset+=page.results.length;loaded=true;more.hidden=offset>=total||!page.results.length;sentinel.hidden=more.hidden;
      definitionError='';header.hidden=false;more.textContent='Show more';paint();paintStatus();
      if(page.achievement_catalogue)catalogueWatch.accept(page.achievement_catalogue);
    }catch(error){if(finishLoading)await finishLoading();if(!signal.aborted&&active===generation&&(error as Error).name!=='AbortError'){definitionError='Achievements are temporarily unavailable.';header.hidden=false;paintStatus();more.hidden=false;sentinel.hidden=true;more.textContent='Retry';}}
    finally{if(active===generation){busy=false;more.disabled=false;paintStatus();}}
  };
  const catalogueWatch=watchAchievementCatalogue(id,signal,(data,source)=>{
    const appChanged=!!catalogue&&catalogue.steam_app_id!==data.steam_app_id;
    const refreshed=sourceStatus?.pending&&!source.pending&&!source.error;
    const definitionsChanged=catalogue&&data.definitions_available&&(catalogue.total!==data.total||!catalogue.definitions_available||catalogue.availability!==data.availability);
    if(appChanged){if(rowApp!==data.steam_app_id)resetRows(true);}
    else if(definitionsChanged||refreshed&&loaded)resetRows();
    catalogue=data;sourceStatus=source;
    const known=!!state().mode||!!data.total||data.definitions_available&&data.total!==0;
    const empty=(data.total===0&&!source.pending||appChanged&&!data.steam_app_id)&&!state().mode;
    if(known){tab.hidden=false;tab.disabled=false;}
    if(empty){
      if(visible())root.querySelector<HTMLButtonElement>('[data-detail-tab="overview"]')?.click();
      const focused=document.activeElement===tab||host.contains(document.activeElement);tab.hidden=true;tab.disabled=true;tab.tabIndex=-1;
      if(focused)root.querySelector<HTMLButtonElement>('[data-detail-tab="overview"]')?.focus({preventScroll:true});
    }
    paintStatus();
    paint();if(visible()&&!loaded)void load();
  },root,{includeStore:true,initial,shouldPoll:data=>visible()?loaded:data.total==null});
  more.addEventListener('click',()=>void load(),{signal});
  const observer=typeof IntersectionObserver==='function'?new IntersectionObserver(entries=>{
    if(entries.some(entry=>entry.isIntersecting)&&!more.hidden)void load();
  },{rootMargin:'500px 0px'}):undefined;
  observer?.observe(sentinel);
  signal.addEventListener('abort',()=>observer?.disconnect(),{once:true});
  if(!publicGame)document.addEventListener('anylist:editor-state',event=>{
    const next=(event as CustomEvent<EditorTitle>).detail;if(next.type!=='game'||next.id!==id)return;
    title=next;if(state().mode){tab.hidden=false;tab.disabled=false;}paint();
  },{signal});
  if(!publicGame)document.addEventListener('anylist:entry-saved',event=>{
    const saved=(event as CustomEvent).detail;if(saved.subject?.kind!=='game'||saved.subject.catalogue_id!==id)return;
    resetRows();if(visible())void load();
  },{signal});
  signal.addEventListener('abort',()=>request?.abort(),{once:true});
  paint();return ()=>{if(!loaded)void load();else catalogueWatch.resume();};
}

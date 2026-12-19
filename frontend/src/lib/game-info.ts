import {detailBackground,type DetailLoadState} from './detail-background';
import {gameAgeRating,hasSteamRequirements,requirementRows,type GameInfo} from './game-info-data';
import {gameMobilePlatforms,prepareDetail} from './media-detail-data';
import {deviceStoreCountry} from './store-country';
import {bindGameSection,gameSectionPending} from './game-section-loading';
import {createLoadingReveal,LOADING_REVEAL_WAIT_MS} from './loading-reveal';
import {publishGameRelease,type GameRelease} from './game-primary';

type InfoResponse={info:GameInfo|null;status:DetailLoadState;country:string;country_source:string;release?:GameRelease|null};
export function mountGameInfo(root:HTMLElement,id:number,signal:AbortSignal,initial:{platforms:string[];info:GameInfo|null;country:string;country_source:string;status?:DetailLoadState},setRequirementsAvailable:(available:boolean)=>void) {
  const section=root.querySelector<HTMLElement>('[data-game-requirements]');if(!section)return;
  const ages=[...root.querySelectorAll<HTMLElement>('[data-game-age-rating]')];
  const age=(info:GameInfo|null,country:string)=>{
    const value=gameAgeRating(info,country);
    for(const element of ages){element.hidden=!value;if(value){element.querySelector('dd')!.textContent=value.label;element.title=value.detail;}}
  };
  let info=initial.info,platforms=initial.platforms;
  let hasRows=initial.info?.requirements!==undefined;
  let state=initial.status;
  const direct=new URLSearchParams(location.search).get('tab')==='requirements';
  let requestedRows=direct;
  const reveal=createLoadingReveal();
  const loading=section.querySelector<HTMLElement>('[data-requirements-loading]')!;
  const failure=section.querySelector<HTMLElement>('[data-requirements-error]')!;
  const content=section.querySelector<HTMLElement>('.game-requirements-grid')!;
  let loadingTimer:ReturnType<typeof setTimeout>|undefined;
  signal.addEventListener('abort',()=>{clearTimeout(loadingTimer);reveal.cancel();},{once:true});
  age(info,initial.country_source==='account'?initial.country:deviceStoreCountry());
  const publishRequirements=()=>{
    const available=hasSteamRequirements(info,platforms);
    if(!available&&!(requestedRows&&state&&gameSectionPending(state)))setRequirementsAvailable(false);
    for(const part of ['minimum','recommended'] as const){
      const container=section.querySelector<HTMLElement>(`[data-requirements-part="${part}"]`)!,rows=available?requirementRows(info,part):[];
      container.hidden=!rows.length;const list=container.querySelector('dl')!;
      const content=document.createDocumentFragment();
      for(const row of rows){const group=document.createElement('div');if(row.label){const term=document.createElement('dt');term.textContent=row.label;group.append(term);}const value=document.createElement('dd');value.textContent=row.value;group.append(value);content.append(group);}
      list.replaceChildren(content);
    }
    const link=section.querySelector<HTMLAnchorElement>('[data-game-requirements-source]')!;
    link.hidden=!available||!hasRows;
    if(available&&hasRows)link.href=`https://store.steampowered.com/app/${info!.steam_app_id}/#app_system_requirements`;
    else link.removeAttribute('href');
    if(available)setRequirementsAvailable(true);
  };
  root.addEventListener('anylist:game-primary',event=>{
    const data=(event as CustomEvent).detail;
    if(data.id!==id)return;
    platforms=gameMobilePlatforms(prepareDetail(data));
    publishRequirements();
  },{signal});
  const apply=(data:InfoResponse)=>{
    publishGameRelease(root,data.release,signal);
    age(data.info,data.country);
    info=data.info;
    state=data.status;
    hasRows=info?.requirements!==undefined;
    publishRequirements();
    return data.status;
  };
  const path=`/api/proxy/tracking/games/works/${id}/info?country=${deviceStoreCountry()}`;
  const summary=new AbortController();
  signal.addEventListener('abort',()=>summary.abort(),{once:true});
  const resource=detailBackground<InfoResponse>(path,signal,apply,(state,error)=>{
    const busy=!hasRows&&state==='loading';
    if(busy){
      reveal.begin();
      loadingTimer??=setTimeout(()=>{loading.hidden=false;},LOADING_REVEAL_WAIT_MS);
    }else{
      clearTimeout(loadingTimer);loadingTimer=undefined;loading.hidden=true;
    }
    section.setAttribute('aria-busy',String(busy));
    failure.hidden=hasRows||state!=='retry';
    if(!failure.hidden)failure.querySelector('span')!.textContent=error||'PC requirements are temporarily unavailable.';
    if(state==='ready'&&hasRows)reveal.finish([content],signal);
    else if(!busy)reveal.cancel();
  });
  failure.querySelector('button')!.addEventListener('click',()=>void resource.retry(),{signal});
  if(direct){
    if(gameSectionPending(initial.status,root.dataset.gamePrimaryPending==='true')||initial.status?.error){
      bindGameSection(root,section,signal,resource,initial.status);
    }
  }else if(!initial.info?.requirements_available&&!hasRows){
    const discovery=detailBackground<InfoResponse>(`${path}&include_requirements=false`,summary.signal,apply,()=>{});
    bindGameSection(root,section,summary.signal,discovery,initial.status);
  }
  return ()=>{
    if(requestedRows||hasRows)return;
    requestedRows=true;
    summary.abort();
    void resource.load();
  };
}

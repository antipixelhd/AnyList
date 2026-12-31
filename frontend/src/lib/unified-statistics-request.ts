import type {MediaScope} from './stats-overview-data';
import {gameStatisticsParams,type GameStatsResponse} from './game-statistics-data.ts';
import {gameStatisticsView,type StatisticsDomain,type UnifiedStatistics} from './unified-statistics-data.ts';
export interface StatisticsSelection {domain:StatisticsDomain;media:MediaScope;section:string;sort:string;page:number;generation?:number|null}
export function statisticsRequestKey(value:StatisticsSelection){return value.domain==='screen'?`screen:${value.media}:${value.section}`:`game:${value.section}:${value.sort}:${value.page}`;}
const bundledKey=(value:StatisticsSelection)=>value.domain==='game'&&value.section!=='overview'&&value.page===1?`game:${value.section}:rankings`:undefined;
export function createStatisticsReader(username:string,signal:AbortSignal,selection:()=>StatisticsSelection,callbacks:{render:(data:UnifiedStatistics)=>void;onError:(message:string,denied:boolean)=>void;onBusy:(busy:boolean,quiet?:boolean)=>void;changed:()=>void},request:typeof fetch=fetch){
  const cache=new Map<string,UnifiedStatistics>(),flights=new Map<string,Promise<UnifiedStatistics>>();let revision=0,selected=0;
  const newerCached=(domain:string,data:UnifiedStatistics)=>data.generation!=null&&[...cache].some(
    ([key,value])=>key.startsWith(domain+':')&&value.generation!=null&&value.generation>data.generation!,
  );
  const save=(value:StatisticsSelection,data:UnifiedStatistics)=>{
    const bundle=data.game?.rankings&&bundledKey(value);
    if(data.status!=='ready'||(data.refreshing&&!bundle))return;
    const domain=value.domain;
    if(newerCached(domain,data))return;
    const key=bundle||statisticsRequestKey(value);
    for(const [old,value] of cache)if(old.startsWith(domain+':')&&value.generation!==data.generation)cache.delete(old);
    cache.delete(key);cache.set(key,data);while(cache.size>12)cache.delete(cache.keys().next().value!);
  };
  const clear=()=>{revision++;cache.clear();flights.clear();};
  const cached=(value:StatisticsSelection,sortOnly=false)=>{
    const bundle=bundledKey(value);
    const data=(bundle&&cache.get(bundle))||cache.get(statisticsRequestKey(value));
    return data&&(!data.refreshing||sortOnly)?data:undefined;
  };
  const read=async(value:StatisticsSelection,background=false):Promise<UnifiedStatistics>=>{
    const stored=cached(value);if(stored)return stored;
    const key=bundledKey(value)??statisticsRequestKey(value);
    const existing=flights.get(key);
    if(existing){
      const data=await existing;
      // Older API deployments may still return only the requested ranking.
      if(data.game&&data.status==='ready'&&!data.game.rankings&&data.selectionSort!==value.sort)return read(value,background);
      return data;
    }
    const epoch=revision;
    const query=value.domain==='game'?gameStatisticsParams(value.section,value.sort,value.page,value.generation):new URLSearchParams({media_type:value.media,section:value.section});
    const path=value.domain==='game'?`games/users/${encodeURIComponent(username)}/statistics`:`profile/${encodeURIComponent(username)}/stats/overview`;
    const pending=(async()=>{
      const response=await request(`/api/proxy/tracking/${path}?${query}`,{signal,cache:'no-store',...(background?{priority:'low' as const}:{})});
      if(response.redirected||!response.ok)throw Object.assign(new Error(response.status===403?'This profile or media domain is unavailable.':'Unable to load statistics.'),{status:response.redirected?401:response.status});
      const payload=await response.json();const data=value.domain==='game'?gameStatisticsView(payload as GameStatsResponse,value.sort):payload as UnifiedStatistics;
      if(signal.aborted||epoch!==revision)throw new DOMException('Discarded statistics','AbortError');save(value,data);return data;
    })().finally(()=>{if(flights.get(key)===pending)flights.delete(key);});
    flights.set(key,pending);return pending;
  };
  return {
    seed(value:StatisticsSelection,data:UnifiedStatistics){save(value,data);},
    clear,
    async prefetch(value:StatisticsSelection){try{await read(value,true);}catch{/* Speculation never replaces usable data. */}},
    async load(_media?:MediaScope,quiet=false,background=false,sortOnly=false){
      const version=++selected,value=selection();
      const stored=cached(value,sortOnly);
      if(!background&&!stored)callbacks.onBusy(true,quiet);
      try{
        let data=stored??await read(value);
        if(!signal.aborted&&version===selected&&value.domain==='game'&&newerCached(value.domain,data))data=await read(value);
        if(!signal.aborted&&version===selected&&(value.domain!=='game'||!newerCached(value.domain,data))){
          if(data.game&&data.selectionSort!==value.sort)data=gameStatisticsView(data.game,value.sort);
          callbacks.render(data);
        }
      }
      catch(error){if(signal.aborted||version!==selected||(error as Error).name==='AbortError')return;const status=(error as {status?:number}).status;if(status===409){cache.clear();callbacks.changed();}else {const denied=[401,403,404].includes(status||0);if(denied)clear();callbacks.onError((error as Error).message,denied);}}
      finally{if(!background&&!signal.aborted&&version===selected)callbacks.onBusy(false,quiet);}
    },
    stop(){selected++;},
  };
}

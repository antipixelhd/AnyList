export type AchievementCatalogue={work_id:number;steam_app_id:string|null;total:number|null;availability:string;definitions_available:boolean};
export type AchievementCatalogueResponse={catalogue:AchievementCatalogue;status:{pending?:boolean;error?:string|null;state?:string;retry_after?:number}};

/** Upgrade optional capabilities without replacing personal state or drafts. */
export function watchAchievementCatalogue(id:number,signal:AbortSignal,apply:(data:AchievementCatalogue,status:AchievementCatalogueResponse['status'])=>void,
  primaryEvents:EventTarget|undefined=typeof document==='undefined'?undefined:document,
  {includeStore=false,initial,shouldPoll=()=>true}:{includeStore?:boolean;initial?:AchievementCatalogueResponse;shouldPoll?:(data:AchievementCatalogue)=>boolean}={}){
  const query=includeStore?`?${new URLSearchParams({include_store:'true'})}`:'';
  let timer:ReturnType<typeof setTimeout>|undefined,failures=0,running=false,refreshQueued=false,denied=false,bindingRevision=0;
  const seeded=initial?.catalogue.work_id===id;
  let latest:AchievementCatalogueResponse|undefined;
  const clearTimer=()=>{clearTimeout(timer);timer=undefined;};
  const bindingChanged=()=>{bindingRevision++;clearTimer();};
  const resume=()=>{
    if(!denied&&!running&&timer===undefined&&latest?.status?.pending&&shouldPoll(latest.catalogue))schedule(latest.status.retry_after||3);
  };
  const publish=(data:AchievementCatalogueResponse)=>{
    latest=data;
    apply(data.catalogue,data.status);
  };
  const schedule=(seconds:number)=>{
    clearTimer();
    if(!signal.aborted)timer=setTimeout(()=>{timer=undefined;void read();},Math.max(3,seconds)*1000);
  };
  const read=async()=>{
    if(signal.aborted||denied)return;
    if(running){refreshQueued=true;return;}
    clearTimer();running=true;
    const revision=bindingRevision;
    try{
      const response=await fetch(`/api/proxy/tracking/games/works/${id}/achievement-catalogue${query}`,{
        signal:AbortSignal.any([signal,AbortSignal.timeout(30_000)]),cache:'no-store',priority:'low'});
      if(signal.aborted||revision!==bindingRevision)return;
      if(response.status===401||response.status===403){denied=true;return;}
      if(!response.ok){
        const header=response.headers.get('Retry-After')||'';
        const delay=Number(header)||Math.max(0,(Date.parse(header)-Date.now())/1000);
        schedule(Math.max(delay||0,Math.min(300,5*2**Math.min(failures++,6))));return;
      }
      const data=await response.json();
      if(signal.aborted||revision!==bindingRevision||data.catalogue?.work_id!==id)return;
      failures=0;
      publish(data);
      if(data.status?.pending&&shouldPoll(data.catalogue))schedule(data.status.retry_after||3);
    }catch{
      // Retry transport failures without touching an existing personal draft.
      if(revision===bindingRevision)schedule(Math.min(300,5*2**Math.min(failures++,6)));
    }finally{
      running=false;
      if(refreshQueued){refreshQueued=false;if(timer===undefined)void read();}
      else resume();
    }
  };
  // Capture also observes the non-bubbling publication from a detail root while
  // an editor is open. Join an in-flight read rather than racing its old result.
  primaryEvents?.addEventListener('anylist:game-primary',event=>{
    const data=(event as CustomEvent).detail;
    if(data?.type!=='game'||data.id!==id)return;
    if(seeded&&Object.hasOwn(data,'steam_app_id')){
      if(data.steam_app_id===latest?.catalogue.steam_app_id)return;
      bindingChanged();
      publish({catalogue:{work_id:id,steam_app_id:data.steam_app_id,total:null,availability:'unknown',definitions_available:false},
        status:{state:data.steam_app_id?'pending':'unavailable',pending:!!data.steam_app_id}});
      if(data.steam_app_id)void read();
    }else if(!seeded&&timer===undefined)void read();
  },{signal,capture:true});
  signal.addEventListener('abort',()=>{if(timer!==undefined)clearTimeout(timer);},{once:true});
  if(seeded&&!signal.aborted){publish(initial);resume();}
  else void read();
  return {resume,accept(data:AchievementCatalogueResponse){
    if(signal.aborted||data.catalogue.work_id!==id)return;
    if(latest?.catalogue.steam_app_id!==data.catalogue.steam_app_id)bindingChanged();
    else if(!data.status.pending)clearTimer();
    publish(data);resume();
  }};
}

import {detailHints,detailDestination,fillDetailLoading} from './detail-loading.ts';
import {resolveGameId} from './game-discovery.ts';
import {resolveTitleId} from './title-discovery.ts';

const resolutionHost = '#resolve-title [data-detail-loading], [data-resolve-game] [data-detail-loading]';

type DetailNavigation = {
  to: URL;
  signal: AbortSignal;
  loader: () => Promise<void>;
  newDocument: Document;
};

/** Resolve in Astro's preparation step so the browser commits one history entry. */
export function prepareDiscoveryNavigation(event:DetailNavigation,fetcher:typeof fetch=fetch){
  const {to,signal,loader}=event;
  if(to.pathname!=='/discover-title'&&to.pathname!=='/discover-game')return false;
  const destination=detailDestination(to);
  if(!destination)return false;
  const id=Number(to.searchParams.get('id'));
  const {kind}=destination;
  if(kind==='unknown')return false;
  event.loader=async()=>{
    let message:string|undefined;
    try{
      const localId=kind==='game'?await resolveGameId(id,signal,fetcher)
        :await resolveTitleId(kind,id,signal,fetcher);
      if(signal.aborted)return;
      event.to=new URL(kind==='game'?`/games/${localId}`:`/title/${localId}`,to);
      event.to.hash=to.hash;
    }catch(error){
      if(signal.aborted)return;
      message=error instanceof Error?error.message:'Could not load details. Please try again.';
    }
    await loader();
    if(message&&!signal.aborted){
      const frame=event.newDocument?.querySelector<HTMLElement>(resolutionHost);
      if(frame)frame.dataset.resolutionError=message;
    }
  };
  return true;
}

export function mountDetailResolution(host:HTMLElement,resolve:(signal:AbortSignal)=>Promise<string>,navigate:(url:string)=>Promise<unknown>,signal:AbortSignal){
  const source=new URL(location.href);
  detailHints.scope(document.body.dataset.cacheUser||'anonymous');
  const hint=detailHints.get(source)||{kind:detailDestination(source)?.kind||'unknown'};
  const frame=host.querySelector<HTMLElement>('[data-detail-loading]')!;
  if(!frame.dataset.loadingSince)fillDetailLoading(frame,hint);
  if(hint.title)document.title=`${hint.title} · AnyList`;
  const message=frame.querySelector<HTMLElement>('[data-loading-status]')!,retry=frame.querySelector<HTMLButtonElement>('[data-loading-retry]')!;
  const fail=(reason:string)=>{
    frame.dataset.loadingError='';message.textContent=reason;retry.hidden=false;
    document.dispatchEvent(new Event('anylist:route-progress-end'));
  };
  let reading=false;
  const load=async()=>{
    if(reading||signal.aborted)return;reading=true;
    delete frame.dataset.loadingError;retry.hidden=true;message.textContent='Loading details…';
    document.dispatchEvent(new Event('anylist:route-progress-start'));
    try{
      const target=new URL(await resolve(signal),location.origin);
      if(signal.aborted)return;
      detailHints.set(target,hint);
      await navigate(target.pathname+target.search);
    }catch(error){
      if(signal.aborted)return;
      fail((error as Error).message);
    }finally{reading=false;}
  };
  retry.addEventListener('click',()=>void load(),{signal});
  const failed=frame.dataset.resolutionError;
  delete frame.dataset.resolutionError;
  if(failed)fail(failed);else void load();
}

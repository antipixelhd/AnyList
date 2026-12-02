import {trackBrowseSkeleton} from './browse-loading';
import {LOADING_REVEAL_WAIT_MS} from './loading-reveal';

/** Skip quick responses, and hold a skeleton that actually entered the viewport. */
export function beginDetailTabLoading(host:HTMLElement,signal:AbortSignal){
  const skeleton=host.querySelector<HTMLElement>('[data-detail-tab-skeleton]');
  if(!skeleton||signal.aborted)return;
  let timing:ReturnType<typeof trackBrowseSkeleton>|undefined;
  let stopped=false;
  const timer=setTimeout(()=>{
    skeleton.hidden=false;
    timing=trackBrowseSkeleton(skeleton);
  },LOADING_REVEAL_WAIT_MS);
  const stop=()=>{
    if(stopped)return;
    stopped=true;
    clearTimeout(timer);
    timing?.stop();
    skeleton.hidden=true;
    signal.removeEventListener('abort',stop);
  };
  signal.addEventListener('abort',stop,{once:true});
  return async()=>{
    clearTimeout(timer);
    if(!stopped&&skeleton.getClientRects().length)await timing?.settle(signal);
    stop();
  };
}

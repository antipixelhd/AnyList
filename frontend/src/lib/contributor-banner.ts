import {artworkIdentity,responsiveArtwork} from './responsive-artwork.ts';
import {heroFade,revealImageWhenReady} from './loading-reveal.ts';

type Work = {id?:number|null; backdrop?:string|null;list_status?:string|null};

export function contributorBanner(works:Work[], studioBanner?:string|null, inList=false, previous?:string) {
  const eligible=(work:Work)=>(!inList||work.list_status)&&work.backdrop;
  const first=works.find(eligible);
  const identity=previous && artworkIdentity(previous);
  const sameTitle=(work:Work)=>!!previous && (String(work.id)===previous ||
    !!work.backdrop && artworkIdentity(work.backdrop)===identity);
  const backdrop=(first && sameTitle(first) ? works.find(work=>eligible(work)&&!sameTitle(work)) ?? first : first)?.backdrop;
  return {src:responsiveArtwork(backdrop||studioBanner||null,{size:'w1280',route:'direct'})?.src||'',isLogo:!backdrop&&!!studioBanner};
}

// A contributor can have the originating movie as its first credit. Prefer
// another available backdrop before the incoming document becomes visible.
export function prepareContributorBanner(root:HTMLElement, previous?:string) {
  if (!previous) return;
  const image=root.querySelector<HTMLImageElement>('[data-contributor-banner]');
  const raw=root.querySelector('[data-contributor-data]')?.textContent;
  if (!image || !raw) return;
  const data=JSON.parse(raw);
  const banner=contributorBanner(data.works,data.kind==='studio'?data.banner:null,
    new URLSearchParams(root.dataset.contributorQuery).get('list_scope')==='in',previous);
  root.dataset.previousArtwork=previous;
  if (banner.src && banner.src!==image.getAttribute('src')) image.src=banner.src;
}

/** Fade the outgoing artwork before swapping sources; reveal only a loaded image. */
export function mountContributorBanner(image:HTMLImageElement, signal:AbortSignal) {
  const previous=image.closest<HTMLElement>('[data-contributor-page]')?.dataset?.previousArtwork;
  const container=image.closest('.contributor-banner');
  const reduced=matchMedia('(prefers-reduced-motion: reduce)');
  let animation:Animation|undefined,version=0,waiting=false;
  let target=image.getAttribute('src')||'';
  const cancelEntrance=target ? revealImageWhenReady(image,signal) : undefined;
  const cancel=()=>{animation?.cancel();animation=undefined;};
  const fade=(from:number,to?:number)=>{
    cancel();
    if(reduced.matches)return Promise.resolve();
    const current=image.animate([{opacity:from},to === undefined ? {} : {opacity:to}],
      to === undefined ? heroFade : {duration:220,easing:'ease-in-out',fill:'both'});
    animation=current;
    return current.finished.catch(()=>{});
  };
  const loaded=()=>{
    if(!waiting||signal.aborted)return;
    waiting=false;
    if(!image.naturalWidth||!image.getAttribute('src')){image.hidden=true;return;}
    cancel();image.hidden=false;
    const current=version;
    void fade(0).then(()=>{if(current===version)cancel();});
  };
  image.addEventListener('load',loaded,{signal});
  image.addEventListener('error',()=>{image.hidden=true;if(waiting){waiting=false;cancel();}},{signal});
  if(image.complete&&!image.naturalWidth)image.hidden=true;
  else if(target && image.complete && !image.hidden && !image.hasAttribute('data-already-visible'))void fade(0);
  image.removeAttribute('data-already-visible');
  reduced.addEventListener('change',cancel,{signal});
  signal.addEventListener('abort',()=>{version++;cancel();},{once:true});
  return (works:Work[], studioBanner?:string|null, inList=false)=>{
    if(signal.aborted)return;
    const {src,isLogo}=contributorBanner(works,studioBanner,inList,previous);
    if(src===target)return;
    cancelEntrance?.();
    target=src;waiting=false;
    const current=++version;
    const swap=()=>{
      if(signal.aborted||current!==version)return;
      cancel();image.hidden=true;
      container?.classList.toggle('is-logo',isLogo);
      if(src){waiting=true;image.src=src;if(image.complete)loaded();}
      else image.removeAttribute('src');
    };
    if(!image.hidden&&image.getAttribute('src')&&!reduced.matches)
      void fade(Number(getComputedStyle(image).opacity),0).then(swap);
    else swap();
  };
}

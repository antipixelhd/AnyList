import { revealLoadedArtwork } from './loading-reveal.ts';
import { trackBrowseSkeleton } from './browse-loading.ts';

/** Keep loaded images attached when metadata or selection changes. */
export function reconcileGalleryChildren(parent: HTMLElement, children: HTMLElement[]) {
  const wanted=new Set(children);
  [...parent.children].forEach(child=>{if(!wanted.has(child as HTMLElement))child.remove();});
  children.forEach((child,index)=>{
    if(parent.children[index]!==child)parent.insertBefore(child,parent.children[index]||null);
  });
}

/** Browser lazy loading may fetch far beyond the viewport. Gallery variants
 * get a source only when their preview actually intersects the visible area. */
export function createGalleryImageLoader(signal:AbortSignal,start:(button:HTMLElement)=>void) {
  const load=(button:HTMLElement)=>{
    const image=button.querySelector<HTMLImageElement>('img');
    observer.unobserve(button);
    if(signal.aborted||!image?.dataset.gallerySrc)return;
    image.src=image.dataset.gallerySrc;delete image.dataset.gallerySrc;start(button);
  };
  const observer=new IntersectionObserver(entries=>{
    for(const entry of entries){
      if(!entry.isIntersecting)continue;
      load(entry.target as HTMLElement);
    }
  },{rootMargin:'0px'});
  signal.addEventListener('abort',()=>observer.disconnect(),{once:true});
  return (button:HTMLElement,eager=false)=>{
    if(signal.aborted)return;
    if(button.querySelector<HTMLImageElement>('img')?.dataset.gallerySrc){
      if(eager)load(button);else observer.observe(button);
    }
    else start(button);
  };
}

/** A lazy image must retain a layout box to load; its skeleton covers the wait. */
export function createGalleryThumbnailWatcher(signal: AbortSignal, ready:(image:HTMLImageElement)=>void) {
  const watched=new WeakMap<HTMLImageElement,{src:string;cleanup:()=>void}>();
  const placeholders=new Map<HTMLElement,ReturnType<typeof trackBrowseSkeleton>>();
  signal.addEventListener('abort',()=>{
    for(const timing of placeholders.values())timing.stop();
    placeholders.clear();
  },{once:true});
  return (button:HTMLElement)=>{
    const image=button.querySelector<HTMLImageElement>('img');
    if(!image||signal.aborted)return;
    const gridThumbnail=button.matches('.lab-gallery button');
    const scene=button.matches('.lab-art-image');
    let timing=placeholders.get(button);
    if(!image.getAttribute('src')){
      if(gridThumbnail&&image.dataset.gallerySrc&&!timing)placeholders.set(button,trackBrowseSkeleton(button));
      return;
    }
    const src=image.src;
    if(watched.get(image)?.src===src)return;
    watched.get(image)?.cleanup();
    placeholders.delete(button);
    image.hidden=false;
    if(gridThumbnail)button.removeAttribute('data-gallery-thumbnail-failed');
    const finish=()=>{
      if(signal.aborted||image.src!==src||!image.naturalWidth)return;
      const reveal=()=>{
        if(signal.aborted||image.src!==src||watched.get(image)?.cleanup!==cleanup)return;
        button.classList.remove('detail-image-skeleton');image.style.removeProperty('opacity');
        cleanup();watched.delete(image);
        if(scene)revealLoadedArtwork(image,signal);
        else ready(image);
      };
      // Keep the frame covered until the browser has pixels ready to paint.
      if(scene){void image.decode().then(reveal,reveal);return;}
      const wait=timing?.settle(signal);
      if(wait)void wait.then(reveal);else reveal();
    };
    if(image.complete&&image.naturalWidth&&!timing?.painted){
      timing?.stop();
      button.classList.remove('detail-image-skeleton');image.style.removeProperty('opacity');
      watched.delete(image);return;
    }
    button.classList.add('detail-image-skeleton');image.style.opacity='0';
    const fail=()=>{
      if(signal.aborted||image.src!==src)return;
      const clear=()=>{
        if(signal.aborted||image.src!==src||watched.get(image)?.src!==src)return;
        if(gridThumbnail){image.hidden=true;button.setAttribute('data-gallery-thumbnail-failed','');}
        button.classList.remove('detail-image-skeleton');image.style.removeProperty('opacity');
        watched.get(image)?.cleanup();watched.delete(image);
      };
      const wait=timing?.settle(signal);
      if(wait)void wait.then(clear);else clear();
    };
    if(gridThumbnail)timing??=trackBrowseSkeleton(button);
    const cleanup=()=>{
      timing?.stop();image.removeEventListener('load',finish);image.removeEventListener('error',fail);
      signal.removeEventListener('abort',cleanup);
    };
    watched.set(image,{src,cleanup});
    signal.addEventListener('abort',cleanup,{once:true});
    image.addEventListener('load',finish,{signal,once:true});
    image.addEventListener('error',fail,{signal,once:true});
    if(image.complete&&image.naturalWidth)finish();
    else if(image.complete)fail();
  };
}

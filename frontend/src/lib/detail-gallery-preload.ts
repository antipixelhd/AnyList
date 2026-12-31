/** Admit the selected image before bulk downloads compete for its bandwidth.
 * Once ready, preload the gallery nearest-first up to `maxDistance` swipe
 * neighbors (unbounded by default on desktop; `1` on mobile / constrained
 * networks so next/prev swipes stay instant without downloading 20+ unviewed
 * full-resolution images). */
export function preloadDetailGallery(
  index:number,
  count:number,
  prepare:(index:number)=>Promise<unknown>|undefined,
  valid:()=>boolean,
  maxDistance=Infinity,
) {
  const selected=prepare(index);
  const remaining=()=>{
    if(!valid()||maxDistance<=0)return;
    const started=new Set([index]);
    for(let distance=1;distance<=maxDistance&&started.size<count;distance++){
      for(const next of [(index+distance)%count,(index-distance+count)%count]){
        if(started.has(next))continue;
        started.add(next);prepare(next);
      }
    }
  };
  return Promise.resolve(selected).then(remaining,remaining);
}

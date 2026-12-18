export const effects = {
  crossfade: 'Crossfade', through: 'Fade through', up: 'Fade up', scale: 'Scale fade',
  blur: 'Blur fade', axis: 'Shared axis', stagger: 'Stagger', clip: 'Clip reveal', spring: 'Spring',
};
export const curves = {
  standard: {label:'Decelerate', value:'cubic-bezier(0,0,.2,1)'},
  smooth: {label:'Ease in-out', value:'cubic-bezier(.4,0,.2,1)'},
  cubic: {label:'Ease out cubic', value:'cubic-bezier(.33,1,.68,1)'},
  expo: {label:'Ease out expo', value:'cubic-bezier(.16,1,.3,1)'},
};

export function initProfileMotion(root: HTMLElement) {
  const life = new AbortController();
  const options = {signal:life.signal};
  const tabs = [...root.querySelectorAll<HTMLButtonElement>('[role=tab]')];
  const panels = [...root.querySelectorAll<HTMLElement>('[role=tabpanel]')];
  const controls = [...root.querySelectorAll('select')];
  const [effect, curve, duration] = controls;
  const replay = root.querySelector<HTMLButtonElement>('[data-replay]')!;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const override = root.querySelector<HTMLInputElement>('input')!;
  const params = new URLSearchParams(location.search);
  for (const control of controls) {
    const value = params.get(control.name);
    if (value && [...control.options].some(option => option.value === value)) control.value = value;
  }
  const index = (name:string, fallback:number) => {
    const value = Number(params.get(name) ?? fallback);
    return tabs[value] ? value : fallback;
  };
  let current = index('tab', 0);
  let previous = index('from', 2);
  if (previous === current) previous = current === 0 ? 2 : 0;
  let running: Animation[] = [];
  let timer: number | undefined;

  function display(index:number) {
    tabs.forEach((tab,i) => {
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
      panels[i].hidden = panels[i].inert = i !== index;
    });
  }
  function stop() {
    clearTimeout(timer);
    running.forEach(animation => animation.cancel());
    running = [];
    display(current);
  }
  function motionPreference() {
    stop();
    override.parentElement!.hidden = !reduced.matches;
    replay.disabled = reduced.matches && !override.checked;
  }
  function save() {
    const url = new URL(location.href);
    for (const control of controls) url.searchParams.set(control.name, control.value);
    url.searchParams.set('tab', String(current));
    url.searchParams.set('from', String(previous));
    history.replaceState(history.state, '', url);
  }

  function play() {
    stop();
    if (replay.disabled) return;
    const incoming = panels[current], outgoing = panels[previous];
    const direction = current > previous ? 1 : -1;
    const easing = curves[curve.value as keyof typeof curves].value;
    const ms = Number(duration.value);
    function animate(target:Element, frames:Keyframe[], start=0, end=1) {
      if (target === outgoing) outgoing.hidden = false;
      running.push(target.animate(frames, {duration:ms*(end-start), delay:ms*start, easing, fill:'both'}));
    }
    const fade = (start:Keyframe) => animate(incoming, [{opacity:.48,...start},{opacity:1,transform:'none',filter:'none'}]);
    switch (effect.value) {
      case 'crossfade':
        animate(outgoing, [{opacity:1},{opacity:0}]);
        animate(incoming, [{opacity:0},{opacity:1}]);
        break;
      case 'through':
        animate(outgoing, [{opacity:1},{opacity:0}],0,.35);
        animate(incoming, [{opacity:0},{opacity:1}],.35);
        break;
      case 'up': fade({transform:'translateY(7px)'}); break;
      case 'scale': fade({transform:'scale(.982)'}); break;
      case 'blur': fade({filter:'blur(3px)'}); break;
      case 'axis':
        animate(outgoing, [{opacity:1},{opacity:0,transform:`translateX(${-12*direction}px)`}]);
        animate(incoming, [{opacity:0,transform:`translateX(${12*direction}px)`},{opacity:1,transform:'none'}]);
        break;
      case 'stagger': {
        const items = incoming.querySelectorAll('.motion-block, .motion-posters figure, .motion-list > div');
        [...items].filter(item=>!item.classList.contains('motion-list')).forEach((item,i)=>{
          animate(item,[{opacity:.3,transform:'translateY(6px)'},{opacity:1,transform:'none'}],i*.06,.7+i*.06);
        });
        break;
      }
      case 'clip':
        animate(outgoing, [{opacity:1},{opacity:0}]);
        animate(incoming, [{clipPath:direction>0?'inset(0 0 0 100%)':'inset(0 100% 0 0)'},{clipPath:'inset(0)'}]);
        break;
      case 'spring':
        animate(incoming, [
          {opacity:.55,transform:'translateY(9px)'},
          {opacity:1,transform:'translateY(-1.6px)',offset:.58},
          {transform:'translateY(.45px)',offset:.83},
          {transform:'none'},
        ]);
    }
    const batch = running;
    void Promise.all(batch.map(animation=>animation.finished)).then(()=>{
      if (running === batch) stop();
    },()=>{}); // A later selection cancelled this preview.
  }
  function repeat() {
    stop();
    save();
    if (replay.disabled) return;
    display(previous);
    timer = window.setTimeout(play, 280);
  }
  tabs.forEach((tab,i)=>{
    tab.addEventListener('click',()=>{
      if (i===current) { stop(); return; }
      previous = current;
      current = i;
      save();
      play();
    },options);
    tab.addEventListener('keydown',event=>{
      const next = {ArrowRight:(i+1)%tabs.length,ArrowLeft:(i+tabs.length-1)%tabs.length,Home:0,End:tabs.length-1};
      if (!Object.hasOwn(next,event.key)) return;
      event.preventDefault();
      const target = tabs[next[event.key as keyof typeof next]];
      target.focus();
      target.click();
    },options);
  });
  controls.forEach(control=>control.addEventListener('change',repeat,options));
  replay.addEventListener('click',repeat,options);
  override.addEventListener('change',motionPreference,options);
  reduced.addEventListener('change',motionPreference,options);
  motionPreference();
  return ()=>{life.abort();stop();};
}

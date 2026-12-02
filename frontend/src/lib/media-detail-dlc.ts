import {gameCategoryName} from './game-category-store.ts';
import {editorStore,type EditorTitle} from './editor-store';
import {mountDetailsMotion} from './content-motion';
import {responsiveArtwork} from './responsive-artwork';
import {formatDate} from './date-time';
import {scoreLabel} from './tracker';
import {LOADING_REVEAL_WAIT_MS} from './loading-reveal';

export type GameDlcPage={results:EditorTitle[];offset:number;limit:number;has_more:boolean;total?:number;coverage?:string};

export function mountDetailDlc(root:HTMLElement,id:number,signal:AbortSignal,initial?:GameDlcPage,deferArtwork?:(image:HTMLImageElement)=>void){
  const host=root.querySelector<HTMLElement>('[data-game-dlc]');
  if(!host)return ()=>{};
  const tab=root.querySelector<HTMLButtonElement>('[data-detail-tab="dlc"]');
  root.addEventListener('anylist:game-primary',event=>{
    const data=(event as CustomEvent).detail;
    if(signal.aborted||data.id!==id||data.has_game_children!==true||!tab||!tab.hidden)return;
    if(!offset){started=false;hasMore=true;}
    tab.dataset.dlcRevealed='true';tab.hidden=false;tab.disabled=false;
    if(new URLSearchParams(location.search).get('tab')==='dlc'&&tab.getAttribute('aria-selected')!=='true')tab.click();
  },{signal});
  const rows=host.querySelector<HTMLElement>('[data-game-dlc-rows]')!;
  const status=host.querySelector<HTMLElement>('[data-game-dlc-status]')!;
  const more=host.querySelector<HTMLButtonElement>('[data-game-dlc-more]')!;
  const limit=initial?.limit||24;
  let offset=initial?.results.length||0,busy=false,started=!!initial,hasMore=initial?.has_more??true;
  const cards=new Map<number,{title:EditorTitle;button:HTMLButtonElement;score:HTMLElement}>();
  const paint=(title:EditorTitle)=>{
    const card=cards.get(title.id!);if(!card)return;
    card.title=title;
    const state=title.entry||(title.game_class==='expansion'?null:title.game_state);
    const adding=title.game_class==='expansion'&&!state;
    card.button.textContent=adding?'Add to list':state?.status?gameCategoryName(state.status)||'Edit':'Edit';
    card.button.setAttribute('aria-label',`${adding?'Add to list:':'Edit'} ${title.title}`);
    card.score.hidden=state?.score==null;
    card.score.textContent=scoreLabel(state?.score??null);
  };
  const bind=(raw:EditorTitle,card:HTMLElement)=>{
    const title={...raw,entry:raw.entry??null,game_state:raw.game_state};
    const score=card.querySelector<HTMLElement>('.game-dlc-score')!;
    const button=card.querySelector<HTMLButtonElement>('[data-dlc-editor]')!;
    button.addEventListener('click',()=>{
      const current=cards.get(title.id!)!.title;
      document.dispatchEvent(new CustomEvent('anylist:open-editor',{detail:{subject:current.subject,opener:button,title:current}}));
    },{signal});
    cards.set(title.id!,{title,button,score});
    mountDetailsMotion(card.querySelector('details')!,signal);
    return title;
  };
  for(const title of initial?.results||[]){
    const card=rows.querySelector<HTMLElement>(`[data-dlc-card="${title.id}"]`);
    if(card)paint(bind(title,card));
  }
  const append=(title:EditorTitle)=>{
    if(cards.has(title.id!))return;
    const card=host.querySelector<HTMLTemplateElement>('[data-game-dlc-card]')!.content.firstElementChild!.cloneNode(true) as HTMLElement;
    const art=responsiveArtwork(title.poster,{size:'w185',sizes:'64px',route:'direct'});
    const image=card.querySelector('img')!,date=card.querySelector<HTMLElement>('[data-dlc-date]')!;
    const expansion=title.game_class==='expansion',link=card.querySelector<HTMLAnchorElement>('[data-dlc-link]')!;
    card.dataset.dlcCard=String(title.id);
    card.querySelector('h3')!.textContent=title.title;
    card.querySelector('[data-dlc-kind]')!.textContent=expansion?'Expansion':'DLC';
    const formatted=title.release_date?formatDate(title.release_date):'';
    date.hidden=!formatted;date.textContent=formatted?` · ${formatted}`:'';
    card.querySelector('[data-dlc-overview]')!.textContent=title.overview||'No synopsis available yet.';
    link.hidden=!expansion;if(expansion)link.href=`/games/${title.id}`;
    rows.append(card);paint(editorStore.seed(bind(title,card)));
    if(art){
      image.hidden=false;image.dataset.deferredSrc=art.src;
      if(art.srcset)image.dataset.deferredSrcset=art.srcset;
      if(art.sizes)image.dataset.deferredSizes=art.sizes;
      deferArtwork?.(image);
    }
  };
  const load=async()=>{
    if(busy||!hasMore||signal.aborted)return;
    const focusedAtStart=document.activeElement;
    started=true;busy=true;more.disabled=true;status.hidden=true;
    const loading=offset?undefined:setTimeout(()=>{if(!signal.aborted){status.hidden=false;status.textContent='Loading DLC…';}},LOADING_REVEAL_WAIT_MS);
    try{
      const response=await fetch(`/api/proxy/tracking/games/works/${id}/children?offset=${offset}&limit=${limit}`,{signal,cache:'no-store'});
      if(!response.ok)throw new Error('DLC is temporarily unavailable.');
      const data=await response.json();if(signal.aborted)return;
      data.results.forEach(append);offset+=data.results.length;hasMore=data.has_more;
      const empty=data.total===0&&data.coverage==='complete';
      const tab=root.querySelector<HTMLButtonElement>('[data-detail-tab="dlc"]');
      if(tab&&empty){
        const focused=document.activeElement===tab||host.contains(document.activeElement)||
          document.activeElement===document.body&&host.contains(focusedAtStart);
        if(tab.getAttribute('aria-selected')==='true')root.querySelector<HTMLButtonElement>('[data-detail-tab="overview"]')?.click();
        tab.hidden=true;tab.disabled=true;tab.tabIndex=-1;
        if(focused)root.querySelector<HTMLButtonElement>('[data-detail-tab="overview"]')?.focus({preventScroll:true});
      }
      status.textContent=data.total?'':empty?'No playable DLC is available.':'DLC metadata has not been verified yet.';status.hidden=data.total>0;
      more.textContent='Show more';more.hidden=!hasMore;
    }catch(cause){if(!signal.aborted){status.hidden=false;status.textContent=(cause as Error).message;more.hidden=false;more.textContent='Retry';}}
    finally{clearTimeout(loading);busy=false;more.disabled=false;}
  };
  more.addEventListener('click',()=>void load(),{signal});
  document.addEventListener('anylist:editor-state',event=>{
    const title=(event as CustomEvent<EditorTitle>).detail;if(title.type==='game')paint(title);
  },{signal});
  document.addEventListener('anylist:game-categories',()=>cards.forEach(card=>paint(card.title)),{signal});
  let boundPrepared=false;
  return ()=>{
    if(!boundPrepared){
      boundPrepared=true;
      cards.forEach(card=>paint(editorStore.seed(card.title)));
    }
    if(!started)void load();
  };
}

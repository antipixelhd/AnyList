import {applyResponsiveArtwork} from './responsive-artwork';
import {detailBackground,type DetailLoadState} from './detail-background';
import {reveal} from './ui-motion';

export type GameEdition = {id:number;title:string;year:number;poster?:string|null};
type GameEditions = {editions:GameEdition[];status:DetailLoadState};

export function gameEditionRows(data:GameEditions|undefined,id:number) {
  return (data?.editions||[]).filter(row=>Number.isSafeInteger(row.id)&&row.id>0&&row.id!==id&&typeof row.title==='string'&&Number.isInteger(row.year));
}

/** Optional edition evidence starts after primary content and never owns tracking state. */
export function mountGameEditions(root:HTMLElement,id:number,signal:AbortSignal,primaryPending=false,initial?:GameEditions){
  const card=root.querySelector<HTMLElement>('[data-game-editions]');if(!card)return;
  if(initial?.status.state==='ready'){
    card.querySelectorAll<HTMLImageElement>('[data-game-edition-links] img[src]').forEach(poster=>{
      if(poster.complete&&!poster.naturalWidth)poster.hidden=true;
      else poster.addEventListener('error',()=>{poster.hidden=true;},{once:true,signal});
    });
    return;
  }
  const heading=card.querySelector<HTMLElement>('[data-game-editions-heading]')!;
  const links=card.querySelector<HTMLElement>('[data-game-edition-links]')!;
  const template=card.querySelector<HTMLTemplateElement>('[data-game-edition-template]')!;
  const relations=root.querySelector<HTMLElement>('[data-detail-related]');
  const apply=(data:GameEditions)=>{
    const entering=card.hidden;
    const rows=gameEditionRows(data,id);
    heading.textContent=rows.length>1?'New versions available':'New version available';
    links.replaceChildren(...rows.map(row=>{
      const link=template.content.firstElementChild!.cloneNode(true) as HTMLAnchorElement;
      link.href=`/games/${row.id}`;
      const poster=link.querySelector<HTMLImageElement>('[data-game-edition-poster]')!;
      if(typeof row.poster==='string'&&row.poster){
        applyResponsiveArtwork(poster,row.poster,{size:'w185',sizes:'56px',route:'direct',compactIgdbCover:true});
        poster.hidden=false;
        poster.addEventListener('error',()=>{poster.hidden=true;},{once:true,signal});
      }
      link.querySelector('[data-game-edition-title]')!.textContent=row.title;
      link.querySelector('[data-game-edition-year]')!.textContent=String(row.year);
      return link;
    }));
    card.hidden=!rows.length;if(entering&&rows.length)reveal(card);
    if(relations){
      const editionIds=new Set(rows.map(row=>String(row.id)));
      const cards=[...relations.querySelectorAll<HTMLElement>('[data-game-relation-ids]')];
      for(const relation of cards){
        relation.hidden=relation.dataset.gameRelationIds!.split(' ').some(id=>editionIds.has(id));
      }
      relations.hidden=cards.every(relation=>relation.hidden);
    }
    return data.status;
  };
  const resource=detailBackground<GameEditions>(`/api/proxy/tracking/games/works/${id}/editions`,signal,apply,()=>{});
  let idle:number|undefined,timer:ReturnType<typeof setTimeout>|undefined;
  const start=()=>{
    if(signal.aborted)return;
    if('requestIdleCallback' in window)idle=window.requestIdleCallback(()=>resource.start(),{timeout:2000});
    else timer=setTimeout(()=>resource.start(),250);
  };
  if(primaryPending)root.addEventListener('anylist:game-primary',start,{once:true,signal});else start();
  signal.addEventListener('abort',()=>{if(idle!==undefined)window.cancelIdleCallback(idle);clearTimeout(timer);},{once:true});
}

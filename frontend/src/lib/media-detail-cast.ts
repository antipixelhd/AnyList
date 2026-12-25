import {publishScreenPrimary} from './screen-primary';
import { createContentTransition } from './content-motion';
import { detailCastPresentation, detailCredits, detailCreators, detailCreditEpisodes, detailCreditText, detailCreditDescription, gameCrewPreview, gameStudioPreview, gamePreviewCreditTitle, type DetailPerson, type DetailMedia } from './media-detail-data';
import { responsiveArtwork } from './responsive-artwork';
import { type DetailLoadState } from './detail-background';
import { detailPeopleLoading, gameCreditsReady, waitForDetailPortraits } from './detail-people-loading';
import {createProgressiveCredits} from './progressive-credits';
import {visibleArtwork} from './visible-artwork';
import {gameCastData,keepCachedGameCredits,type GameCastData} from './game-cast-data';
import {gameCastLanguages,gameCastLanguage,gameCastRows} from './game-credit-language';
import {mountGamePersonImages} from './game-person-images';
import {createLoadingReveal, LOADING_REVEAL_WAIT_MS, scheduleArtworkPulse} from './loading-reveal';

export function mountDetailCast(root: HTMLElement, signal: AbortSignal, info:any = {}) {
  const whenVisible=visibleArtwork(signal);
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const animations = new Set<Animation>();
  const stop = () => { animations.forEach(animation => animation.cancel()); animations.clear(); };
  reduced.addEventListener('change',stop,{signal});
  signal.addEventListener('abort',stop,{once:true});
  const containers = [...root.querySelectorAll<HTMLElement>('[data-cast-content]')];
  const castReveals = new WeakMap<HTMLElement, ReturnType<typeof createLoadingReveal>>();
  const markCastLoading = (container: HTMLElement) => {
    const reveal = castReveals.get(container) ?? createLoadingReveal();
    reveal.begin();
    castReveals.set(container, reveal);
  };
  for (const container of containers) {
    const grid = container.querySelector<HTMLElement>('[data-credit-visible]') ?? container;
    if (grid.querySelector('.detail-person-skeleton')) markCastLoading(grid);
  }
  const transitions = new Map(containers.map(container=>[container,createContentTransition(container,signal)]));
  const signatures = new WeakMap<HTMLElement,string>();
  const pending = new WeakMap<HTMLElement,()=>void>();
  const gameSeed=root.querySelector('[data-game-cast-data]');
  const seed=gameSeed?JSON.parse(gameSeed.textContent!):undefined;
  const gamePage=root.dataset.mediaKind==='game';
  const screenPage=['movie','series'].includes(root.dataset.mediaKind||'');
  let gameCast:GameCastData|undefined=seed;
  let mode: 'actors' | 'characters' = 'actors';
  let language='all';
  const backgroundAvailable=!!(info.backgroundAvailable||info.gameCredits);
  let metadataPending=backgroundAvailable&&info.characterStatus?.state!=='ready',error='';
  const statuses=[...root.querySelectorAll<HTMLElement>('[data-detail-people-status]')];
  const status=()=>statuses.forEach(node=>{
    node.hidden=!error;
    node.replaceChildren(document.createTextNode(error));
    if(error){const button=document.createElement('button');button.type='button';button.className='lab-text-button';button.textContent='Retry';button.dataset.detailPeopleRetry='';node.append(' ',button);}
  });
  const warmed=new Set<string>();
  const warm=()=>{
    if(gamePage)return;
    if(mode!=='actors'||signal.aborted)return;
    root.querySelectorAll<HTMLElement>('[data-credit-preview] [data-cast-person]').forEach(card=>{
      const person=JSON.parse(card.dataset.castPerson!) as DetailPerson;
      const art=responsiveArtwork(person.character_image,{size:'w185',sizes:'57px',route:'auto'});
      if(!art||warmed.has(art.src))return;
      warmed.add(art.src);
      const image=new Image();image.fetchPriority='low';image.onerror=()=>warmed.delete(art.src);
      if(art.srcset)image.srcset=art.srcset;if(art.sizes)image.sizes=art.sizes;image.src=art.src;
    });
  };

  function artwork(card: HTMLElement, urls: string[], waiting=false, character=false) {
    const holder=card.querySelector<HTMLElement>('.media-person-art')!;
    const placeholder=holder.querySelector<HTMLElement>('.lab-person-initials')!;
    const signature=JSON.stringify([urls,waiting,character]);
    if(signatures.get(card)===signature)return;
    signatures.set(card,signature);
    pending.get(holder)?.();
    holder.querySelectorAll('[data-cast-image-pending]').forEach(image=>image.remove());
    let current=holder.querySelector<HTMLImageElement>('img');
    const decodePortrait=gamePage||screenPage&&!!card.closest('[data-credit-section]');
    if(current)current.onerror=null;
    if(waiting){holder.dataset.castLoading='';if(current)current.hidden=true;placeholder.hidden=true;return;}
    let index=0;
    const active=()=>!signal.aborted&&signatures.get(card)===signature;
    const next=()=>{
      if(!active())return;
      const art=responsiveArtwork(urls[index++],{size:'w185',sizes:'57px',route:'auto'});
      if(!art){current?.remove();current=null;placeholder.hidden=false;delete holder.dataset.castLoading;return;}
      if((current?.getAttribute('src')===art.src||current?.dataset.deferredSrc===art.src)&&(!current.complete||current.naturalWidth>0||!!current.dataset.deferredSrc)) {
        current.onerror=next;current.hidden=false;placeholder.hidden=true;delete holder.dataset.castLoading;return;
      }
      if(character||(decodePortrait&&!current)){holder.dataset.castLoading='';if(current)current.hidden=true;placeholder.hidden=true;}
      const primary=!!card.closest('[data-credit-preview]')&&!character;
      const candidate=document.createElement('img');candidate.alt='';candidate.loading=primary?'eager':'lazy';candidate.fetchPriority=primary?'auto':'low';candidate.dataset.castImagePending='';candidate.style.opacity='0';
      let requestedAt=0;
      let finishPulse: ReturnType<typeof scheduleArtworkPulse>|undefined;
      const cleanup=()=>{candidate.onload=null;candidate.onerror=null;signal.removeEventListener('abort',cancel);if(pending.get(holder)===cancel)pending.delete(holder);};
      const cancel=()=>{cleanup();finishPulse?.();candidate.remove();};
      pending.set(holder,cancel);signal.addEventListener('abort',cancel,{once:true});
      const failed=()=>{cancel();next();};
      candidate.onerror=failed;
      candidate.onload=async()=>{
        if(decodePortrait){
          try{await candidate.decode();}catch{if(active()&&candidate.isConnected)failed();return;}
        }
        cleanup();
        if(!active()||!card.isConnected){finishPulse?.();candidate.remove();return;}
        current?.remove();current=candidate;placeholder.hidden=true;delete holder.dataset.castLoading;delete candidate.dataset.castImagePending;candidate.style.removeProperty('opacity');
        finishPulse?.(true);
        if(!reduced.matches&&(!decodePortrait||performance.now()-requestedAt>=LOADING_REVEAL_WAIT_MS)){const animation=candidate.animate([{opacity:0},{opacity:1}],{duration:240,easing:'ease-out'});animations.add(animation);void animation.finished.catch(()=>{}).then(()=>animations.delete(animation));}
      };
      holder.prepend(candidate);
      whenVisible(candidate,()=>{
        if(!active())return;
        requestedAt=performance.now();
        if(decodePortrait&&holder.hasAttribute('data-cast-loading'))finishPulse=scheduleArtworkPulse(holder,signal);
        if(art.srcset)candidate.srcset=art.srcset;if(art.sizes)candidate.sizes=art.sizes;candidate.src=art.src;
      });
    };
    next();
  }
  const paint=(container: HTMLElement, selected: typeof mode)=>{
    if(gamePage)return;
    container.querySelectorAll<HTMLElement>('[data-cast-person]').forEach(card=>{
      const person=JSON.parse(card.dataset.castPerson!) as DetailPerson;
      const view=detailCastPresentation(person,selected);
      card.querySelector<HTMLElement>('[data-cast-primary]')!.textContent=view.primary;
      const secondary=card.querySelector<HTMLElement>('[data-cast-secondary]')!;
      secondary.textContent=view.secondary;secondary.hidden=!view.secondary;
      const hasCharacter=!!(person.character_image||person.character_images?.length);
      artwork(card,view.images,selected==='characters'&&metadataPending&&!hasCharacter,selected==='characters'&&hasCharacter);
    });
  };
  const paintCreditPortrait=(card: HTMLElement)=>{
    const url=card.dataset.creditPortrait||(gamePage&&card.dataset.castPerson?JSON.parse(card.dataset.castPerson).image:null);
    artwork(card,url?[url]:[]);
  };
  if(gamePage)root.querySelectorAll<HTMLElement>('[data-credit-portrait],[data-cast-person]').forEach(paintCreditPortrait);
  if(gameSeed||info.gameCredits)mountGamePersonImages(root,signal);
  root.querySelectorAll<HTMLButtonElement>('[data-cast-mode]').forEach(control=>control.setAttribute('aria-pressed',String(control.dataset.castMode===mode)));
  containers.forEach(container=>paint(container,mode));
  status();

  const fill=(container:HTMLElement,people:DetailPerson[],loading=false)=>{
    if(!people.length&&loading){
      if(!container.querySelector('.detail-person-skeleton')){
        const skeleton=root.querySelector<HTMLTemplateElement>('[data-detail-person-skeleton]');
        if(skeleton)container.replaceChildren(...Array.from({length:8},()=>skeleton.content.cloneNode(true)));
      }
      if (container.querySelector('.detail-person-skeleton')) markCastLoading(container);
      return;
    }
    const old=new Map([...container.querySelectorAll<HTMLElement>('[data-person-id]')].map(card=>[card.dataset.cardKey||`${card.dataset.personKind}:${card.dataset.personId}`,card]));
    const template=root.querySelector<HTMLTemplateElement>('[data-detail-person-template]')!;
    const gamePreview=gamePage&&!!container.closest('[data-game-preview-group]');
    const cards=people.map(person=>{
      const key=person.card_key||`${person.kind}:${person.id}`;
      const card=old.get(key)||template.content.firstElementChild!.cloneNode(true) as HTMLElement;
      card.dataset.cardKey=key;
      card.dataset.personId=String(person.id);card.dataset.personKind=person.kind;
      if(person.url)card.setAttribute('href',person.url);else card.removeAttribute('href');
      if(person.kind==='actor')card.dataset.castPerson=JSON.stringify(person);else delete card.dataset.castPerson;
      if(screenPage&&person.kind!=='actor')card.dataset.creditPortrait=person.image||'';
      card.querySelector<HTMLElement>('h3')!.textContent=person.name;
      const subtitle=card.querySelector<HTMLElement>('p')!;
      subtitle.textContent=detailCreditText(person);
      if(gamePreview)card.title=gamePreviewCreditTitle(person);
      if(!gamePreview&&(person.jobs?.length||person.credit_performances?.length))subtitle.title=detailCreditDescription(person);else subtitle.removeAttribute('title');
      const episodes=detailCreditEpisodes(person);
      let count=card.querySelector<HTMLElement>('[data-credit-episodes]');
      if(episodes){
        if(!count){count=document.createElement('span');count.className='media-credit-episodes';count.dataset.creditEpisodes='';card.querySelector('h3')!.parentElement!.append(count);}
        count.textContent=episodes;
      }else count?.remove();
      if((gamePage||!screenPage&&person.kind!=='actor')&&card.querySelector('.media-person-art'))artwork(card,[person.image].filter((url):url is string=>!!url));
      return card;
    });
    // Reuse portraits and cards already on screen instead of reloading them.
    cards.forEach((card,index)=>{if(container.children[index]!==card)container.insertBefore(card,container.children[index]||null);});
    [...container.children].filter(card=>!cards.includes(card as HTMLElement)).forEach(card=>card.remove());
    if(screenPage&&container.closest('[data-credit-section]'))cards.filter(card=>!card.hasAttribute('data-cast-person')).forEach(paintCreditPortrait);
    const reveal = castReveals.get(container);
    if (cards.length) reveal?.finish(container, signal);
    castReveals.delete(container);
  };
  const deferred=new WeakMap<HTMLElement,ReturnType<typeof createProgressiveCredits<DetailPerson>>>();
  root.querySelectorAll<HTMLElement>('[data-credit-section]').forEach(section=>{
    if(screenPage)section.querySelectorAll<HTMLElement>('[data-credit-portrait]').forEach(paintCreditPortrait);
    const data=section.querySelector('[data-credit-deferred]');
    const list=createProgressiveCredits<DetailPerson>(section.querySelector<HTMLElement>('[data-credit-rest]')!,signal,people=>{
      fill(section.querySelector<HTMLElement>('[data-credit-rest]')!,people);
      if(section.matches('[data-credit-section=cast]'))paint(section,mode);
    });
    deferred.set(section,list);list.replace(gameCast&&section.dataset.creditSection==='cast'?gameCast.actors.slice(Number(section.dataset.creditLimit||8)):JSON.parse(data?.textContent||'[]'));data?.remove();
    const toggle=section.querySelector('[data-credit-toggle]');
    toggle?.addEventListener('click',()=>{
      list.toggle(toggle.getAttribute('aria-expanded')!=='true');
    },{signal});
  });
  const syncGameControls=()=>{
    if(!gameCast)return;
    const current=gameCast;
    const options=gameCastLanguages(current.actors);
    language=gameCastLanguage(current.actors,language);
    root.querySelectorAll<HTMLElement>('[data-game-cast-languages]').forEach(wrapper=>{
      wrapper.hidden=options.length<=2;
      const select=wrapper.querySelector<HTMLSelectElement>('[data-game-cast-language]')!;
      if(JSON.stringify([...select.options].map(option=>[option.value,option.text]))!==JSON.stringify(options)){
        select.replaceChildren(...options.map(([value,text])=>new Option(text,value,false,value===language)));
      }
      if(select.value!==language){select.value=language;select.dispatchEvent(new Event('change',{bubbles:true}));}
    });
  };
  const showGameCast=()=>{
    if(!gameCast)return;
    syncGameControls();
    const rows=gameCastRows(gameCast.actors,language);
    const preview=root.querySelector<HTMLElement>('[data-credit-preview]');
    if(preview){
      const displayed=rows.slice(0,8);
      fill(preview,displayed,metadataPending);
      const group=preview.closest<HTMLElement>('[data-game-preview-group]')!;
      group.hidden=!displayed.length&&!metadataPending;
      group.querySelector<HTMLButtonElement>('[data-detail-credit-target]')!.disabled=!displayed.length;
      group.querySelector<HTMLElement>('[data-game-credit-view-all]')!.hidden=rows.length<=displayed.length;
      const overview=preview.closest<HTMLElement>('.lab-people-preview')!;
      overview.hidden=!displayed.length&&!metadataPending&&!overview.querySelector('[data-game-preview-group]:not([hidden])');
    }
    const section=root.querySelector<HTMLElement>('[data-credit-section="cast"]');
    if(section){
      const limit=Number(section.dataset.creditLimit||8);
      fill(section.querySelector<HTMLElement>('[data-credit-visible]')!,rows.slice(0,limit),metadataPending);
      deferred.get(section)?.replace(rows.slice(limit));
      section.hidden=!rows.length&&!metadataPending;
      section.querySelector<HTMLElement>('[data-credit-toggle]')!.hidden=rows.length<=limit;
    }
  };
  const transitionGameCast=()=>{
    const visible=containers.find(container=>container.getClientRects().length);
    const transition=visible&&transitions.get(visible);
    if(transition)void transition(()=>showGameCast());else showGameCast();
  };
  syncGameControls();
  root.addEventListener('change',event=>{
    const select=event.target;
    if(!gameCast||!(select instanceof HTMLSelectElement)||!select.matches('[data-game-cast-language]')||select.value===language)return;
    language=gameCastLanguage(gameCast.actors,select.value);
    transitionGameCast();
  },{signal});
  const update=(data:{people:DetailPerson[];organizations:DetailPerson[];character_status:DetailLoadState&{complete?:boolean};game_credit_status?:DetailLoadState&{complete?:boolean};credits_status?:string;primary?:Record<string,any>;primary_status?:DetailLoadState})=>{
    const pendingState=gamePage?(data.game_credit_status||data.character_status):data.character_status;
    if(!gamePage&&data.primary&&data.primary_status){
      const previous=info.screenPrimary||{};
      const primary={...previous};
      for(const [field,value] of Object.entries(data.primary))if(value!=null&&value!==''&&(!Array.isArray(value)||value.length))primary[field]=value;
      if ('series_airing' in data.primary) primary.series_airing = data.primary.series_airing;
      info.screenPrimary=primary;
      publishScreenPrimary(root,{...primary,people:data.people,organizations:data.organizations},info.id,data.primary_status,signal);
    }
    if(gameCast&&keepCachedGameCredits({...data,character_status:pendingState},gameCast,!!root.querySelector('[data-credit-section="crew"] [data-person-id],[data-credit-section="studios"] [data-person-id]'))){metadataPending=true;return pendingState;}
    metadataPending=!pendingState.error&&(pendingState.pending===true||['partial','pending','deferred'].includes(pendingState.state||''));
    const groups=detailCredits({people:data.people,organizations:data.organizations,type:info.type} as DetailMedia);
    if(!groups.cast.length&&['failed','deferred'].includes(data.credits_status||''))return {state:'deferred',pending:true,retry_after:60,error:'unavailable'};
    const creatorRow=root.querySelector<HTMLElement>('[data-detail-creators]');
    const creators=detailCreators([...data.people,...data.organizations]);
    if(creatorRow&&creators.length){
      const nodes:Node[]=[];
      creators.forEach((person,index)=>{
        if(index)nodes.push(document.createTextNode(', '));
        if(person.url){const link=document.createElement('a');link.href=person.url;link.textContent=person.name;nodes.push(link);}
        else nodes.push(document.createTextNode(person.name));
      });
      creatorRow.replaceChildren(...nodes);creatorRow.hidden=false;
    }
    if(gamePage){
      const previews={crew:groups.principal,studios:groups.studios};
      root.querySelectorAll<HTMLElement>('[data-game-preview-group]:not([data-game-preview-group="cast"])').forEach(group=>{
        const kind=group.dataset.gamePreviewGroup as keyof typeof previews;
        const people=previews[kind];
        const displayed=kind==='crew'?gameCrewPreview(people):gameStudioPreview(people);
        fill(group.querySelector<HTMLElement>('[data-game-preview-grid]')!,displayed);
        group.hidden=!displayed.length;
        group.querySelector<HTMLButtonElement>('[data-detail-credit-target]')!.disabled=!displayed.length;
        group.querySelector<HTMLElement>('[data-game-credit-view-all]')!.hidden=people.length<=displayed.length;
        if(kind==='studios')group.querySelector('[data-game-credit-label]')!.textContent=people.length===1?'Studio':'Studios';
      });
      gameCast=gameCastData(groups.cast,pendingState);
      showGameCast();
      const tab=root.querySelector<HTMLButtonElement>('[data-detail-tab="people"]');
      if(tab){
        tab.disabled=gameCast.availability==='empty'&&!data.people.length&&!data.organizations.length;
        if(tab.disabled&&tab.getAttribute('aria-selected')==='true')root.querySelector<HTMLButtonElement>('[data-detail-tab="overview"]')?.click();
      }
    }else{
      const preview=root.querySelector<HTMLElement>('[data-credit-preview]');if(preview)fill(preview,groups.preview);
    }
    const rows={cast:groups.cast,crew:groups.principal,studios:groups.studios};
    root.querySelectorAll<HTMLElement>('[data-credit-section]').forEach(section=>{
      if(gameCast&&section.dataset.creditSection==='cast')return;
      const people=rows[section.dataset.creditSection as keyof typeof rows]||[];
      const limit=Number(section.dataset.creditLimit||8);
      fill(section.querySelector<HTMLElement>('[data-credit-visible]')!,people.slice(0,limit));
      deferred.get(section)?.replace(people.slice(limit));
      section.hidden=!people.length;
      if(gamePage&&section.dataset.creditSection==='studios')section.querySelector('[data-credit-heading]')!.textContent=people.length===1?'Studio':'Studios';
      const toggle=section.querySelector<HTMLButtonElement>('[data-credit-toggle]')!;toggle.hidden=people.length<=limit;
    });
    metadataPending=!pendingState.error&&(pendingState.pending===true||['partial','pending','deferred'].includes(pendingState.state||''));
    containers.forEach(container=>paint(container,mode));
    status();return pendingState;
  };
  const background=detailPeopleLoading(info.id,signal,update,(state,message)=>{
    error=state==='retry'?(message?.includes('Sign in')||message?.includes('Access to')?message:'Couldn’t refresh cast and crew. We’ll try again shortly.'):'';
    if(state==='retry'){
      metadataPending=false;
      if(gameCast)showGameCast();
    }
    status();
  },{selected:()=>!gamePage&&mode==='characters',needed:()=>metadataPending,
    creditsReady:gamePage?gameCreditsReady(info.gamePrimaryPending,info.characterStatus):
      !info.screenPrimaryPending&&info.creditsPending===false,
    ...(gamePage?{source:{people:`/api/proxy/tracking/games/works/${info.id}/credits`}}:{}),
    primaryReady:()=>waitForDetailPortraits([...root.querySelectorAll<HTMLImageElement>('[data-credit-preview] img')],signal),warm:()=>{}});
  if(backgroundAvailable)background.start(!!info.gameCredits||!!info.screenPrimaryPending||!root.querySelector('[data-credit-preview] [data-person-id]'));
  const warmCharactersOnIntent=(event:Event)=>{
    const button=(event.target as Element|null)?.closest<HTMLButtonElement>('[data-cast-mode="characters"]');
    if(button&&!button.disabled)warm();
  };
  root.addEventListener('pointerover',warmCharactersOnIntent,{passive:true,signal});
  root.addEventListener('focusin',warmCharactersOnIntent,{signal});
  root.addEventListener('click',event=>{
    const button=(event.target as Element).closest<HTMLButtonElement>('[data-cast-mode]');
    if((event.target as Element).closest('[data-detail-people-retry]')){void background.retry();return;}
    if(gamePage||!button||button.disabled||button.dataset.castMode===mode)return;
    mode=button.dataset.castMode==='characters'?'characters':'actors';
    if(mode==='characters'&&metadataPending&&backgroundAvailable)void background.characters();
    root.querySelectorAll<HTMLButtonElement>('[data-cast-mode]').forEach(control=>control.setAttribute('aria-pressed',String(control.dataset.castMode===mode)));
    const selected=mode;
    transitions.forEach((transition,container)=>void transition(()=>paint(container,selected)));
    status();
  },{signal});
  return ()=>{if(backgroundAvailable&&screenPage&&info.creditsExtensionPending)void background.credits();};
}

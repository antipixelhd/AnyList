import {mountGameEditions} from './game-editions';
import {preparePanelStyles} from './panel-readiness';
import { editorStore, seedEditorPage, type EditorTitle } from './editor-store';
import { mountDetailsMotion } from './content-motion';
import {cancelLoadingReveals,revealReadyContent,settleNavigationContent} from './loading-reveal';
import {beginDetailTabLoading} from './detail-tab-loading';
import {setFeedbackPressed,setFeedbackText} from './state-feedback';
import { mountContributorBiography } from './contributor-biography';
import { showDialog, closeDialog, reveal } from './ui-motion';
import { mountDetailImages } from './media-detail-images';
import { mountDetailCast } from './media-detail-cast';
import {detailBackground,type DetailLoadState} from './detail-background';
import { initializeScrollMotion } from './scroll-motion';
import { showToast } from './toasts';
import {showActionFailure} from './action-failure';
import {detailWorkCaption,relationLabel} from './media-detail-data';
import {detailWorkArtwork} from './detail-artwork';
import {currentDetailSeason,detailSeasonState,optimisticSeasonProgress,type DetailSeason} from './season-detail-data';
import {observeDeferredArtwork} from './visible-artwork';
import {responsiveArtwork} from './responsive-artwork';
import {gameProgress} from './game-progress';
import {mountDetailDlc} from './media-detail-dlc';
import {mountDetailAchievements} from './media-detail-achievements';
import {mountGameTimeToBeat} from './game-time-to-beat';
import {mountGameOffers} from './game-offers';
import {mountGameRatings} from './game-ratings';
import {mountGameInfo} from './game-info';
import {mountGameMetadata} from './game-metadata';
import {localizeDateTimes} from './date-time-dom';
import {confirmEntryAction,episodeRollbackWarning} from './entry-confirmation';
import {mountSeriesSeasons} from './series-seasons';
import {mountDetailNote} from './detail-note';

let pageListeners: AbortController | undefined;
let mountedRoot: HTMLElement | null = null;

function mountMobileFacts(root: HTMLElement, signal: AbortSignal) {
  const strip = root.querySelector<HTMLElement>('.mobile-screen-facts-strip');
  const viewport = strip?.querySelector<HTMLElement>('.mobile-screen-facts');
  const track = strip?.querySelector<HTMLElement>('.mobile-screen-fact-track');
  const next = strip?.querySelector<HTMLButtonElement>('[data-mobile-facts-next]');
  if (!strip || !viewport || !track || !next) return;

  const update = () => {
    const fits = !strip.clientWidth || track.offsetWidth <= strip.clientWidth;
    if (next.hidden !== fits) next.hidden = fits;
    const atEnd = viewport.scrollLeft >= viewport.scrollWidth - viewport.clientWidth - 1;
    if (next.dataset.atEnd === String(atEnd)) return;
    next.dataset.atEnd = String(atEnd);
    next.setAttribute('aria-label', atEnd ? 'Return to the first title facts' : 'Show more title facts');
  };
  viewport.addEventListener('scroll', update, {passive:true,signal});
  next.addEventListener('click', () => {
    if (next.dataset.atEnd === 'true') {
      viewport.scrollTo({left:0});
      return;
    }
    viewport.scrollBy({left:viewport.clientWidth - 28});
  }, {signal});
  const observer = new ResizeObserver(update);
  observer.observe(strip);
  observer.observe(track);
  signal.addEventListener('abort', () => observer.disconnect(), {once:true});
  update();
}

export function mountMediaDetail() {
  const root = document.querySelector<HTMLElement>('[data-media-detail]');
  // The initial module and Astro's page-load event can both arrive for the
  // same document. Preserve deferred credits, pending reads and loaded images.
  if(root && root === mountedRoot && pageListeners && !pageListeners.signal.aborted)return;
  pageListeners?.abort();
  mountedRoot = root;
  if (!root) return;
  pageListeners = new AbortController();
  const {signal} = pageListeners;
  document.addEventListener('astro:before-swap', () => {pageListeners?.abort();mountedRoot=null;}, {signal,once:true});
  seedEditorPage();
  mountMobileFacts(root,signal);
  root.querySelectorAll('[data-mobile-screen-disclosure]').forEach(button=>button.addEventListener('click',()=>{
    button.setAttribute('aria-expanded',String(button.getAttribute('aria-expanded')!=='true'));
  },{signal}));
  root.dataset.mobileDisclosuresReady='';
  const info = JSON.parse(root.querySelector('#media-detail-data')!.textContent!);
  const deferArtwork=observeDeferredArtwork(root,signal);
  const loadDlc=mountDetailDlc(root,info.id,signal,deferArtwork);
  const loadAchievements=mountDetailAchievements(root,info.id,signal,info.gameAchievementCatalogue);
  const loadExtendedCredits=mountDetailCast(root,signal,info);
  if(root.dataset.mediaKind==='game')mountGameOffers(root,info.id,signal,info.gameOffers);
  if(root.dataset.mediaKind==='game'&&!root.hasAttribute('data-public-game')){mountGameEditions(root,info.id,signal,info.gamePrimaryPending,info.gameNewerEditions);mountGameMetadata(root,info.id,signal);mountGameTimeToBeat(root,info.id,signal,info.gameEstimateStatus);mountGameRatings(root,info.id,signal,info.gameRatingStatus);}
  if(info.backgroundAvailable&&info.scoresPending&&root.dataset.mediaKind!=='game'){
    const scoreStatus=root.querySelector<HTMLElement>('[data-detail-score-status]');
    const scores=detailBackground<Record<string,any>>(`/api/proxy/tracking/title/${info.id}/scores`,signal,data=>{
      root.querySelectorAll<HTMLElement>('[data-detail-score]').forEach(node=>{
        const field=node.dataset.detailScore!;
        if(!(field in data))return;
        const value=data[field];node.classList.remove('detail-value-skeleton');
        const mobileScore=node.closest<HTMLElement>('[data-mobile-score]');
        if(mobileScore)mobileScore.hidden=value==null||value===0;
        node.textContent=value==null||value===0?'—':field.startsWith('rt_')?`${Math.round(value)}%`:String(Number(value.toFixed(1)));
      });
      return data.score_status as DetailLoadState;
    },(state,error)=>{
      if(!scoreStatus)return;
      scoreStatus.hidden=state!=='retry';
      if(state==='retry'){
        scoreStatus.replaceChildren(document.createTextNode(error||'Extra ratings are temporarily unavailable. Retrying automatically.'));
        const button=document.createElement('button');button.type='button';button.className='lab-text-button';button.textContent='Retry';button.addEventListener('click',()=>void scores.retry(),{signal});scoreStatus.append(' ',button);
      }
    });
    scores.start();
  }
  if(info.relatedPending){
    const icons=root.querySelector<HTMLTemplateElement>('[data-detail-work-icons]')!.content;
    const related=detailBackground<any>(`/api/proxy/tracking/title/${info.id}/related`,signal,data=>{
      for(const field of ['relations','similar'] as const){
        const section=root.querySelector<HTMLElement>(`[data-detail-${field==='relations'?'related':'similar'}]`)!;
        const grid=section.querySelector<HTMLElement>('[class$="-grid"]')!;
        const rows=(Array.isArray(data[field])?data[field]:[]).filter((row:any)=>field!=='similar'||row.type===info.type);
        const cards=rows.map((work:any)=>{
          const card=document.createElement('a');
          const url=new URL(work.url,location.origin);
          if(url.origin!==location.origin&&url.protocol!=='https:')return null;
          card.href=url.href;
          if(field==='relations')card.className='lab-related-card';
          if(work.poster){
            const image=document.createElement('img');image.alt='';image.loading='lazy';image.fetchPriority='low';
            const art=detailWorkArtwork(work.poster,field==='similar');
            if(art){if(art.srcset)image.srcset=art.srcset;if(art.sizes)image.sizes=art.sizes;image.src=art.src;}
            card.append(image);
          }
          else card.append(icons.firstElementChild!.cloneNode(true));
          const copy=document.createElement('div');
          if(field==='relations'){const label=document.createElement('span');label.className='lab-relation-type';label.textContent=work.label||relationLabel(work.relation,work.reverse);copy.append(label);}
          const title=document.createElement('h3');title.textContent=work.title;
          const detail=document.createElement('p');detail.textContent=detailWorkCaption(work,field==='similar');
          copy.append(title,detail);card.append(copy);
          if(field==='similar')card.append(icons.lastElementChild!.cloneNode(true));
          return card;
        }).filter((card:HTMLAnchorElement|null):card is HTMLAnchorElement=>!!card);
        grid.replaceChildren(...cards);section.hidden=!cards.length;
        if(cards.length&&section.getBoundingClientRect().top<innerHeight&&section.getBoundingClientRect().bottom>0)reveal(section);
      }
      return data.related_status;
    },(state,error)=>{
      if(state==='retry')showToast({message:error||'Related titles are temporarily unavailable. Retrying automatically.',kind:'error',key:'detail-related'});
    });
    related.start();
  }
  let title = info.type==='game'?editorStore.findSubject({kind:'game',catalogue_id:info.id}):editorStore.find(info.id);
  const synopsis = root.querySelector<HTMLElement>('[data-detail-synopsis]');
  if (synopsis&&!synopsis.querySelector('.detail-synopsis-skeleton')) mountContributorBiography(synopsis,signal);
  root.querySelectorAll<HTMLElement>('[data-credit-section]').forEach(section=>{
    const button=section.querySelector<HTMLButtonElement>('[data-credit-toggle]');
    const content=section.querySelector<HTMLElement>('[data-credit-content]');
    const rest=section.querySelector<HTMLElement>('[data-credit-rest]');
    if(!button||!content||!rest)return;
    const reduced=matchMedia('(prefers-reduced-motion: reduce)');
    let expanded=false,animation:Animation|undefined;
    const settle=()=>{animation?.cancel();animation=undefined;rest.hidden=!expanded;content.style.removeProperty('overflow');};
    button.addEventListener('click',()=>{
      const start=content.getBoundingClientRect().height;
      animation?.cancel();expanded=!expanded;
      if(!expanded&&section.getBoundingClientRect().top<0)section.scrollIntoView({block:'start',behavior:reduced.matches?'auto':'smooth'});
      button.setAttribute('aria-expanded',String(expanded));button.textContent=expanded?'Hide':'Show more';
      rest.hidden=!expanded;
      const end=content.getBoundingClientRect().height;
      if(reduced.matches||start===end){settle();return;}
      rest.hidden=false;content.style.overflow='hidden';
      const current=content.animate([{height:`${start}px`},{height:`${end}px`}],{duration:300,easing:'cubic-bezier(.2,.7,.2,1)',fill:'both'});
      animation=current;current.finished.then(()=>{if(animation===current)settle();}).catch(()=>{});
    },{signal});
    reduced.addEventListener('change',settle,{signal});signal.addEventListener('abort',settle,{once:true});
  });
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (signal.aborted) return;
    // Let the primary identity and the first content row settle as a page
    // entrance. The module observer below keeps ownership of scroll reveals.
    const entranceTargets = [
      root.querySelector<HTMLElement>('.lab-hero'),
      root.querySelector<HTMLElement>('.lab-layout'),
    ].filter((element): element is HTMLElement => !!element);
    entranceTargets.forEach((element,index) => revealReadyContent(element,signal,index ? 8 : 0));
    initializeScrollMotion(root,signal,'.lab-module','media-scroll-reveal', {
      animateInitial:false,animateVisibleArrivals:false,downwardOnly:true,once:true,
    });
  }));

  let loadDetailImages=()=>Promise.resolve();
  let loadSeasonDetails=(_refresh=false)=>Promise.resolve();
  let markSeasonsDirty=()=>Promise.resolve();
  let episodeImagesPending:Promise<void>|undefined;
  let episodeImagesLoaded=false;
  const loadEpisodeImages=()=>{
    if(info.type!=='series'||episodeImagesLoaded||episodeImagesPending||
        !root.querySelector('[data-episode-row] .lab-episode-placeholder'))return;
    episodeImagesPending=(async()=>{
      const response=await fetch(`/api/proxy/tracking/title/${info.id}/episode-images`,{signal});
      if(!response.ok)throw new Error('Episode artwork is temporarily unavailable.');
      const data=await response.json();
      if(signal.aborted)return;
      for(const [id,url] of Object.entries(data.images||{})){
        const row=root.querySelector<HTMLElement>(`[data-episode-row="${id}"]`);
        const holder=row?.querySelector<HTMLElement>('.lab-episode-placeholder');
        const art=responsiveArtwork(String(url),{size:'w300',sizes:'(max-width:650px) 55px, 125px',route:'direct'});
        if(!holder||!art)continue;
        const image=document.createElement('img');image.alt='';image.loading='lazy';image.fetchPriority='low';
        image.dataset.deferredSrc=art.src;
        if(art.srcset)image.dataset.deferredSrcset=art.srcset;
        if(art.sizes)image.dataset.deferredSizes=art.sizes;
        holder.classList.remove('lab-episode-placeholder');holder.removeAttribute('aria-hidden');holder.replaceChildren(image);
        deferArtwork(image);
      }
      episodeImagesLoaded=true;
    })().catch(error=>{if(!signal.aborted)console.debug('Episode artwork deferred.',error);}).finally(()=>{episodeImagesPending=undefined;});
  };
  let socialPending:Promise<void>|undefined;
  let socialLoaded=false;
  const socialPanel=root.querySelector<HTMLElement>('[data-detail-panel=social]');
  const selectSocialScope=(host:HTMLElement,tab:HTMLButtonElement)=>{
    host.querySelectorAll<HTMLButtonElement>('[data-social-scope]').forEach(button=>{
      const selected=button===tab;button.setAttribute('aria-selected',String(selected));button.tabIndex=selected?0:-1;
    });
    host.querySelectorAll<HTMLElement>('[data-social-panel]').forEach(panel=>{panel.hidden=panel.dataset.socialPanel!==tab.dataset.socialScope;});
  };
  root.addEventListener('click',event=>{
    const tab=(event.target as Element).closest<HTMLButtonElement>('[data-social-scope]');
    const host=tab?.closest<HTMLElement>('.media-social-activity');
    const panels=host?.querySelector<HTMLElement>('[data-social-panels]');
    if(!tab||tab.disabled||!host||!panels)return;
    selectSocialScope(host,tab);
    reveal(panels);
  },{signal});
  root.addEventListener('keydown',event=>{
    const tab=(event.target as Element).closest<HTMLButtonElement>('[data-social-scope]');
    if(!tab||!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
    const tabs=[...tab.parentElement!.querySelectorAll<HTMLButtonElement>('[data-social-scope]:not(:disabled)')];
    const next=event.key==='Home'?0:event.key==='End'?tabs.length-1:(tabs.indexOf(tab)+(event.key==='ArrowLeft'?-1:1)+tabs.length)%tabs.length;
    event.preventDefault();tabs[next].focus();tabs[next].click();
  },{signal});
  const loadSocial=()=>{
    const host=socialPanel?.querySelector<HTMLElement>('[data-detail-social]');
    if(!socialPanel||!host||socialLoaded||socialPending)return;
    const firstLoad=!host.querySelector('.media-social-grid');
    let finishLoading:ReturnType<typeof beginDetailTabLoading>;
    if(firstLoad){
      if(host.contains(document.activeElement))socialPanel.focus({preventScroll:true});
      host.replaceChildren();
      socialPanel.setAttribute('aria-busy','true');
      finishLoading=beginDetailTabLoading(socialPanel,signal);
    }
    socialPending=(async()=>{
      const response=await fetch(`/${info.type==='game'?'games':'title'}/${info.id}/social`,{signal});
      if(!response.ok)throw new Error('Unable to load social activity.');
      const html=new DOMParser().parseFromString(await response.text(),'text/html');
      const content=html.querySelector('.media-social-grid');
      if(!content)throw new Error('Unable to load social activity.');
      await preparePanelStyles(html,response.url||location.href,signal);
      const painted=await finishLoading?.();
      if(signal.aborted)return;
      const selectedScope=host.querySelector<HTMLButtonElement>('[data-social-scope][aria-selected="true"]');
      const restoreFocus=document.activeElement===selectedScope;
      host.replaceChildren(document.importNode(content,true));localizeDateTimes(host);socialLoaded=true;
      const replacement=selectedScope&&host.querySelector<HTMLButtonElement>(`[data-social-scope="${selectedScope.dataset.socialScope}"]:not(:disabled)`);
      if(replacement){
        selectSocialScope(host,replacement);
        if(restoreFocus)replacement.focus({preventScroll:true});
      }
      if(painted){
        const sections=host.querySelectorAll<HTMLElement>('[data-social-panel]:not([hidden]),.media-social-people > :not(.media-social-heading)');
        sections.forEach(section=>revealReadyContent(section,signal,0));
      }
    })().catch(async error=>{
      const painted=await finishLoading?.();
      if(signal.aborted||socialLoaded||host.querySelector('.media-social-grid'))return;
      const message=document.createElement('p');message.className='section-empty';message.textContent=error instanceof Error?error.message:'Unable to load social activity.';
      const retry=document.createElement('button');retry.type='button';retry.className='button-secondary';retry.textContent='Try again';retry.addEventListener('click',loadSocial,{signal});
      host.replaceChildren(message,retry);
      if(painted)revealReadyContent(host,signal,0);
    }).finally(()=>{
      socialPending=undefined;
      if(signal.aborted)return;
      socialPanel.removeAttribute('aria-busy');
    });
  };
  document.addEventListener('anylist:editor-committed', event => {
    const saved = (event as CustomEvent<{title:EditorTitle}>).detail.title;
    if (saved.type !== info.type || saved.id !== info.id || (!socialLoaded && !socialPending)) return;
    void (async () => {
      await socialPending;
      if (signal.aborted) return;
      socialLoaded = false;
      if (socialPanel?.hidden === false) loadSocial();
    })();
  }, {signal});
  const tabs = [...root.querySelectorAll<HTMLButtonElement>('[data-detail-tab]')];
  const panels = [...root.querySelectorAll<HTMLElement>('[data-detail-panel]')];
  const panelGroup = root.querySelector<HTMLElement>('[data-detail-panels]')!;
  let loadRequirements:(()=>void)|undefined;
  const selectTab = (id: string, animate = true) => {
    const tab = tabs.find(tab => tab.dataset.detailTab === id && !tab.disabled && !tab.hidden);
    if (!tab) return;
    if (!animate || tab.getAttribute('aria-selected') !== 'true') {
      tabs.forEach(tab => { const active = tab.dataset.detailTab === id; tab.setAttribute('aria-selected',String(active)); tab.tabIndex = active ? 0 : -1; });
      panels.forEach(panel => {
        const hidden=panel.dataset.detailPanel!==id;
        if(hidden&&!panel.hidden)cancelLoadingReveals(panel);
        panel.hidden=hidden;
      });
      if(id==='achievements')loadAchievements();
      if(animate)settleNavigationContent(panelGroup,'tab',signal,4);
    }
    const url = new URL(location.href);
    if (id === 'overview') url.searchParams.delete('tab'); else url.searchParams.set('tab',id);
    history.replaceState(history.state,'',url);
    if(id==='artwork')void loadDetailImages();
    if(id==='people')loadExtendedCredits?.();
    if(id==='seasons')void loadSeasonDetails();
    if(id==='social')loadSocial();
    if(id==='dlc')loadDlc();
    if(id==='requirements')loadRequirements?.();
  };
  selectTab(new URLSearchParams(location.search).get('tab') || 'overview',false);
  const requirementsTab=tabs.find(tab=>tab.dataset.detailTab==='requirements');
  if(requirementsTab&&info.gameInfo)loadRequirements=mountGameInfo(root,info.id,signal,info.gameInfo,available=>{
    if(requirementsTab.hidden===!available)return;
    const panel=panels.find(panel=>panel.dataset.detailPanel==='requirements');
    const focused=document.activeElement===requirementsTab||panel?.contains(document.activeElement);
    if(!available&&requirementsTab.getAttribute('aria-selected')==='true')selectTab('overview');
    requirementsTab.hidden=requirementsTab.disabled=!available;
    if(!available&&focused)tabs[0]?.focus({preventScroll:true});
    if(available&&new URLSearchParams(location.search).get('tab')==='requirements')selectTab('requirements',false);
  });
  tabs.forEach(tab => {
    tab.addEventListener('click', () => selectTab(tab.dataset.detailTab!), {signal});
    tab.addEventListener('keydown', event => {
      const enabled=tabs.filter(item=>!item.disabled&&!item.hidden),position=enabled.indexOf(tab);
      const next = event.key === 'ArrowRight' ? (position+1)%enabled.length : event.key === 'ArrowLeft' ? (position-1+enabled.length)%enabled.length : event.key === 'Home' ? 0 : event.key === 'End' ? enabled.length-1 : null;
      if (next == null) return;
      event.preventDefault(); enabled[next].focus();
      if(enabled[next].dataset.detailTab!=='requirements')selectTab(enabled[next].dataset.detailTab!);
    }, {signal});
  });
  root.querySelectorAll<HTMLElement>('[data-detail-open-tab]').forEach(control => control.addEventListener('click', event => {
    const tab=tabs.find(tab=>tab.dataset.detailTab===control.dataset.detailOpenTab && !tab.disabled && !tab.hidden);
    if(!tab)return;
    const link=control instanceof HTMLAnchorElement;
    if(link){
      if(event.defaultPrevented||event.button!==0||event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
      event.preventDefault();
    }
    selectTab(tab.dataset.detailTab!);
    const target=control.dataset.detailCreditTarget;
    const section=target&&root.querySelector<HTMLElement>(`[data-credit-section="${target}"]`);
    if(section&&!section.hidden&&section.getClientRects().length){
      const more=section.querySelector<HTMLButtonElement>('[data-credit-toggle]:not([hidden])[aria-expanded="false"]');
      more?.click();
      const heading=section.querySelector<HTMLElement>('[data-credit-heading]')!;
      heading.tabIndex=-1;
      heading.focus({preventScroll:true});
      section.scrollIntoView({block:'start'});
      return;
    }
    tab.focus({preventScroll:!link});
  }, {signal}));

  const favorite = root.querySelector<HTMLButtonElement>('[data-favorite-toggle]');
  const library = root.querySelector<HTMLButtonElement>('[data-library-toggle]');
  const syncNote = mountDetailNote(root,async notes=>{
    if (!title) throw new Error('The entry could not be loaded.');
    const saved = await editorStore.write(title,{notes},undefined,{keepalive:true});
    return saved.notes ?? '';
  },signal);
  let displayedProgress = title?.entry?.progress ?? null;
  let projectedSeasons:DetailSeason[] | null = null;
  let seasonRevision=0;
  let pendingEpisodeWrites=0, seasonWriteNeedsRefresh=false;
  const refreshAfterSeasonWrites=()=>{
    if(signal.aborted||pendingEpisodeWrites||!title||editorStore.hasPendingWrites(title))return;
    if(!seasonWriteNeedsRefresh)return;
    seasonWriteNeedsRefresh=false;
    void markSeasonsDirty();
  };
  const paint = (state: EditorTitle) => {
    title = state;
    const acknowledge = editorStore.hasPendingEntryWrites(state);
    const progress=root.querySelector<HTMLElement>('[data-game-progress]');
    if(progress&&state.type==='game'){
      const {hours,achievement}=gameProgress(state.entry);
      const show=progress.dataset.showAchievements!=='false';
      for(const [selector,value] of [['[data-game-hours]',hours],['[data-game-achievements]',show?achievement:null]]){
        const row=progress.querySelector<HTMLElement>(selector!)!;row.hidden=!value;row.querySelector('strong')!.textContent=value||'';
      }
      progress.hidden=!hours&&(!show||!achievement);
    }
    const rawCatalogue=(state as EditorTitle & {seasons?:DetailSeason[]}).seasons||[];
    const nextProgress = state.entry?.progress ?? 0;
    if (displayedProgress != null && nextProgress !== displayedProgress) {
      const summary = !acknowledge && editorStore.cachedSeries(state.id);
      if (summary && state.entry) {
        const watched = new Map(summary.seasons.flatMap(season=>season.episodes.map(episode=>[episode.id,episode.watched] as const)));
        projectedSeasons = rawCatalogue.map(season=>{
          if (!season.episodes?.length) return season;
          const episodes = season.episodes.map(episode=>({...episode,watched:watched.get(episode.id)??episode.watched}));
          return {...season,episodes,watched_count:episodes.filter(episode=>episode.released&&episode.watched).length};
        });
      } else projectedSeasons = optimisticSeasonProgress(rawCatalogue, nextProgress);
    }
    displayedProgress = nextProgress;
    const catalogue = projectedSeasons || rawCatalogue;
    if (projectedSeasons) for (const season of projectedSeasons) for (const episode of season.episodes || []) {
      const row = root.querySelector<HTMLElement>(`[data-episode-row="${episode.id}"]`);
      if (!row) continue;
      row.dataset.watched = String(episode.watched);
      const button = row.querySelector<HTMLButtonElement>('[data-watch-episode]');
      if (button) { button.setAttribute('aria-pressed', String(episode.watched)); button.setAttribute('aria-label', `Mark season ${season.season_number} episode ${episode.episode_number} ${episode.watched?'unwatched':'watched'}`); }
      const heading = row.querySelector<HTMLElement>('[data-episode-title]');
      if (heading) heading.textContent = root.dataset.spoilers === 'true' || episode.watched ? heading.dataset.episodeTitle! : `Episode ${episode.episode_number}`;
    }
    const watching=state.entry?.status==='watching';
    const current=currentDetailSeason(catalogue,watching);
    for(const season of catalogue){
      const value=detailSeasonState(season,current,watching);
      const indicator=root.querySelector<HTMLElement>(`[data-season-state="${season.season_number}"]`);
      if(!indicator)continue;
      const label=indicator.querySelector<HTMLElement>('[data-season-state-label]')!;
      if(label.textContent!==value.label){label.textContent=value.label;reveal(indicator);}
      indicator.dataset.watched=String(value.watched);
    }
    if (favorite) {
      const active = state.favorite ?? !!state.entry?.favorite;
      favorite.dataset.favorite=String(active); setFeedbackPressed(favorite,active,acknowledge,signal);
      favorite.title=active?'Remove from favorites':'Add to favorites'; favorite.setAttribute('aria-label',favorite.title);
    }
    if (library) {
      const active = !!state.editor_library?.desired;
      library.dataset.desired=String(active); setFeedbackPressed(library,active,editorStore.hasPendingWrites(state),signal);
      library.title=active?'Remove from library':'Add to library'; library.setAttribute('aria-label',library.title);
    }
    syncNote?.(state.entry?.notes ?? '');
    root.querySelectorAll<HTMLElement>('[data-season-score]').forEach(score=>score.textContent=String(state.entry?.season_scores?.[score.dataset.seasonScore!] || '—'));
    const average=root.querySelector<HTMLInputElement>('[data-season-average]');
    if(average)average.checked=state.entry?.rating_mode==='average';
    const rating = root.querySelector<HTMLElement>('[data-quick-rate-id],[data-quick-rate-game]');
    if (rating) {
      const score = state.entry?.score || null;
      rating.dataset.quickRateScore=score==null?'':String(score);
      rating.dataset.quickRateMode=state.entry?.rating_mode || 'manual';
      setFeedbackText(rating.querySelector('[data-score-label]'),score==null?'—':Number(Number(score).toFixed(1)).toString(),acknowledge,signal);
      rating.setAttribute('aria-label',`Rate ${state.title}. Current score: ${score ?? 'Unrated'}`);
    }
  };
  document.addEventListener('anylist:editor-state', event => {
    const state = (event as CustomEvent<EditorTitle>).detail;
    if (state.type===info.type&&state.id===info.id) { seasonRevision++;paint(state); refreshAfterSeasonWrites(); }
  }, {signal});
  if (title) paint(title);
  root.querySelector<HTMLButtonElement>('[data-quick-rate-game]')?.addEventListener('click',event=>{
    if(!title)return;
    const editing=title;
    if(editing.game_class==='expansion'){
      document.dispatchEvent(new CustomEvent('anylist:open-editor',{detail:{subject:editing.subject,opener:event.currentTarget,title:editing}}));return;
    }
    (window as any).anyListQuickRate?.({title:editing.title,poster:editing.poster,score:editing.entry?.score,
      ratingMode:'manual',onScore:async(score:number|null)=>{
        const saved=await editorStore.write(editing,{score});
        document.dispatchEvent(new CustomEvent('anylist:entry-saved',{detail:saved}));
      }});
  },{signal});
  favorite?.addEventListener('click',()=>{
    if (!title) return;
    const desired=!(title.favorite ?? title.entry?.favorite);
    void editorStore.write(title,{favorite:desired}).then(saved=>{
      if (title?.favorite===saved.favorite) showToast({message:desired?'Added to favorites.':'Removed from favorites.',kind:'success',key:'detail-favorite'});
    }).catch(error=>showActionFailure('favorite',title?.title,error));
  },{signal});
  library?.addEventListener('click',()=>{
    if (!title || library.disabled) return;
    const desired=!title.editor_library?.desired;
    void editorStore.writeLibrary(title,desired).then(saved=>{
      if (title?.editor_library?.desired===saved.desired) showToast({message:desired?'Added to library.':'Removed from library.',kind:'success',key:'detail-library'});
    }).catch(error=>showActionFailure('library',title?.title,error));
  },{signal});

  loadDetailImages=mountDetailImages(root,info,signal);

  let seasonControls:AbortController|undefined;
  const pageSignal=signal;
  const bindSeasonControls=()=>{
    seasonControls?.abort();
    const controller=seasonControls=new AbortController();
    const abort=()=>controller.abort();
    pageSignal.addEventListener('abort',abort,{once:true});
    controller.signal.addEventListener('abort',()=>pageSignal.removeEventListener('abort',abort),{once:true});
    const {signal}=controller;
    const seasons=root.querySelector<HTMLElement>('.seasons-section');
    seasons?.querySelectorAll<HTMLDetailsElement>('[data-season-disclosure]').forEach(details=>{
      const trigger=details.closest('[data-season-card]')?.querySelector<HTMLButtonElement>('[data-season-toggle]');
      mountDetailsMotion(details,signal,trigger?[trigger]:[]);
    });
    const paintEpisodeTitles=()=>{
      root.querySelectorAll<HTMLElement>('[data-episode-row]').forEach(row=>{
        const heading=row.querySelector<HTMLElement>('[data-episode-title]')!;
        heading.textContent=root.dataset.spoilers==='true'||row.dataset.watched==='true'?heading.dataset.episodeTitle!:`Episode ${heading.dataset.episodeNumber}`;
      });
    };
    paintEpisodeTitles();
    const spoilerControl=root.querySelector<HTMLButtonElement>('[data-episode-spoilers]');
    if(spoilerControl){
      const showing=root.dataset.spoilers==='true';
      spoilerControl.setAttribute('aria-pressed',String(showing));
      spoilerControl.querySelector('[data-episode-spoilers-label]')!.textContent=showing?'Titles shown':'Titles hidden';
    }
    root.querySelector<HTMLButtonElement>('[data-episode-spoilers]')?.addEventListener('click',event=>{
      const button=event.currentTarget as HTMLButtonElement;
      const showing=root.dataset.spoilers!=='true';root.dataset.spoilers=String(showing);
      button.setAttribute('aria-pressed',String(showing));button.querySelector('[data-episode-spoilers-label]')!.textContent=showing?'Titles shown':'Titles hidden';
      paintEpisodeTitles();
    },{signal});
    root.querySelector<HTMLInputElement>('[data-season-average]')?.addEventListener('change',async event=>{
      const input=event.currentTarget as HTMLInputElement;if(!title)return;
      input.disabled=true;
      try{await editorStore.write(title,{rating_mode:input.checked?'average':'manual'});}
      catch(error){if(!signal.aborted)showActionFailure('rating',title?.title,error);}
      finally{input.disabled=false;}
    },{signal});
    root.querySelectorAll<HTMLButtonElement>('[data-watch-episode]').forEach(button=>button.addEventListener('click',async()=>{
      if(!title)return;
      const watched=button.getAttribute('aria-pressed')!=='true';button.disabled=true;button.setAttribute('aria-busy','true');
      pendingEpisodeWrites++;
      try{
        const saved=await editorStore.queueEpisodeWrite(title,async()=>{
          if(pageSignal.aborted)return;
          const id=Number(button.dataset.watchEpisode);
          const save=(confirmed=false)=>fetch(`/api/proxy/tracking/entry/${info.id}/episode/${id}`,{signal:pageSignal,method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({watched,confirm_rollback:confirmed})});
          let response=await save();
          if(response.status===409&&!watched){
            const error=await response.clone().json().catch(()=>({}));
            if(error.detail?.code==='watch_rollback_required'){
              if(!await confirmEntryAction(episodeRollbackWarning,pageSignal)||pageSignal.aborted)return;
              response=await save(true);
            }
          }
          const result=await response.json().catch(()=>({}));
          if(!response.ok||result.id!==info.id)throw new Error(typeof result.detail==='string'?result.detail:'Unable to update this episode.');
          return result;
        });
        if(!saved||pageSignal.aborted)return;
        seasonWriteNeedsRefresh=true;
        setFeedbackPressed(button,watched,true,pageSignal);
      }catch(error){if(!pageSignal.aborted)showActionFailure('progress',title?.title,error);}
      finally{
        pendingEpisodeWrites--;
        button.disabled=false;button.removeAttribute('aria-busy');
        refreshAfterSeasonWrites();
      }
    },{signal}));
    const request=async(path:string)=>{
      const response=await fetch(`/api/proxy/tracking/${path}`,{signal,method:'POST'});
      const data=await response.json().catch(()=>({}));
      if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'Unable to refresh episode metadata.');
      return data;
    };
    root.querySelector<HTMLButtonElement>('#refresh-episodes')?.addEventListener('click',async event=>{
      const button=event.currentTarget as HTMLButtonElement;button.disabled=true;button.setAttribute('aria-busy','true');
      try{await request(`title/${info.id}/refresh-episodes`);await loadSeasonDetails(true);}
      catch(error){if(!signal.aborted)showActionFailure('progress',title?.title,error);}
      finally{button.disabled=false;button.removeAttribute('aria-busy');}
    },{signal});
    const mode=root.querySelector<HTMLDialogElement>('#season-mode');
    mode?.addEventListener('click',event=>{if(event.target===mode)void closeDialog(mode,'cancel');},{signal});
    root.querySelectorAll<HTMLButtonElement>('[data-open-season-score]').forEach(button=>button.addEventListener('click',()=>{
      if(!title)return;
      const open=(window as Window & {anyListQuickRate?:(detail:{title:string;poster?:string;score:number|null;ratingMode:'manual';onScore:(score:number|null)=>Promise<void>})=>void}).anyListQuickRate;
      if(!open){showToast('The rating picker is loading. Try again.','error');return;}
      const number=button.dataset.openSeasonScore!;
      open({title:`${title.title} · Season ${number}`,poster:title.poster||undefined,
        score:title.entry?.season_scores?.[number]||null,ratingMode:'manual',onScore:async score=>{
          if(!title||signal.aborted)return;
          button.disabled=true;
          try {
            const patch:Record<string,unknown>={season_scores:{[number]:score??0}};
            const hasSeasons=Object.values(title.entry?.season_scores||{}).some(Boolean);
            if(!hasSeasons&&title.entry?.rating_mode==='average')patch.rating_mode='average';
            if(!hasSeasons&&title.entry?.rating_mode!=='average'&&score&&mode){
              const picker=document.querySelector<HTMLDialogElement>('#quick-rating');
              if(picker?.open)await new Promise<void>(resolve=>{
                const done=()=>{picker.removeEventListener('close',done);signal.removeEventListener('abort',done);resolve();};
                picker.addEventListener('close',done,{once:true});signal.addEventListener('abort',done,{once:true});
              });
              if(signal.aborted)return;
              mode.returnValue='cancel';showDialog(mode);
              const result=await new Promise<string>(resolve=>{
                const done=()=>{mode.removeEventListener('close',done);signal.removeEventListener('abort',done);resolve(signal.aborted?'cancel':mode.returnValue);};
                mode.addEventListener('close',done,{once:true});signal.addEventListener('abort',done,{once:true});
              });
              if(!['manual','average'].includes(result)||signal.aborted)return;
              patch.rating_mode=result;
            }
            await editorStore.write(title,patch);
            if(!signal.aborted)showToast(score==null?'Season score removed.':'Season score saved.','success');
          }finally{button.disabled=false;}
        }});
    },{signal}));
  };
  bindSeasonControls();
  if(info.type==='series'&&title){
    const host=root.querySelector<HTMLElement>('[data-detail-panel="seasons"]')!;
    const loader=mountSeriesSeasons(root,info.id,signal,(data,source)=>{
      if(!title||pendingEpisodeWrites||editorStore.hasPendingWrites(title)||document.querySelector('#quick-rating[open],#season-mode[open]'))return false;
      const content=source.querySelector('[data-season-details]');
      const mode=source.querySelector('#season-mode');
      if(!content||!mode)return false;
      const open=new Map([...host.querySelectorAll<HTMLDetailsElement>('[data-season-disclosure]')]
        .filter(details=>details.dataset.userToggled==='true').map(details=>[details.id,details.open]));
      const active=document.activeElement as HTMLElement|null;
      const focus=active&&host.contains(active)?['data-season-toggle','data-open-season-score','data-watch-episode']
        .flatMap(name=>active.hasAttribute(name)?[[name,active.getAttribute(name)!]]:[])[0]:undefined;
      host.replaceChildren(document.importNode(content,true),document.importNode(mode,true));
      localizeDateTimes(host);
      host.querySelectorAll<HTMLDetailsElement>('[data-season-disclosure]').forEach(details=>{
        if(open.has(details.id)){details.open=open.get(details.id)!;details.dataset.userToggled='true';}
      });
      projectedSeasons=null;
      const positions=data.progress_positions??title.progress_positions;
      const entry=data.entry===undefined?title.entry:data.entry;
      paint(editorStore.seed({...title,seasons:data.seasons,episodes_loaded:true,progress_positions:positions,
        entry:entry&&positions?{...entry,released_episodes:positions.length}:entry}));
      bindSeasonControls();
      host.querySelectorAll<HTMLImageElement>('img[data-deferred-src]').forEach(image=>deferArtwork(image));
      episodeImagesLoaded=false;
      if(!host.hidden)loadEpisodeImages();
      if(focus)host.querySelector<HTMLElement>(`[${focus[0]}="${focus[1]}"]`)?.focus({preventScroll:true});
      return true;
    },()=>seasonRevision,()=>!host.hidden);
    markSeasonsDirty=()=>loader.retry();
    document.addEventListener('anylist:editor-committed',event=>{
      const {title:saved,patch}=(event as CustomEvent<{title:EditorTitle;patch:Record<string,unknown>|null}>).detail;
      if(saved.type!==info.type||saved.id!==info.id||(patch&&!['status','progress','rewatch_count','series_editor'].some(key=>key in patch)))return;
      seasonWriteNeedsRefresh=true;
      refreshAfterSeasonWrites();
    },{signal});
    loadSeasonDetails=async(refresh=false)=>{
      if(refresh)await loader.retry();else await loader.load();
      if(!host.hidden&&host.querySelector('[data-episode-row]'))loadEpisodeImages();
    };
    root.addEventListener('click',event=>{
      const trigger=(event.target as Element).closest<HTMLElement>('[data-season-toggle],.lab-season-toolbar');
      if(trigger){const details=trigger.closest('[data-season-card]')?.querySelector<HTMLElement>('[data-season-disclosure]');if(details)details.dataset.userToggled='true';}
    },{signal});
    if(!host.hidden)void loadSeasonDetails();
  }
  if(new URLSearchParams(location.search).get('rate')==='1')requestAnimationFrame(()=>{if(!signal.aborted)root.querySelector<HTMLButtonElement>('[data-quick-rate-id]')?.click();});
}

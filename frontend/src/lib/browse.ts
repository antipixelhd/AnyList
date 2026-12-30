import {browseElement,browsePanelActive,setBrowsePanelUrl,sortAfterBrowseStatus} from './browse-tabs';
import { bindBrowseCardActions, bindBrowseCardTouch, paintBrowseCardState, restoreBrowseItemState, type BrowseItem } from './browse-card-actions';
import { formatDate } from './date-time';
import { wireSearchWordCapitalization } from './search-word-capitalization';
import { STREAMING_REGION_COOKIE, deviceStreamingCountry, streamingRegionPreference } from './streaming-region';
import {
  isCategoryView,
  hasBrowseFilters,
  genreSelectionLabel,
  browseRequestParams,
  sectionHref,
} from "./browse-view";
import {createBrowseCard,retainBrowsePrefix} from "./browse-card-render";
import { createBrowseLoading, handoffBrowseSkeletons, prepareBrowsePoster, trackBrowseSkeleton } from "./browse-loading";
import { initializeBrowseRanges } from "./browse-ranges";
import { createBrowsePaginationDemand } from "./browse-pagination";
import { initializeMobileBrowseFilters } from "./browse-mobile-filters";
import { BROWSE_FACET_TTL, browseResultTtl, createBrowseCache, waitForBrowseRequest, waitWithBrowsePreview } from "./browse-cache";
import { refreshBrowseContextBatches } from './browse-context';
import {createPrediction, paginationPosition} from "./predictive-loading";
import { initializeBrowseSort } from "./browse-sort";
import { createBrowseOverride } from './browse-override';
import {createSearchExpansion, shouldBroadenSearch, broadSearchParams} from './search-fallback';
import { appendBrowseTimeline } from './browse-timeline';
import { editorStore, type EditorTitle } from "./editor-store";
import { cancelUiMotion } from "./ui-motion";
import {readBrowseSections} from './browse-sections';
import {initializeBrowseMenus} from "./browse-menus";
import {writeReturnSeed} from './return-view-cache';

const MAX_AUTOMATIC_PAGES = 8;
import {applyScreenMembership,viewerMembership} from './viewer-membership';

type Item = BrowseItem & {search_rank?: number};
type Payload = {
  results: Item[];
  has_more: boolean;
  page: number;
  source: string;
  cursor?: string | null;
  notice?: string;
  partial?: boolean;
  facets?: Facets;
  windowed?: boolean;
  window_incomplete?: boolean;
  curation_expanded?: boolean;
};
type Section = {
  title: string;
  filters: Record<string, string>;
  results: Item[];
};
type Facets = {genres: Facet[]; providers: Facet[]; notice?: string};
type SectionsPayload = { sections: Section[]; notice?: string; facets?: Facets; timeline?: Payload };
type Facet = { id: number | string; name: string };
export function initializeBrowse(root: HTMLElement, signal: AbortSignal) {
  root.dataset.enhanced = "";
  root.dataset.browseScripted = "";
  const find = <T extends HTMLElement>(selector: string) =>
    browseElement<T>(root,selector);
  const form = find<HTMLFormElement>("[data-browse-form]");
  initializeMobileBrowseFilters(form, signal);
  const searchClear = find<HTMLButtonElement>("[data-browse-search-clear]");
  const field = (name: string) =>
    form.elements.namedItem(name) as HTMLInputElement | HTMLSelectElement;
  wireSearchWordCapitalization(field('q') as HTMLInputElement, signal);
  const grid = find<HTMLElement>("[data-browse-results]");
  const sections = find<HTMLElement>("[data-browse-sections]");
  const paintRanges = initializeBrowseRanges(form, signal);
  initializeBrowseMenus(form,signal);
  const skeleton = find<HTMLElement>("[data-browse-skeleton]");
  const region = find<HTMLElement>("[data-browse-region]");
  const loadingView = createBrowseLoading(region, skeleton);
  const empty = find<HTMLElement>("[data-browse-empty]");
  const notice = find<HTMLElement>("[data-browse-notice]");
  const error = find<HTMLElement>("[data-browse-error]");
  const more = find<HTMLButtonElement>("[data-browse-more]");
  const showAll = find<HTMLButtonElement>('[data-browse-show-all]');
  const curated = find<HTMLButtonElement>('[data-browse-curated]');
  const resultOverride = createBrowseOverride(field('q').value);
  const automaticExpansion = createSearchExpansion();
  const end = find<HTMLElement>("[data-browse-end]");
  const sort = find<HTMLSelectElement>("[data-browse-sort]");
  const syncSort = initializeBrowseSort(root, signal, changed);
  const chips = find<HTMLElement>("[data-active-filters]");
  const template = find<HTMLTemplateElement>("[data-browse-template]");
  const initial = JSON.parse(
    find<HTMLElement>("#browse-data").textContent || "{}",
  );
  const restored = initial.restored === true;
  resultOverride.set(initial.manualOverride === true);
  let completedSections: Section[] = initial.sections || [];
  let payload: Payload = initial.payload;
  let displayedCategories = initial.pending ? initial.categories : !sections.hidden;
  let facets: Facets = initial.facets;
  let storage: Storage | undefined;
  try { storage = window.sessionStorage; } catch { /* Continue with a page-local cache. */ }
  const viewer = document.body.dataset.cacheUser || 'anonymous';
  const responseCache = createBrowseCache<Payload | SectionsPayload>(undefined, browseResultTtl, undefined,
    storage && {storage, name: 'results', viewer});
  const prediction=createPrediction<Payload | SectionsPayload>(async(path,requestSignal)=>json(path,{signal:requestSignal}),signal);
  const facetCache = createBrowseCache<typeof facets>(undefined, BROWSE_FACET_TTL, undefined,
    storage && {storage, name: 'facets', viewer});
  let contextRevision = 0;
  let preparedTimeline: {path:string; revision:number; at:number} | undefined;
  document.addEventListener('anylist:editor-state', () => { contextRevision++; }, {signal});
  document.addEventListener('anylist:cache-invalidated',()=>{
    contextRevision++;
    prediction.cancel();responseCache.clear();facetCache.clear();
    if(loading){request?.abort();currentPath=undefined;void load(false);}
  },{signal});
  const readyPosters = new Set<string>();
  let currentPath: string | undefined;
  let refreshingSelect = false;
  let suppressHistory = false;
  const refreshSelect = (select: HTMLInputElement | HTMLSelectElement) => {
    refreshingSelect = true;
    select.dispatchEvent(new Event('change', {bubbles: true}));
    refreshingSelect = false;
  };
  const items = new Map<HTMLElement, Item>();
  const seen = new Set<string>();
  let request: AbortController | undefined,
    facetRequest: AbortController | undefined;
  let loading = false,
    suspended = false;
  let generation = 0;
  const paginationDemand = createBrowsePaginationDemand(scrollY);
  let recheckSentinel: (() => void) | undefined;
  let automaticPages = 0;
  const titleKey = (item: Item) => `${item.type}:${item.tmdb_id || item.id}`;
  const key = (item: Item) => item.release_event || titleKey(item);
  const params = () => {
    const values = new URLSearchParams();
    for (const name of [
      "q",
      "genres",
      "start",
      "end",
      "status",
      "provider",
      "region",
      "min_score",
    ]) {
      const value = field(name).value.trim();
      if (value) values.set(name, value);
    }
    values.set("media_type", field("type").value);
    if(field('type').value==='movie'&&(field('cinema') as HTMLInputElement).checked)values.set('cinema','1');
    values.set("sort", sort.value);
    if(field('view').value==='timeline')values.set('view','timeline');
    const automaticallyExpanded = automaticExpansion.forSearch(values);
    if(resultOverride.forQuery(field('q').value)||automaticallyExpanded)values.set('unfiltered','true');
    return values;
  };
  if (payload.curation_expanded) automaticExpansion.activate(params());
  const categoryMode = (values: URLSearchParams) => !values.has('unfiltered') && isCategoryView(values);
  const defaultTimeline = (values: URLSearchParams) =>
    values.get('view') === 'timeline' && !values.has('unfiltered') && !hasBrowseFilters(values) && values.get('sort') !== 'upcoming';
  const viewportTarget = () => Math.min(96, Math.max(24,
    Math.max(3, Math.floor(region.clientWidth / 160)) * (Math.ceil(innerHeight / 260) + 1)));
  const requestPath = (values: URLSearchParams) => {
    if (categoryMode(values)) return `browse/sections?${new URLSearchParams({
      media_type: values.get('media_type')!, region: values.get('region')!, min_score: values.get('min_score')!,
    })}`;
    const request = browseRequestParams(values);
    if (request.get('q') && request.get('page') === '1' && !request.has('cursor')) {
      request.set('window_target', String(viewportTarget()));
    }
    return `browse?${request}`;
  };
  const initialValues = params();
  initialValues.set('page', '1');
  let completedPath = !initial.pending && error.hidden ? requestPath(initialValues) : undefined;
  if (!restored && !initial.pending && error.hidden) responseCache.set(requestPath(initialValues), displayedCategories
    ? {sections: initial.sections, notice: payload.notice} : payload);
  if (!initial.pending) facetCache.set(`${field('type').value}:${field('region').value}:${field('genres').value}`, facets);
  const updateUrl = (historyMode: 'replace'|'push' = 'replace') => {
    const values = params();
    values.delete('unfiltered');
    values.delete("media_type");
    if (field("type").value === "series") values.set("type", "series");
    else if(root.dataset.browseScreenEnabled==='false')values.set("type","movie");
    if (values.get("sort") === "all") values.delete("sort");
    if (values.get("min_score") === "0") values.delete("min_score");
    const pathname=root.dataset.browseTab?'/browse':location.pathname;
    setBrowsePanelUrl(root,`${pathname}${values.size?`?${values}`:''}`,historyMode);
    root.querySelectorAll<HTMLAnchorElement>('[data-browse-layout]').forEach(link=>{
      const target=new URLSearchParams(values);
      if(link.dataset.browseLayout==='timeline')target.set('view','timeline');else target.delete('view');
      link.href=`${pathname}${target.size?'?'+target:''}`;
      if(link.dataset.browseLayout===field('view').value)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');
    });

  };
  const json = async (path: string, options: RequestInit = {}) => {
    const url=new URL(`/api/proxy/tracking/${path}`,location.origin);
    const scope=url.searchParams.get('media_type')==='series'?'series':'movie';
    let reuse=path.startsWith('browse?')&&!options.method;
    for(;;){
      const owner=document.body.dataset.cacheUser;
      const snapshot=reuse&&!editorStore.hasPendingWrites()?viewerMembership.screen(owner,scope):undefined;
      if(snapshot)url.searchParams.set('membership_revision',snapshot.revision);
      else url.searchParams.delete('membership_revision');
      const response = await fetch(url, {credentials: 'include', ...options});
      const body = await response.json().catch(() => ({}));
      if (!response.ok)
        throw new Error(typeof body.detail === "string" ? body.detail : "Unable to load titles. Try again.");
      if(body.membership_reused){
        if(!snapshot)throw new Error('Unable to verify your list state. Please try again.');
        if(snapshot!==viewerMembership.screen(document.body.dataset.cacheUser,scope)||editorStore.hasPendingWrites()){
          reuse=false;
          continue;
        }
        applyScreenMembership(body.results,snapshot);
        delete body.membership_reused;
      }
      return body;
    }
  };
  const paintState = paintBrowseCardState;
  const initialItems = new Map<string, Item>(
    [
      ...payload.results,
      ...(initial.sections || []).flatMap(
        (section: Section) => section.results,
      ),
    ].map((item: Item) => [key(item), item]),
  );
  region.querySelectorAll<HTMLElement>("[data-browse-card]").forEach((card) => {
    const poster = card.querySelector<HTMLImageElement>("[data-poster]");
    if (poster) prepareBrowsePoster(poster, signal, readyPosters);
    const item = initialItems.get(card.dataset.key!);
    if (!item) return;
    if(restored)restoreBrowseItemState(item);
    items.set(card, item);
    if (!item.editorDeferred && 'entry' in item) editorStore.seed(item as EditorTitle);
    if (grid.contains(card)) seen.add(key(item));
    paintState(card, item);
  });
  const syncItem = (updated: Item) => {
    const entryState = {id: updated.id, entry: updated.entry, list_status: updated.list_status,
      score: updated.score, rating_mode: updated.rating_mode, favorite: updated.favorite,
      editor_library: updated.editor_library};
    for (const cached of responseCache.values()) {
      const cachedItems = 'sections' in cached ? cached.sections.flatMap(section => section.results) : cached.results;
      for (const item of cachedItems) if (titleKey(item) === titleKey(updated)) Object.assign(item, entryState);
    }
    for (const [card, item] of items) {
      if (titleKey(item) !== titleKey(updated)) continue;
      Object.assign(item, entryState);
      card.querySelectorAll<HTMLAnchorElement>("a").forEach((link) => {
        if (item.id) link.href = `/title/${item.id}`;
      });
      paintState(card, item);
    }
  };
  const refreshViewerContext = async (selection: Item[], current: AbortController) => {
    if (viewer === 'anonymous') return;
    const unique = new Map<string, Item>();
    for (const item of selection) if (item.id || item.tmdb_id) unique.set(titleKey(item), item);
    if (!unique.size) return;
    const revision = contextRevision;
    await refreshBrowseContextBatches([...unique.values()], async batch => {
      const fresh = await json('browse/context', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({items: batch.map(({id, tmdb_id, type}) => ({
          id: tmdb_id ? null : id, tmdb_id, type,
        }))}),
        signal: current.signal,
      }) as {items: Item[]};
      return fresh.items;
    }, rows => {
      for (const row of rows) {
        const displayed = unique.get(titleKey(row));
        if (!displayed) continue;
        const title = editorStore.seed({...displayed, ...row} as EditorTitle);
        syncItem({...displayed, ...row, ...title,
          list_status: title.entry?.status ?? null, score: title.entry?.score ?? null,
          rating_mode: title.entry?.rating_mode ?? 'manual'});
      }
    }, () => !current.signal.aborted && !signal.aborted && request === current && revision === contextRevision);
  };
  let contextAt=Number(root.dataset.returnCheckedAt)||Date.now();
  root.dataset.returnCheckedAt=String(contextAt);
  root.addEventListener('anylist:browse-active',event=>{
    const returned=(event as CustomEvent<{restored?:boolean}>).detail?.restored;
    if(loading||!returned&&Date.now()-contextAt<60_000)return;
    if(!items.size)return;
    contextAt=Date.now();root.dataset.returnCheckedAt=String(contextAt);request??=new AbortController();
    const candidates=returned?[...items].filter(([card])=>{const rect=card.getBoundingClientRect();return rect.bottom>0&&rect.top<innerHeight;}).map(([,item])=>item):[...items.values()];
    void refreshViewerContext(candidates,request);
  },{signal});
  const render = (results: Item[], destination = grid, deduplicate = true) => {
    const fragment = document.createDocumentFragment();
    const cards:HTMLElement[]=[];
    for (const item of results) {
      if (deduplicate && seen.has(key(item))) continue;
      if (deduplicate) seen.add(key(item));
      const card=createBrowseCard(item,template,signal,readyPosters);
      items.set(card, item);
      cards.push(card);
      if (!item.editorDeferred && 'entry' in item) editorStore.seed(item as EditorTitle);
      fragment.append(card);
    }
    if(destination===grid&&field('view').value==='timeline')appendBrowseTimeline(destination,cards,items,sort.value==='upcoming'||field('status').value==='upcoming');
    else destination.append(fragment);
    return cards;
  };
  const renderSection = (section: Section) => {
    const container = document.createElement("section");
    container.className = "browse-category";
    container.setAttribute("aria-label", section.title);
    const header = document.createElement("header"),
      heading = document.createElement("h2"),
      link = document.createElement("a"),
      cards = document.createElement("div");
    const headingLink = document.createElement("a");
    headingLink.textContent = section.title;
    link.textContent = "View all";
    link.dataset.viewAll = "";
    link.href = sectionHref(
      field("type").value,
      field("region").value,
      section.filters,
    );
    headingLink.href = link.href;
    headingLink.dataset.viewAll = "";
    heading.append(headingLink);
    header.append(heading, link);
    cards.className = "browse-grid";
    // Older cached shelves can still carry season captions outside Trending and Newest.
    const showSeason = section.filters.sort === 'trending' || section.filters.sort === 'newest';
    const rows = showSeason ? section.results : section.results.map(item =>
      item.series_season ? {...item, series_season:undefined} : item);
    render(rows, cards, false);
    container.append(header, cards);
    if (!section.results.length) {
      const message = document.createElement("p");
      message.className = "browse-category-empty";
      message.textContent = "No titles found.";
      container.append(message);
    }
    return container;
  };
  const renderSections = (results:Section[]) => sections.append(...results.map(renderSection));
  const paintChips = () => {
    paintRanges();
    chips.replaceChildren();
    const country = new Intl.DisplayNames(['en'], {type:'region'}).of(field('region').value) || field('region').value;
    find<HTMLElement>('[data-browse-cinema]').dataset.cinemaLabel = `Theatrical · ${country}`;
    find<HTMLElement>('[data-browse-cinema]').title = `Theatrical · ${country}`;
    (field('cinema') as HTMLInputElement).setAttribute('aria-label', `Theatrical · ${country}`);
    const add = (label: string, onRemove: () => void) => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.setAttribute("aria-label", `Remove ${label} filter`);
      button.append(
        find<HTMLTemplateElement>("[data-browse-close-icon]").content.cloneNode(
          true,
        ),
      );
      button.addEventListener("click", () => {
        onRemove();
        changed();
      });
      chips.append(button);
    };
    for (const genre of facets.genres)
      if (field("genres").value.split(",").includes(String(genre.id)))
        add(genre.name, () => {
          const input = form.querySelector<HTMLInputElement>(
            `[name=genre][value="${genre.id}"]`,
          );
          if (input) input.checked = false;
          syncGenres();
        });
    for (const name of ["start", "end", "status", "provider", "min_score"])
      if (field(name).value && (name !== "min_score" || field(name).value !== "0")) {
        const label =
          name === "start"
            ? `After ${formatDate(field(name).value)}`
            : name === "end"
              ? `Before ${formatDate(field(name).value)}`
              : name === "min_score" ? `${Number(field(name).value).toLocaleString()}+ TMDB score`
              : (field(name) as HTMLSelectElement).selectedOptions[0]
                  ?.textContent || field(name).value;
        add(label, () => {
          if (name === 'status' && sort.value === 'upcoming') sort.value = 'newest';
          field(name).value = name === "min_score" ? "0" : "";
          field(name).dispatchEvent(new Event("input", { bubbles: true }));
        });
      }
    if (field("q").value.trim())
      add(`“${field("q").value.trim()}”`, () => {
        field("q").value = "";
      });
    if((field('cinema') as HTMLInputElement).checked&&field('type').value==='movie')
      add(find<HTMLElement>('[data-browse-cinema]').dataset.cinemaLabel || 'Cinema release',()=>{(field('cinema') as HTMLInputElement).checked=false;});
    if (chips.childElementCount) {
      const reset = document.createElement("button");
      reset.type = "button";
      reset.dataset.reset = "";
      reset.textContent = "Clear all";
      reset.addEventListener("click", clear);
      chips.append(reset);
    }
    root.toggleAttribute('data-browse-chips', !!chips.children.length);
    syncSort(!!field("q").value.trim(), true, hasBrowseFilters(params()));
  };
  const syncGenres = () => {
    field("genres").value = [
      ...form.querySelectorAll<HTMLInputElement>("[name=genre]:checked"),
    ]
      .map((input) => input.value)
      .join(",");
    find("#browse-genres-value").textContent = genreSelectionLabel(field("genres").value, facets.genres);
  };
  const updateFooter = () => {
    const manualOverride = resultOverride.forQuery(field('q').value);
    const overridden = manualOverride || automaticExpansion.forSearch(params());
    root.toggleAttribute('data-browse-override', overridden);
    showAll.hidden = overridden || displayedCategories || loading || suspended || payload.has_more || !error.hidden;
    curated.hidden = !manualOverride;
    curated.disabled = loading;
    find("[data-browse-sentinel]").hidden = displayedCategories;
    more.hidden = !payload.has_more || (!!payload.window_incomplete && !error.hidden);
    more.disabled = loading;
    more.textContent = payload.window_incomplete ? 'Try again' : 'Load more';
    end.hidden = loading || !error.hidden || payload.has_more || !grid.childElementCount;
    end.textContent = payload.partial ? 'End of curated results' : "You're all caught up";
    empty.hidden =
      displayedCategories ||
      loading ||
      payload.has_more ||
      !!grid.childElementCount ||
      !error.hidden;
  };
  async function load(append = false, debounce = 0, typing = false, historyMode: 'replace'|'push' = 'replace') {
    if (
      signal.aborted ||
      (append &&
        (displayedCategories || loading || !payload.has_more || suspended))
    )
      return;
    if (!append) automaticPages = 0;
    if (!form.reportValidity()) {
      loadingView.finish();
      region.setAttribute("aria-busy", "false");
      return;
    }
    // Retry an incomplete initial window as a replacement so a recovered
    // exact match or newer duplicate is ranked with the cards already shown.
    const retryingWindow = append && payload.window_incomplete;
    if (retryingWindow) append = false;
    const values = params();
    const categoryView = categoryMode(values);
    values.set("page", String(append ? payload.page + 1 : 1));
    if (append) {
      values.set("source", payload.source);
      if(payload.cursor)values.set('cursor',payload.cursor);
    }
    const path = requestPath(values);
    if(!append&&!prediction.has(path))prediction.cancel();
    if (loading && currentPath === path) return;
    request?.abort();
    const current = new AbortController();
    request = current;
    currentPath = path;
    const epoch = ++generation;
    loading = true;
    paginationDemand.reset(scrollY);
    suspended = false;
    error.hidden = true;
    const cached = responseCache.get(path);
    let expanded = false;
    let streamed = false;
    let previewed = false;
    const sectionPublications: Promise<void>[] = [];
    let sectionTimings: ReturnType<typeof trackBrowseSkeleton>[] = [];
    empty.hidden = true;
    region.setAttribute("aria-busy", "true");
    updateFooter();
    updateUrl(historyMode);
    if (!append && !retryingWindow) {
      cancelUiMotion(region);
      grid.hidden = true;
      sections.hidden = true;
      // Hide the old DOM before changing its layout. A cached first page may
      // still need asynchronous viewport filling, so it also needs this handoff.
      const view = field('view').value;
      root.dataset.browseView = view;
      grid.className = view === 'timeline' ? 'browse-timeline' : 'browse-grid';
      notice.textContent = "";
      if (cached) loadingView.finish();
      else loadingView.show("replace", categoryView, field('view').value==='timeline');
    } else {
      loadingView.show("append", false, field('view').value==='timeline');
    }
    paintChips();
    try {
      let response = cached;
      if (!response) {
        if (typing && !prediction.has(path)) {
          await waitWithBrowsePreview<Item>(debounce, current.signal, path,
            (url,signal) => json(url,{signal}), rows => {
              if (signal.aborted || request !== current || epoch !== generation) return;
              grid.replaceChildren();
              sections.replaceChildren();
              items.clear(); seen.clear();
              displayedCategories = false;
              payload = { results: rows, has_more: false, page: 1, source: "local" };
              const cards = render(rows);
              grid.hidden = false;
              loadingView.handoff(cards.map(card => card.querySelector<HTMLElement>('.browse-card-body')!));
              loadingView.finish();
              previewed = true;
            });
        } else await waitForBrowseRequest(debounce, current.signal);
        const predicted=categoryView?prediction.peek(path):await prediction.consume(path,current.signal);
        if(predicted)response=predicted;
        else if(categoryView){
          const slots=[...skeleton.querySelector<HTMLElement>('[data-skeleton-sections]')!.children]
            .map(section=>section.cloneNode(true) as HTMLElement);
          slots.forEach(slot=>slot.setAttribute('aria-busy','true'));
          sections.replaceChildren(...slots);
          grid.replaceChildren();seen.clear();items.clear();
          displayedCategories=true;streamed=true;
          const placeholders = slots.flatMap(slot => [...slot.querySelectorAll<HTMLElement>('.browse-skeleton-body')]);
          placeholders.forEach(slot => {
            slot.removeAttribute('data-browse-appeared');
            slot.classList.remove('browse-scroll-reveal');
          });
          const inheritedPaintedAt = loadingView.paintedAt;
          sections.hidden=false;
          loadingView.handoff(placeholders);
          loadingView.finish();
          sectionTimings = slots.map(slot => trackBrowseSkeleton(slot, inheritedPaintedAt));
          response=await readBrowseSections<Section, Payload, Facets>(path,current.signal,(index,section,message)=>{
            sectionPublications.push((async () => {
              const timing = sectionTimings[index];
              const wait = timing.settle(current.signal);
              if (wait) await wait;
              if(current.signal.aborted||signal.aborted||request!==current||epoch!==generation)return;
              const container=renderSection(section);
              slots[index].after(container);
              handoffBrowseSkeletons(slots[index],container.querySelectorAll<HTMLElement>('.browse-card-body'),{painted:timing.painted});
              slots[index].remove();
              if(message)notice.textContent=message;
            })());
          });
          await Promise.all(sectionPublications);
        }else {
          const includeFacets = !append && defaultTimeline(values) && !facets.genres.length;
          response=await json(includeFacets ? path + '&with_facets=true' : path,{signal:current.signal}) as Payload;
        }
        if (current.signal.aborted || signal.aborted || request !== current) return;
      }
      async function fillViewport(first: Payload, requestValues: URLSearchParams): Promise<Payload> {
        // Publish the first chronological page immediately. Scroll demand owns page two.
        if (first.windowed || (requestValues.get('view') === 'timeline' && first.results.length)) return first;
        let response = first;
        const merged = new Map(response.results.map(item => [key(item), item]));
        const target = viewportTarget();
        for (let pages = 0; response.has_more && merged.size < target && pages < 5; pages++) {
          const next = new URLSearchParams(requestValues);
          next.set('page', String(response.page + 1)); next.set('source', response.source);
          if (response.cursor) next.set('cursor', response.cursor);
          const nextPath = requestPath(next);
          const cachedBatch = responseCache.get(nextPath) as Payload | undefined;
          const batch = cachedBatch ?? await json(nextPath, {signal: current.signal}) as Payload;
          if (current.signal.aborted || signal.aborted || request !== current) throw new DOMException('Search changed', 'AbortError');
          responseCache.set(nextPath, batch, !cachedBatch);
          batch.results.forEach(item => merged.set(key(item), item));
          response = {...batch, results: [...merged.values()]};
        }
        if (field('q').value.trim()) response.results.sort((a,b) => (b.search_rank || 0) - (a.search_rank || 0));
        return response;
      }
      if (!append && response && 'results' in response) {
        if (!cached) response = await fillViewport(response, values);
        if (!response.window_incomplete) responseCache.set(path, response, !cached);
        if (shouldBroadenSearch(values, response) && automaticExpansion.allowed(values)) {
          const broad = broadSearchParams(values);
          const broadPath = requestPath(broad);
          const cachedBroad = responseCache.get(broadPath) as Payload | undefined;
          const first = cachedBroad ?? await json(broadPath, {signal: current.signal}) as Payload;
          if (current.signal.aborted || signal.aborted || request !== current) return;
          response = await fillViewport(first, broad);
          if (!response.window_incomplete) responseCache.set(broadPath, response, !cachedBroad);
          expanded = true;
        }
      }
      if ('sections' in response && response.timeline && !cached) {
        const next = new URLSearchParams(values);
        next.set('view', 'timeline');
        // Keep one editable copy under the exact demand path, including the UTC end date.
        const target = requestPath(next);
        if (new URLSearchParams(target.split('?')[1]).get('end') === response.sections[1].filters.end) {
          responseCache.set(target, response.timeline);
          preparedTimeline = {path:target, revision:contextRevision, at:Date.now()};
        }
        delete response.timeline;
      }
      if (!expanded && !('window_incomplete' in response! && response.window_incomplete)) {
        responseCache.set(path, response!, !cached);
      }
      const wait = loadingView.settle(current.signal);
      if (wait) await wait;
      if (request !== current || epoch !== generation || signal.aborted) return;
      if (expanded) automaticExpansion.activate(values);
      const retained = previewed && 'results' in response && retainBrowsePrefix(grid,items,response.results);
      if (retained) {
        for (const item of items.values()) {
          if (!item.editorDeferred && 'entry' in item) editorStore.seed(item as EditorTitle);
        }
      }
      if (!append && !streamed && !retained) {
        cancelUiMotion(region);
        grid.replaceChildren();
        sections.replaceChildren();
        seen.clear();
        items.clear();
      }
      displayedCategories = categoryView;
      if ("sections" in response) {
        completedSections=response.sections;
        void loadFacets(response.facets);
        if(!streamed) {
          renderSections(response.sections);
          sections.hidden = false;
          grid.hidden = true;
          loadingView.handoff(sections.querySelectorAll<HTMLElement>('.browse-card-body'));
          loadingView.finish();
        }
        payload = { results: [], has_more: false, page: 1, source: "" };
      } else {
        if (!append && defaultTimeline(values) && !facets.genres.length) void loadFacets(response.facets);
        const cards = render(response.results);
        grid.hidden = false;
        sections.hidden = true;
        loadingView.handoff(cards.map(card => card.querySelector<HTMLElement>('.browse-card-body')!));
        loadingView.finish();
        payload = response;
      }
      notice.textContent = response.notice || "";
      const complete=new URLSearchParams(params());complete.set('page','1');
      completedPath=requestPath(complete);
      const justPrepared = preparedTimeline?.path === path && preparedTimeline.revision === contextRevision &&
        Date.now() - preparedTimeline.at < 60_000;
      if (cached && !justPrepared) void refreshViewerContext([...items.values()], current);

    } catch (cause) {
      await Promise.allSettled(sectionPublications);
      const wait = loadingView.settle(current.signal);
      if (wait) await wait;
      if (current.signal.aborted || request !== current || signal.aborted)
        return;
      if (categoryView || !facets.genres.length) void loadFacets();
      suspended = true;
      error.hidden = false;
      error.querySelector("span")!.textContent = (cause as Error).message;
      if(streamed)sections.querySelectorAll<HTMLElement>('[aria-busy="true"]').forEach(slot=>{
        slot.removeAttribute('aria-busy');
        const message=document.createElement('p');message.className='browse-category-empty';
        message.textContent='Unable to load titles.';
        slot.querySelector('.browse-grid')?.replaceChildren(message);
      });
      if (!append && !streamed && !retryingWindow && !previewed) {
        cancelUiMotion(region);
        grid.replaceChildren();
        sections.replaceChildren();
        displayedCategories = categoryView;
        items.clear();
        seen.clear();
        payload = { results: [], has_more: false, page: 0, source: "" };
      }
    } finally {
      sectionTimings.forEach(timing => timing.stop());
      if (request === current && epoch === generation && !signal.aborted) {
        currentPath = undefined;
        loading = false;
        paginationDemand.reset(scrollY);
        loadingView.finish();
        grid.hidden = displayedCategories;
        sections.hidden = !displayedCategories;
        region.setAttribute("aria-busy", "false");
        updateFooter();
        queueMicrotask(() => recheckSentinel?.());
        const restoreY=Number(root.dataset.browseRestoreY),restoreX=Number(root.dataset.browseRestoreX);
        if(Number.isFinite(restoreY)){
          requestAnimationFrame(()=>window.scrollTo(restoreX||0,restoreY));
          setTimeout(()=>window.scrollTo(restoreX||0,restoreY),120);
          delete root.dataset.browseRestoreX;delete root.dataset.browseRestoreY;
        }
      }
    }
  }
  function changed(event?: Event, historyMode: 'replace'|'push' = suppressHistory || event?.type === 'input' ? 'replace' : 'push') {
    if (sort.value === 'upcoming' && field('status').value !== 'upcoming') {
      if (event?.target === field('status')) sort.value = sortAfterBrowseStatus(sort.value, field('status').value);
      else {
        field('status').value = 'upcoming';
        refreshSelect(field('status') as HTMLSelectElement);
      }
    }
    searchClear.hidden = !field("q").value;
    // Only text input can use the local first response while filters settle.
    const debounce = event?.type === 'input' ? 300 : 0;
    void load(false, debounce, event?.target === field('q'), historyMode);
  }
  function clear() {
    (field('cinema') as HTMLInputElement).checked=false;
    for (const name of [
      "q",
      "genres",
      "start",
      "end",
      "status",
      "provider",
    ])
      field(name).value = "";
    form
      .querySelectorAll<HTMLInputElement>("[name=genre]")
      .forEach((input) => (input.checked = false));
    ["status", "provider"].forEach((name) =>
      field(name).dispatchEvent(new Event("input", { bubbles: true })),
    );
    sort.value = "all";
    field("min_score").value = "0";
    syncGenres();
    changed();
  }
  async function loadFacets(included?: Facets) {
    facetRequest?.abort();
    const current = new AbortController();
    facetRequest = current;
    const cacheKey = `${field('type').value}:${field('region').value}:${field('genres').value}`;
    try {
      const cachedFacets = facetCache.get(cacheKey);
      const result = included ?? cachedFacets ?? await json(
        `browse/facets?${new URLSearchParams({ media_type: field("type").value, region: field("region").value, genres: field("genres").value })}`,
        { signal: current.signal },
      );
      if (current !== facetRequest || current.signal.aborted || signal.aborted) return;
      facetCache.set(cacheKey, result, !cachedFacets);
      facets = result;
      find("#browse-genres-value").textContent = genreSelectionLabel(field("genres").value, facets.genres);
      const options = find<HTMLElement>("[data-genre-options]");
      options.replaceChildren();
      for (const genre of facets.genres) {
        const label = document.createElement("label"),
          input = document.createElement("input"),
          span = document.createElement("span");
        input.type = "checkbox";
        input.name = "genre";
        input.value = String(genre.id);
        input.checked = field("genres")
          .value.split(",")
          .includes(String(genre.id));
        span.textContent = genre.name;
        label.append(input, span);
        options.append(label);
      }
      const provider = field("provider") as HTMLSelectElement,
        selected = provider.value;
      provider.replaceChildren(
        new Option("Any service", ""),
        ...facets.providers.map((p) => new Option(p.name, String(p.id))),
      );
      if (selected && !facets.providers.some(p=>String(p.id)===selected))
        provider.add(new Option('Selected service', selected));
      provider.value = selected;
      refreshSelect(provider);
      notice.textContent = result.notice || "";
      paintChips();
    } catch (cause) {
      if (!current.signal.aborted && !signal.aborted) {
        notice.textContent = "Unable to load filter options. Try again.";
      }
    }
  }
  form.addEventListener(
    "submit",
    (event) => {
      event.preventDefault();
      void load();
    },
    { signal },
  );
  showAll.addEventListener('click', () => {
    resultOverride.set(true);
    void load(false, 0, false, 'replace');
  }, {signal});
  curated.addEventListener('click', () => {
    resultOverride.set(false);
    automaticExpansion.suppress(params());
    void load();
  }, {signal});
  form.addEventListener(
    "input",
    (event) => {
      const target = event.target as HTMLInputElement;
      if (target === field("q") || target.type === 'range' || ['start', 'end'].includes(target.name)) changed(event);
    },
    { signal },
  );
  searchClear.addEventListener("click", () => {
    field("q").value = "";
    field("q").focus();
    field("q").dispatchEvent(new Event("input", { bubbles: true }));
  }, { signal });
  form.addEventListener(
    "change",
    (event) => {
      const target = event.target as HTMLInputElement;
      if (refreshingSelect) return;
      if (target.name === "genre") {
        if (form.querySelectorAll("[name=genre]:checked").length > 12) {
          target.checked = false;
          notice.textContent = "Choose up to 12 genres.";
          return;
        }
        syncGenres();
      } else if (
        !["status", "provider", "region", "start", "end", "min_score", "cinema"].includes(target.name)
      )
        return;
      if (target.name === "region") {
        document.cookie = `${STREAMING_REGION_COOKIE}=manual.${target.value}; Path=/; Max-Age=31536000; SameSite=Lax${location.protocol === 'https:' ? '; Secure' : ''}`;
        if (!categoryMode(params())) void loadFacets();
      }
      changed(event);
    },
    { signal },
  );
  bindBrowseCardTouch(region, signal);
  sort.addEventListener("change", changed, { signal });
  root.querySelectorAll<HTMLAnchorElement>('[data-browse-layout]').forEach(link=>link.addEventListener('click',event=>{
    if(event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
    event.preventDefault();
    const view=link.dataset.browseLayout!;
    if(field('view').value===view)return;
    field('view').value=view;
    changed();
  },{signal}));
  root
    .querySelectorAll("[data-browse-clear]")
    .forEach((button) => button.addEventListener("click", clear, { signal }));
  more.addEventListener(
    "click",
    () => {
      suspended = false;
      automaticPages = 0;
      void load(true);
    },
    { signal },
  );
  find("[data-browse-retry]").addEventListener(
    "click",
    () => {
      suspended = false;
      void load(!displayedCategories && grid.childElementCount > 0);
    },
    { signal },
  );
  const sentinel = find<HTMLElement>("[data-browse-sentinel]");
  let sentinelNearEnd = false;
  let paginationFrame = 0;
  let predictionScrollY=scrollY;
  const canAutoLoad = () => browsePanelActive(root) && !signal.aborted && !displayedCategories &&
    !loading && !suspended && payload.has_more && !payload.window_incomplete;
  const autoLoadMore = (force = false) => {
    if (!sentinelNearEnd || !canAutoLoad()) return;
    if (force ? automaticPages >= MAX_AUTOMATIC_PAGES : !paginationDemand.consume()) return;
    automaticPages += 1;
    void load(true);
  };
  const observer = new IntersectionObserver(
    (entries) => {
      sentinelNearEnd = entries.some((e) => e.isIntersecting);
      autoLoadMore(true);
    },
    { rootMargin: "500px 0px" },
  );
  observer.observe(sentinel);
  recheckSentinel = () => autoLoadMore(true);
  window.addEventListener("scroll", () => {
    if(!browsePanelActive(root))return;
    const down=scrollY>predictionScrollY;predictionScrollY=scrollY;
    if (down) automaticPages = 0;
    paginationDemand.advance(scrollY, canAutoLoad());
    if (!paginationFrame) paginationFrame = requestAnimationFrame(() => {
      paginationFrame = 0;
      if(down&&canAutoLoad()&&paginationPosition(region.getBoundingClientRect(),innerHeight).predict){
        const next=params();next.set('page',String(payload.page+1));next.set('source',payload.source);
        if(payload.cursor)next.set('cursor',payload.cursor);
        const path=requestPath(next);if(!responseCache.get(path))prediction.prefetch(path);
      }
      autoLoadMore();
    });
  }, { passive: true, signal });
  bindBrowseCardActions(region, items, signal, syncItem, message => { notice.textContent = message; notice.hidden = false; });
  paintChips();
  updateFooter();
  const savedRegion = streamingRegionPreference(document.cookie.split(';').map(part => part.trim()).find(part => part.startsWith(`${STREAMING_REGION_COOKIE}=`))?.slice(STREAMING_REGION_COOKIE.length + 1));
  if (!new URL(root.dataset.browseUrl||location.href,location.origin).searchParams.has('region') && !savedRegion?.manual) {
    const detected = deviceStreamingCountry();
    if (detected) {
      document.cookie = `${STREAMING_REGION_COOKIE}=auto.${detected}; Path=/; Max-Age=31536000; SameSite=Lax${location.protocol === 'https:' ? '; Secure' : ''}`;
      if (field('region').value !== detected) {
        const select = field('region') as HTMLSelectElement;
        if (![...select.options].some(option => option.value === detected)) {
          const name = new Intl.DisplayNames(['en'], {type:'region'}).of(detected) || detected;
          select.add(new Option(name, detected));
        }
        select.value = detected;
        refreshSelect(select);
        if (!initial.pending) { void loadFacets(); changed(); }
      }
    }
  }
  if (initial.pending) {
    if (!categoryMode(params()) && !defaultTimeline(params())) void loadFacets();
    void load();
  } else if (!restored && !displayedCategories && payload.has_more && error.hidden && sentinel.getBoundingClientRect().top < innerHeight + 260) void load(false);
  if (error.hidden === false) suspended = true;
  signal.addEventListener(
    "abort",
    () => {
      loadingView.finish();
      region.setAttribute("aria-busy", "false");
      request?.abort();
      facetRequest?.abort();
      observer.disconnect();
      cancelAnimationFrame(paginationFrame);
    },
    { once: true },
  );
  const applyContext = (values: URLSearchParams, moreOpen?: boolean, replaceAll = false) => {
    const previousSuppressHistory = suppressHistory;
    suppressHistory = true;
    try {
    if (moreOpen !== undefined) find<HTMLDetailsElement>('.browse-more').open = moreOpen;
    let changedValues = false;
    const facetSelection = () => [field('region').value,...field('genres').value.split(',').filter(value=>value.startsWith('name:'))].join(',');
    const oldFacets = facetSelection();
    const names = ['q','genres','start','end','status','provider','region','min_score','view','type','cinema','sort'];
    const incoming = new Set(values.keys());
    for (const name of replaceAll ? names : []) {
      if (incoming.has(name)) continue;
      const control = field(name);
      if (!control) continue;
      const next = name === 'view' ? 'grid' : name === 'min_score' ? '0' : name === 'sort' ? 'all' : '';
      if (control.value !== next) {
        control.value = next;
        if (control instanceof HTMLSelectElement) refreshSelect(control);
        changedValues = true;
      }
    }
    for (const [name, value] of values) {
      const control = field(name);
      if (!control) continue;
      const next = value || (name==='view' ? 'grid' : name==='min_score' ? '0' : '');
      if (control.value === next) continue;
      if (control instanceof HTMLSelectElement && next && ![...control.options].some(option=>option.value===next)) {
        control.add(new Option(name==='provider' ? 'Selected service' : next, next));
      }
      control.value = next;
      if (control instanceof HTMLSelectElement) refreshSelect(control);
      changedValues = true;
    }
    if (values.has('status')) {
      const nextSort = sortAfterBrowseStatus(sort.value, field('status').value);
      if (sort.value !== nextSort) {
        sort.value = nextSort;
        changedValues = true;
      }
    }
    if (!changedValues) return;
    const genres = field('genres').value.split(',');
    form.querySelectorAll<HTMLInputElement>('[name=genre]').forEach(input=>input.checked=genres.includes(input.value));
    find('#browse-genres-value').textContent = genreSelectionLabel(field('genres').value, facets.genres);
    searchClear.hidden = !field('q').value;
    if (oldFacets !== facetSelection() && !categoryMode(params())) void loadFacets();
    void load(false, 0, false, 'replace');
    } finally {
      suppressHistory = previousSuppressHistory;
    }
  };
  return {applyContext, capture(target:HTMLElement) {
    const values=params();values.set('page','1');
    if(loading||!error.hidden||requestPath(values)!==completedPath)return false;
    const rows=Array.from(grid.querySelectorAll<HTMLElement>('[data-browse-card]'),card=>items.get(card));
    if(rows.some(row=>!row))return false;
    writeReturnSeed(target,'[data-browse-id="browse-data"]',{
      payload:{...payload,results:rows,curation_expanded:automaticExpansion.forSearch(values)},
      facets,sections:displayedCategories?completedSections:[],pending:false,categories:displayedCategories,
      manualOverride:resultOverride.forQuery(field('q').value),restored:true,
    });
    return true;
  }};
}

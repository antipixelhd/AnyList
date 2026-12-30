import {
  extractViewerScores,
  publishViewerCompareIndex,
  readViewerCompareScores,
  selectCompareGroups,
  shouldScrollToListTop,
  updateViewerCompareScore,
  type CompareDomain,
  type CompareEntry,
  type CompareSelection,
  type CompareSort,
} from './profile-compare-data';
import type {ListIndexResponse, ListState} from './profile-list-index';
import {panelActive, profileRefreshAge} from './profile-panel';
import {responsiveArtwork} from './responsive-artwork';
import {scoreLabel} from './tracker';

export type CompareHost = {
  root: HTMLElement;
  panel: HTMLElement;
  signal: AbortSignal;
  domain: CompareDomain;
  scope: string;
  endpoint: string;
  getStatuses(): ReadonlyArray<readonly [string, string]>;
  getIndexSnapshot(): ListIndexResponse | undefined;
  publishTargetIndex(snapshot: ListIndexResponse): void;
  getState(id: number): ListState | undefined;
  rememberState(state: ListState): void;
  setCompareActive(active: boolean): void;
  setStatusCounts(counts: Record<string, number> | null): void;
  refreshCoverPreview(): void;
};

type ServerCompareRow = {
  id: number;
  list_id?: number;
  title: string;
  type?: string;
  score: number | null;
  compare_score: number | null;
  poster?: string | null;
  image_url?: string | null;
  status?: string | null;
  year?: string | null;
  favorite?: boolean;
};

type CapturedRow = {
  rect: DOMRect;
  scoreRect: DOMRect | null;
  extraCells: {rect: DOMRect; text: string}[];
};

type CapturedState = {
  rows: Map<string, CapturedRow>;
  nonMatchedRows: {rect: DOMRect; html: string; className: string}[];
  removedHeaders: {rect: DOMRect; text: string}[];
  scoreHeaderRects: Map<string, DOMRect>;
};

const COMPARE_DURATION = 320;
const FOLD_DURATION = 220;
const PRELOAD_TIMEOUT_MS = 200;
const ROW_BATCH_LIMIT = 100;
const EASE_OUT = 'cubic-bezier(0.22, 1, 0.36, 1)';
const EASE_IN = 'cubic-bezier(0.4, 0, 0.2, 1)';

const HEART_SVG = '<svg class="ui-icon-svg" aria-hidden="true" focusable="false" viewBox="0 0 512 512"><path fill="currentColor" d="M47.6 300.4L228.3 469.1c7.5 7 17.4 10.9 27.7 10.9s20.2-3.9 27.7-10.9L464.4 300.4c30.4-28.3 47.6-68 47.6-109.5v-5.8c0-69.9-50.5-129.5-119.4-141C347 36.5 300.6 51.4 268 84L256 96 244 84c-32.6-32.6-79-47.5-124.6-39.9C50.5 55.6 0 115.2 0 185.1v5.8c0 41.5 17.2 81.2 47.6 109.5z"/></svg>';
const SORT_CARET_SVG = '<svg class="compare-sort-caret-svg" aria-hidden="true" focusable="false" viewBox="0 0 320 512"><path fill="currentColor" d="M137.4 374.6c12.5 12.5 32.8 12.5 45.3 0l128-128c9.2-9.2 11.9-22.9 6.9-34.9s-16.6-19.8-29.6-19.8L32 192c-12.9 0-24.6 7.8-29.6 19.8s-2.2 25.7 6.9 34.9l128 128z"/></svg>';

const escapeHtml = (value: unknown) => String(value ?? '').replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[char]!));

const prefersReducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
const inViewport = (rect: DOMRect) => rect.height > 0 && rect.bottom > -80 && rect.top < innerHeight + 80;

function readRowHeight(root: HTMLElement): number {
  return parseFloat(getComputedStyle(root).getPropertyValue('--list-row-height')) || (innerWidth <= 650 ? 68 : 56);
}

function artworkFor(rawArt: string, domain: CompareDomain) {
  return responsiveArtwork(rawArt, domain === 'game'
    ? {size: 'w185', sizes: '44px', route: 'direct'}
    : {size: 'w342', sizes: '(max-width:650px) 32px, 42px', route: 'direct'});
}

function listTopPosition(root: HTMLElement): number {
  const tabs = document.querySelector<HTMLElement>('.profile-tabs');
  const anchor = tabs || root;
  return Math.max(0, Math.round(scrollY + anchor.getBoundingClientRect().top));
}

function captureNormalRows(groups: HTMLElement, keepKeys: Set<string>): CapturedState {
  const rows = new Map<string, CapturedRow>();
  const nonMatchedRows: CapturedState['nonMatchedRows'] = [];
  const removedHeaders: CapturedState['removedHeaders'] = [];
  const scoreHeaderRects = new Map<string, DOMRect>();

  groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden])').forEach(section => {
    const status = section.dataset.listGroup || '';
    const head = section.querySelector<HTMLElement>('.entry-head');
    if (head && inViewport(head.getBoundingClientRect())) {
      const scoreHead = head.querySelector<HTMLElement>('.entry-score-column') || head.children[2] as HTMLElement | undefined;
      if (scoreHead) scoreHeaderRects.set(status, scoreHead.getBoundingClientRect());
      head.querySelectorAll<HTMLElement>('.entry-progress-column, .game-hours-column, .entry-type-column, .game-achievements-column').forEach(cell => {
        const rect = cell.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0) {
          removedHeaders.push({rect, text: cell.textContent?.trim() || ''});
        }
      });
    }
    section.querySelectorAll<HTMLElement>('[data-list-entry]').forEach(node => {
      const rowEl = node.classList.contains('entry-row') ? node : node.querySelector<HTMLElement>('.entry-row');
      if (!rowEl) return;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = node.dataset.listEntry || '';
      if (keepKeys.has(key)) {
        const scoreEl = rowEl.querySelector<HTMLElement>('.entry-score');
        const extraCells: CapturedRow['extraCells'] = [];
        rowEl.querySelectorAll<HTMLElement>('.entry-progress, .entry-type, .game-list-achievements').forEach(cell => {
          const cellRect = cell.getBoundingClientRect();
          if (cellRect.width > 0 && cellRect.height > 0) {
            const text = cell.querySelector('[data-progress-label],[data-game-list-hours],[data-game-list-achievements]')?.textContent?.trim()
              || cell.textContent?.replace('+', '').trim() || '';
            extraCells.push({rect: cellRect, text});
          }
        });
        rows.set(key, {
          rect,
          scoreRect: scoreEl ? scoreEl.getBoundingClientRect() : null,
          extraCells,
        });
      } else if (nonMatchedRows.length < 18) {
        nonMatchedRows.push({rect, html: rowEl.innerHTML, className: rowEl.className});
      }
    });
  });

  return {rows, nonMatchedRows, removedHeaders, scoreHeaderRects};
}

function captureCompareRows(groups: HTMLElement, keepKeys?: Set<string>): CapturedState {
  const rows = new Map<string, CapturedRow>();
  const nonMatchedRows: CapturedState['nonMatchedRows'] = [];
  const removedHeaders: CapturedState['removedHeaders'] = [];
  const scoreHeaderRects = new Map<string, DOMRect>();

  groups.querySelectorAll<HTMLElement>(':scope > [data-compare-group]:not([hidden])').forEach(section => {
    const status = section.dataset.compareGroup || '';
    const head = section.querySelector<HTMLElement>('.compare-head');
    if (head && inViewport(head.getBoundingClientRect())) {
      const targetHead = head.querySelector<HTMLElement>('[data-compare-sort="target"]');
      const viewerHead = head.querySelector<HTMLElement>('[data-compare-sort="viewer"]');
      if (targetHead) scoreHeaderRects.set(status, targetHead.getBoundingClientRect());
      if (viewerHead) {
        const vr = viewerHead.getBoundingClientRect();
        if (vr.width > 0 && vr.height > 0) removedHeaders.push({rect: vr, text: viewerHead.textContent?.trim() || 'You'});
      }
    }
    section.querySelectorAll<HTMLElement>('[data-compare-entry]').forEach(slot => {
      const rowEl = slot.querySelector<HTMLElement>('.compare-row') || slot;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = slot.dataset.compareEntry || '';
      const keep = !keepKeys || keepKeys.has(key);
      if (keep) {
        const targetScore = rowEl.querySelector<HTMLElement>('.compare-score-target');
        const viewerScore = rowEl.querySelector<HTMLElement>('.compare-score-viewer');
        const extraCells: CapturedRow['extraCells'] = [];
        if (viewerScore) {
          const vr = viewerScore.getBoundingClientRect();
          if (vr.width > 0 && vr.height > 0) {
            extraCells.push({rect: vr, text: viewerScore.textContent?.trim() || ''});
          }
        }
        rows.set(key, {
          rect,
          scoreRect: targetScore ? targetScore.getBoundingClientRect() : null,
          extraCells,
        });
      } else if (nonMatchedRows.length < 18) {
        nonMatchedRows.push({rect, html: rowEl.innerHTML, className: rowEl.className});
      }
    });
  });

  return {rows, nonMatchedRows, removedHeaders, scoreHeaderRects};
}

function spawnGhostLayer(groups: HTMLElement): HTMLElement {
  const layer = document.createElement('div');
  layer.className = 'compare-motion-layer';
  layer.setAttribute('aria-hidden', 'true');
  groups.append(layer);
  return layer;
}

function animateDepartingGhosts(
  layer: HTMLElement,
  origin: DOMRect,
  nonMatchedRows: CapturedState['nonMatchedRows'],
  removedCells: {rect: DOMRect; text: string; isHeader?: boolean}[],
) {
  const animations: Animation[] = [];

  for (const item of nonMatchedRows) {
    const ghost = document.createElement('article');
    ghost.className = `${item.className} compare-motion-row-ghost`;
    ghost.innerHTML = item.html;
    ghost.style.left = `${item.rect.left - origin.left}px`;
    ghost.style.top = `${item.rect.top - origin.top}px`;
    ghost.style.width = `${item.rect.width}px`;
    ghost.style.height = `${item.rect.height}px`;
    layer.append(ghost);
    animations.push(ghost.animate(
      [
        {opacity: 1, transform: 'scaleY(1) translateY(0px)'},
        {opacity: 0, transform: 'scaleY(0.24) translateY(-4px)'},
      ],
      {duration: FOLD_DURATION, easing: EASE_IN, fill: 'forwards'},
    ));
  }

  for (const cell of removedCells) {
    if (!cell.text) continue;
    const ghost = document.createElement('span');
    ghost.className = cell.isHeader ? 'compare-motion-cell-ghost is-header' : 'compare-motion-cell-ghost';
    ghost.textContent = cell.text;
    ghost.style.left = `${cell.rect.left - origin.left}px`;
    ghost.style.top = `${cell.rect.top - origin.top}px`;
    ghost.style.width = `${cell.rect.width}px`;
    ghost.style.height = `${cell.rect.height}px`;
    layer.append(ghost);
    animations.push(ghost.animate(
      [
        {opacity: 0.9, transform: 'translateX(0px)'},
        {opacity: 0, transform: 'translateX(12px)'},
      ],
      {duration: FOLD_DURATION, easing: EASE_IN, fill: 'forwards'},
    ));
  }

  return animations;
}

let editorListenerBound = false;
function bindViewerScoreSync() {
  if (editorListenerBound) return;
  editorListenerBound = true;
  const sync = (title: {id?: number; type?: string; entry?: {score?: number | null} | null}) => {
    if (!title?.id) return;
    const domain: CompareDomain = title.type === 'game' ? 'game' : 'screen';
    updateViewerCompareScore(
      document.body.dataset.cacheUser,
      domain,
      title.id,
      title.entry?.score ?? null,
      Boolean(title.entry),
    );
  };
  document.addEventListener('anylist:editor-state', event => sync((event as CustomEvent).detail));
  document.addEventListener('anylist:editor-committed', event => sync((event as CustomEvent).detail?.title));
}

export function mountProfileCompare(host: CompareHost) {
  bindViewerScoreSync();
  const {root, panel, signal, domain, scope, endpoint} = host;
  const button = root.querySelector<HTMLButtonElement>('[data-profile-compare]');
  const groups = root.querySelector<HTMLElement>('#entry-groups');
  const toolbar = root.querySelector<HTMLElement>('.list-toolbar');
  const emptyEl = root.querySelector<HTMLElement>('#list-empty');
  const listContent = root.querySelector<HTMLElement>('.list-content');
  if (!button || !groups || !toolbar || !listContent || button.dataset.compareMounted) return;
  button.dataset.compareMounted = 'yes';

  const username = button.dataset.compareUsername || '';
  const liveRegion = toolbar.querySelector<HTMLElement>('[aria-live]');

  let active = false;
  let showAll = false;
  let sort: CompareSort = 'target';
  let viewerColor = document.body.dataset.themeViewerColor || '#3db4f2';
  let serverFallback = false;
  let viewerScores: Map<number, number> | null = null;
  let selection: CompareSelection | null = null;
  let serverRowsById = new Map<number, ServerCompareRow>();

  const compareSections = new Map<string, {section: HTMLElement; windowEl: HTMLElement; renderedSlice: string}>();
  let compareEmptyEl: HTMLElement | null = null;
  let activeMotionLayer: HTMLElement | null = null;
  let fetchController: AbortController | null = null;
  let rowFetchController: AbortController | null = null;
  const rowFlights = new Set<number>();
  let renderFrame = 0;

  // Build Shared | All segmented switch directly inside .list-toolbar so desktop & mobile share one clean control.
  const scopeSwitch = document.createElement('div');
  scopeSwitch.className = 'compare-mode-switch';
  scopeSwitch.setAttribute('role', 'radiogroup');
  scopeSwitch.setAttribute('aria-label', 'Comparison scope');
  scopeSwitch.hidden = true;
  scopeSwitch.innerHTML = `
    <button type="button" role="radio" data-compare-scope-btn="shared" aria-checked="true">Shared</button>
    <button type="button" role="radio" data-compare-scope-btn="all" aria-checked="false">All</button>
  `;
  toolbar.insertBefore(scopeSwitch, button);

  // Build viewport-fixed mobile compare FAB (above nav) + bottom-right red X cancel button (replaces nav while comparing).
  const compareIconMarkup = button.querySelector<HTMLElement>('[data-compare-icon="enter"]')?.outerHTML || '';
  const closeIconMarkup = button.querySelector<HTMLElement>('[data-compare-icon="exit"]')?.outerHTML || '';
  const mobilePortal = document.createElement('div');
  mobilePortal.className = 'mobile-compare-portal';
  mobilePortal.dataset.mobileComparePortal = 'true';
  mobilePortal.hidden = !panelActive(panel);
  mobilePortal.innerHTML = `
    <button type="button" class="mobile-compare-fab" data-mobile-compare-enter aria-label="Compare scores" title="Compare scores">${compareIconMarkup}</button>
    <button type="button" class="mobile-compare-cancel" data-mobile-compare-exit aria-label="Exit compare" title="Exit compare" hidden>${closeIconMarkup}</button>
  `;
  document.body.append(mobilePortal);
  const mobileEnterBtn = mobilePortal.querySelector<HTMLButtonElement>('[data-mobile-compare-enter]')!;
  const mobileExitBtn = mobilePortal.querySelector<HTMLButtonElement>('[data-mobile-compare-exit]')!;

  const getTargetColor = () => document.body.dataset.themeOwnerColor || '#3db4f2';
  const getViewerDisplayColor = () => {
    const target = getTargetColor();
    return viewerColor.toLowerCase() === target.toLowerCase()
      ? `color-mix(in srgb, ${viewerColor} 62%, white)`
      : viewerColor;
  };

  const syncControlStates = () => {
    const labelEl = button.querySelector<HTMLElement>('[data-compare-label]');
    if (labelEl) labelEl.textContent = active ? 'Exit compare' : 'Compare';
    button.dataset.compareActive = active ? 'true' : 'false';
    button.setAttribute('aria-label', active ? 'Exit compare' : `Compare scores with ${username}`);
    scopeSwitch.hidden = !active;
    scopeSwitch.querySelectorAll<HTMLButtonElement>('[data-compare-scope-btn]').forEach(btn => {
      btn.setAttribute('aria-checked', String((btn.dataset.compareScopeBtn === 'all') === showAll));
    });
    mobileEnterBtn.hidden = active;
    mobileExitBtn.hidden = !active;
    const portalVisible = panelActive(panel);
    mobilePortal.hidden = !portalVisible;
    document.body.dataset.profileCompareActive = active && portalVisible ? 'true' : 'false';
    if (active) {
      listContent.style.setProperty('--compare-target', getTargetColor());
      listContent.style.setProperty('--compare-viewer', getViewerDisplayColor());
      // Close mobile navigation popover if it happened to be open when entering compare.
      const navPanel = document.querySelector<HTMLElement>('.mobile-navigation-panel');
      if (navPanel?.matches(':popover-open')) {
        try { navPanel.hidePopover(); } catch { /* ignore */ }
      }
    }
  };

  const readActiveFilters = () => {
    const form = root.querySelector<HTMLFormElement>('[data-list-filter-form]');
    if (form) {
      const data = new FormData(form);
      const status = String(data.get('status') ?? '').trim();
      const q = String(data.get('q') ?? '').trim();
      const genre = String(data.get('genre') ?? '').trim();
      const year = String(data.get('year') ?? '').trim();
      const favorites = String(data.get('favorites') ?? '') === 'true' || root.dataset.favorites === 'true';
      return {
        status: status && status !== 'all' ? status : '',
        q,
        genre,
        year: year && year !== '0' ? year : '',
        favorites,
      };
    }
    const params = new URLSearchParams(location.search);
    return {
      status: params.get('status') || '',
      q: params.get('q') || '',
      genre: params.get('genre') || '',
      year: params.get('year') || '',
      favorites: params.has('favorites'),
    };
  };

  const cleanupMotionLayer = () => {
    activeMotionLayer?.remove();
    activeMotionLayer = null;
  };

  const setLoading = (loading: boolean) => {
    button.toggleAttribute('data-compare-loading', loading);
    mobileEnterBtn.toggleAttribute('data-compare-loading', loading);
    groups.toggleAttribute('aria-busy', loading);
  };

  const resolveRowVisual = (entry: CompareEntry) => {
    const state = host.getState(entry.id);
    const fallback = serverRowsById.get(entry.id);
    const id = state?.id ?? fallback?.id ?? entry.id;
    const title = state?.title ?? fallback?.title ?? entry.title;
    const rawArt = domain === 'game'
      ? (state?.image_url ?? fallback?.image_url ?? '')
      : (state?.poster ?? fallback?.poster ?? '');
    const favorite = Boolean(state?.favorite ?? fallback?.favorite ?? entry.favorite);
    return {id, title, rawArt, favorite, hydrated: Boolean(state || fallback)};
  };

  const buildRowHtml = (entry: CompareEntry, index: number, rowHeight: number, eager: boolean) => {
    const {id, title, rawArt, favorite, hydrated} = resolveRowVisual(entry);
    const artwork = rawArt ? artworkFor(rawArt, domain) : null;
    const href = domain === 'game' ? `/games/${id}` : `/title/${id}`;
    const targetScore = scoreLabel(entry.score);
    const myScore = scoreLabel(entry.compareScore);
    const coverHtml = artwork?.src
      ? `<img class="entry-cover" src="${escapeHtml(artwork.src)}"${artwork.srcset ? ` srcset="${escapeHtml(artwork.srcset)}" sizes="${escapeHtml(artwork.sizes || '42px')}"` : ''} alt="" loading="${eager ? 'eager' : 'lazy'}" decoding="${eager ? 'sync' : 'async'}"/>`
      : hydrated
        ? '<span class="entry-cover"></span>'
        : '<span class="entry-cover compare-cover-pending loading-surface" aria-hidden="true"></span>';
    const heartHtml = favorite
      ? `<span class="row-favorite" aria-label="Favorite"><span class="ui-icon">${HEART_SVG}</span></span>`
      : '';
    return `<div class="compare-entry-slot" data-compare-entry="${entry.id}" style="--list-row:${index};transform:translateY(${index * rowHeight}px)">
      <article class="compare-row" data-compare-row>
        <div class="entry-thumbnail"${rawArt ? ` data-preview-src="${escapeHtml(rawArt)}" data-artwork-path="${escapeHtml(rawArt)}"` : ''}>${coverHtml}</div>
        <div class="compare-title">
          <div class="list-title-main">
            <a class="entry-title-link" href="${href}">${escapeHtml(title)}${heartHtml}</a>
          </div>
        </div>
        <span class="compare-score compare-score-target" aria-label="${escapeHtml(username)} score">${escapeHtml(targetScore)}</span>
        <span class="compare-score compare-score-viewer" aria-label="Your score">${escapeHtml(myScore)}</span>
      </article>
    </div>`;
  };

  const ensureCompareEmpty = () => {
    if (compareEmptyEl) return compareEmptyEl;
    const el = document.createElement('div');
    el.className = 'empty-state compare-empty-state';
    el.hidden = true;
    el.innerHTML = `
      <h2 data-compare-empty-title></h2>
      <p data-compare-empty-body></p>
      <button type="button" class="button-primary compare-show-all-btn" data-compare-empty-action hidden>Show all entries</button>
    `;
    el.querySelector<HTMLButtonElement>('[data-compare-empty-action]')!.addEventListener('click', () => {
      if (showAll) return;
      showAll = true;
      syncControlStates();
      void refreshCompare('update');
    }, {signal});
    listContent.append(el);
    compareEmptyEl = el;
    return el;
  };

  const syncHeaderSortStates = () => {
    for (const {section} of compareSections.values()) {
      const targetCell = section.querySelector<HTMLElement>('.compare-head-target');
      const viewerCell = section.querySelector<HTMLElement>('.compare-head-viewer');
      const targetBtn = section.querySelector<HTMLButtonElement>('[data-compare-sort="target"]');
      const viewerBtn = section.querySelector<HTMLButtonElement>('[data-compare-sort="viewer"]');
      if (sort === 'target') {
        targetCell?.setAttribute('aria-sort', 'descending');
        viewerCell?.removeAttribute('aria-sort');
      } else {
        viewerCell?.setAttribute('aria-sort', 'descending');
        targetCell?.removeAttribute('aria-sort');
      }
      targetBtn?.setAttribute('aria-pressed', String(sort === 'target'));
      viewerBtn?.setAttribute('aria-pressed', String(sort === 'viewer'));
    }
  };

  const ensureCompareSections = () => {
    const statuses = host.getStatuses();
    const wantedStatuses = new Set(statuses.map(([status]) => status));
    for (const [status, entry] of compareSections) {
      if (!wantedStatuses.has(status)) {
        entry.section.remove();
        compareSections.delete(status);
      }
    }
    for (const [status, label] of statuses) {
      let existing = compareSections.get(status);
      if (!existing) {
        const section = document.createElement('section');
        section.className = 'status-section compare-section';
        section.dataset.compareGroup = status;
        section.innerHTML = `
          <h2>${escapeHtml(label)}</h2>
          <div class="entry-table compare-table">
            <div class="compare-head">
              <span class="compare-cover-col" aria-hidden="true"></span>
              <span class="compare-title-col">Title</span>
              <span class="compare-head-cell compare-head-target">
                <button type="button" class="compare-sort-btn compare-sort-target" data-compare-sort="target" aria-description="Sortable" title="Sort by ${escapeHtml(username)}'s score">
                  <span class="compare-color-dot" aria-hidden="true"></span>
                  <span class="compare-sort-name">${escapeHtml(username || 'Their')}</span>
                  <span class="compare-sort-caret" aria-hidden="true">${SORT_CARET_SVG}</span>
                </button>
              </span>
              <span class="compare-head-cell compare-head-viewer">
                <button type="button" class="compare-sort-btn compare-sort-viewer" data-compare-sort="viewer" aria-description="Sortable" title="Sort by your score">
                  <span class="compare-color-dot" aria-hidden="true"></span>
                  <span class="compare-sort-name">You</span>
                  <span class="compare-sort-caret" aria-hidden="true">${SORT_CARET_SVG}</span>
                </button>
              </span>
            </div>
            <div class="compare-list-window" data-compare-window="${escapeHtml(status)}"></div>
          </div>
        `;
        section.querySelectorAll<HTMLButtonElement>('[data-compare-sort]').forEach(sortBtn => {
          sortBtn.addEventListener('click', () => {
            const nextSort: CompareSort = sortBtn.dataset.compareSort === 'viewer' ? 'viewer' : 'target';
            if (nextSort === sort) return;
            sort = nextSort;
            void refreshCompare('update');
          }, {signal});
        });
        const windowEl = section.querySelector<HTMLElement>('[data-compare-window]')!;
        existing = {section, windowEl, renderedSlice: ''};
        compareSections.set(status, existing);
      } else {
        const heading = existing.section.querySelector('h2');
        if (heading && heading.textContent !== label) heading.textContent = label;
      }
      groups.append(existing.section);
    }
    syncHeaderSortStates();
  };

  const fetchMissingRows = async (ids: number[], readSignal: AbortSignal) => {
    const missing = ids.filter(id => !host.getState(id) && !serverRowsById.has(id) && !rowFlights.has(id));
    if (!missing.length) return;
    const chunks: number[][] = [];
    for (let i = 0; i < missing.length; i += ROW_BATCH_LIMIT) {
      chunks.push(missing.slice(i, i + ROW_BATCH_LIMIT));
    }
    missing.forEach(id => rowFlights.add(id));
    try {
      await Promise.all(chunks.map(async chunk => {
        const params = new URLSearchParams();
        chunk.forEach(id => params.append('ids', String(id)));
        const response = await fetch(`${endpoint}/rows?${params}`, {
          cache: 'no-store',
          signal: AbortSignal.any([readSignal, AbortSignal.timeout(15_000)]),
        });
        if (!response.ok) return;
        const incoming = await response.json() as ListState[];
        if (readSignal.aborted) return;
        for (const state of incoming) host.rememberState(state);
      }));
    } catch {
      /* Hydration failure leaves titles & scores intact and retries on next scroll. */
    } finally {
      missing.forEach(id => rowFlights.delete(id));
    }
  };

  const preloadVisibleCovers = async (entries: CompareEntry[], readSignal: AbortSignal) => {
    const decoders: Promise<unknown>[] = [];
    for (const entry of entries.slice(0, 16)) {
      const {rawArt} = resolveRowVisual(entry);
      if (!rawArt) continue;
      const artwork = artworkFor(rawArt, domain);
      if (!artwork?.src) continue;
      const img = new Image();
      if (artwork.srcset) img.srcset = artwork.srcset;
      if (artwork.sizes) img.sizes = artwork.sizes;
      img.src = artwork.src;
      if (img.complete && img.naturalWidth > 0) continue;
      decoders.push(img.decode().catch(() => {}));
    }
    if (!decoders.length || readSignal.aborted) return;
    await Promise.race([
      Promise.allSettled(decoders),
      new Promise<void>(resolve => {
        const timer = setTimeout(resolve, PRELOAD_TIMEOUT_MS);
        readSignal.addEventListener('abort', () => { clearTimeout(timer); resolve(); }, {once: true});
      }),
    ]);
  };

  const demandVisibleRows = (neededIds: number[]) => {
    const missing = neededIds.filter(id => !host.getState(id) && !serverRowsById.has(id) && !rowFlights.has(id));
    if (!missing.length || !active || signal.aborted) return;
    rowFetchController?.abort();
    rowFetchController = new AbortController();
    const readSignal = AbortSignal.any([signal, rowFetchController.signal]);
    void fetchMissingRows(missing.slice(0, ROW_BATCH_LIMIT), readSignal).then(() => {
      if (!readSignal.aborted && active) paintVisibleWindows(true);
    });
  };

  const paintVisibleWindows = (force = false) => {
    renderFrame = 0;
    if (!active || !selection) return;
    const rowHeight = readRowHeight(root);
    const overscan = 10;
    const missingVisible: number[] = [];

    for (const [status, holder] of compareSections) {
      const bucket = selection.groups.get(status) || [];
      holder.section.hidden = bucket.length === 0;
      if (!bucket.length) {
        if (holder.renderedSlice !== '') {
          holder.windowEl.replaceChildren();
          holder.windowEl.style.height = '0px';
          holder.renderedSlice = '';
        }
        continue;
      }
      holder.windowEl.style.height = `${bucket.length * rowHeight}px`;
      const rect = holder.windowEl.getBoundingClientRect();
      const start = Math.max(0, Math.floor(-rect.top / rowHeight) - overscan);
      const visibleCount = Math.ceil(innerHeight / rowHeight) + overscan * 2;
      const end = Math.min(bucket.length, start + visibleCount);
      if (rect.bottom < -rowHeight * overscan || rect.top > innerHeight + rowHeight * overscan) {
        if (holder.renderedSlice !== 'offscreen') {
          holder.windowEl.replaceChildren();
          holder.renderedSlice = 'offscreen';
        }
        continue;
      }
      const sliceKey = `${start}:${end}:${rowHeight}:${bucket.length}:${sort}:${showAll}`;
      if (!force && sliceKey === holder.renderedSlice) continue;
      holder.renderedSlice = sliceKey;
      const chunks: string[] = [];
      for (let i = start; i < end; i++) {
        const entry = bucket[i];
        if (!host.getState(entry.id) && !serverRowsById.has(entry.id)) missingVisible.push(entry.id);
        const eager = rect.top + i * rowHeight < innerHeight + rowHeight * 2;
        chunks.push(buildRowHtml(entry, i, rowHeight, eager));
      }
      holder.windowEl.innerHTML = chunks.join('');
    }

    host.refreshCoverPreview();
    if (missingVisible.length) demandVisibleRows(missingVisible);
  };

  const schedulePaint = () => {
    if (!active || renderFrame || signal.aborted) return;
    renderFrame = requestAnimationFrame(() => paintVisibleWindows(false));
  };

  const runEnterOrUpdateMotion = (before: CapturedState, mode: 'enter' | 'update', scrolledToTop: boolean) => {
    if (prefersReducedMotion()) return;
    cleanupMotionLayer();

    if (scrolledToTop) {
      groups.querySelectorAll<HTMLElement>(':scope > [data-compare-group]:not([hidden])').forEach((section, index) => {
        if (!inViewport(section.getBoundingClientRect())) return;
        section.animate(
          [
            {opacity: 0, transform: 'translateY(10px)'},
            {opacity: 1, transform: 'translateY(0px)'},
          ],
          {duration: 240, delay: Math.min(index * 35, 105), easing: EASE_OUT, fill: 'backwards'},
        );
      });
      return;
    }

    const origin = groups.getBoundingClientRect();
    const layer = spawnGhostLayer(groups);
    activeMotionLayer = layer;
    const animations: Animation[] = [];

    const removedCells: {rect: DOMRect; text: string; isHeader?: boolean}[] = [
      ...before.removedHeaders.map(header => ({...header, isHeader: true})),
    ];
    if (mode === 'enter') {
      for (const captured of before.rows.values()) {
        for (const extra of captured.extraCells) removedCells.push({rect: extra.rect, text: extra.text});
      }
    }
    animations.push(...animateDepartingGhosts(layer, origin, before.nonMatchedRows, removedCells));

    if (mode === 'enter') {
      groups.querySelectorAll<HTMLElement>(':scope > [data-compare-group]:not([hidden])').forEach(section => {
        const status = section.dataset.compareGroup || '';
        const head = section.querySelector<HTMLElement>('.compare-head');
        if (!head || !inViewport(head.getBoundingClientRect())) return;
        const targetHead = head.querySelector<HTMLElement>('[data-compare-sort="target"]');
        const viewerHead = head.querySelector<HTMLElement>('[data-compare-sort="viewer"]');
        const prevScoreHeader = before.scoreHeaderRects.get(status);
        if (targetHead && prevScoreHeader) {
          const dx = prevScoreHeader.left - targetHead.getBoundingClientRect().left;
          if (Math.abs(dx) > 1 && Math.abs(dx) < 420) {
            animations.push(targetHead.animate(
              [{transform: `translateX(${dx}px)`}, {transform: 'translateX(0px)'}],
              {duration: COMPARE_DURATION, easing: EASE_OUT},
            ));
          }
        }
        if (viewerHead) {
          animations.push(viewerHead.animate(
            [{opacity: 0, transform: 'translateX(12px)'}, {opacity: 1, transform: 'translateX(0px)'}],
            {duration: COMPARE_DURATION, delay: 35, easing: EASE_OUT, fill: 'backwards'},
          ));
        }
      });
    }

    let newlyEntered = 0;
    groups.querySelectorAll<HTMLElement>(':scope > [data-compare-group]:not([hidden]) [data-compare-entry]').forEach(slot => {
      const rowEl = slot.querySelector<HTMLElement>('.compare-row');
      if (!rowEl) return;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = slot.dataset.compareEntry || '';
      const prev = before.rows.get(key);
      if (prev) {
        const dy = prev.rect.top - rect.top;
        if (Math.abs(dy) > 1 && Math.abs(dy) < innerHeight * 1.4) {
          animations.push(rowEl.animate(
            [{transform: `translateY(${dy}px)`}, {transform: 'translateY(0px)'}],
            {duration: COMPARE_DURATION, easing: EASE_OUT},
          ));
        }
        if (mode === 'enter') {
          const targetCell = rowEl.querySelector<HTMLElement>('.compare-score-target');
          const viewerCell = rowEl.querySelector<HTMLElement>('.compare-score-viewer');
          if (targetCell && prev.scoreRect) {
            const dx = prev.scoreRect.left - targetCell.getBoundingClientRect().left;
            if (Math.abs(dx) > 1 && Math.abs(dx) < 420) {
              animations.push(targetCell.animate(
                [{transform: `translateX(${dx}px)`}, {transform: 'translateX(0px)'}],
                {duration: COMPARE_DURATION, easing: EASE_OUT},
              ));
            }
          }
          if (viewerCell) {
            animations.push(viewerCell.animate(
              [{opacity: 0, transform: 'translateX(12px)'}, {opacity: 1, transform: 'translateX(0px)'}],
              {duration: COMPARE_DURATION, delay: 40, easing: EASE_OUT, fill: 'backwards'},
            ));
          }
        }
      } else {
        const stagger = Math.min(newlyEntered * 14, 110);
        newlyEntered++;
        animations.push(rowEl.animate(
          [
            {opacity: 0, transform: 'translateY(8px)'},
            {opacity: 1, transform: 'translateY(0px)'},
          ],
          {duration: COMPARE_DURATION, delay: stagger, easing: EASE_OUT, fill: 'backwards'},
        ));
      }
    });

    Promise.allSettled(animations.map(anim => anim.finished)).then(() => {
      if (activeMotionLayer === layer) cleanupMotionLayer();
    });
  };

  const runExitMotion = (before: CapturedState) => {
    cleanupMotionLayer();
    if (prefersReducedMotion()) return;
    const origin = groups.getBoundingClientRect();
    const layer = spawnGhostLayer(groups);
    activeMotionLayer = layer;
    const animations: Animation[] = [];

    const removedCells: {rect: DOMRect; text: string; isHeader?: boolean}[] = [
      ...before.removedHeaders.map(header => ({...header, isHeader: true})),
    ];
    for (const captured of before.rows.values()) {
      for (const extra of captured.extraCells) removedCells.push({rect: extra.rect, text: extra.text});
    }
    animations.push(...animateDepartingGhosts(layer, origin, before.nonMatchedRows, removedCells));

    groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden])').forEach(section => {
      const status = section.dataset.listGroup || '';
      const head = section.querySelector<HTMLElement>('.entry-head');
      if (head && inViewport(head.getBoundingClientRect())) {
        const scoreHead = head.querySelector<HTMLElement>('.entry-score-column') || head.children[2] as HTMLElement | undefined;
        const prevScoreHeader = before.scoreHeaderRects.get(status);
        if (scoreHead && prevScoreHeader) {
          const dx = prevScoreHeader.left - scoreHead.getBoundingClientRect().left;
          if (Math.abs(dx) > 1 && Math.abs(dx) < 420) {
            animations.push(scoreHead.animate(
              [{transform: `translateX(${dx}px)`}, {transform: 'translateX(0px)'}],
              {duration: COMPARE_DURATION, easing: EASE_OUT},
            ));
          }
        }
        head.querySelectorAll<HTMLElement>('.entry-progress-column, .game-hours-column, .entry-type-column, .game-achievements-column').forEach(cell => {
          animations.push(cell.animate(
            [{opacity: 0, transform: 'translateX(-10px)'}, {opacity: 1, transform: 'translateX(0px)'}],
            {duration: COMPARE_DURATION, delay: 35, easing: EASE_OUT, fill: 'backwards'},
          ));
        });
      }
    });

    let returningCount = 0;
    groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden]) [data-list-entry]').forEach(node => {
      const rowEl = node.classList.contains('entry-row') ? node : node.querySelector<HTMLElement>('.entry-row');
      if (!rowEl) return;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = node.dataset.listEntry || '';
      const prev = before.rows.get(key);
      if (prev) {
        const dy = prev.rect.top - rect.top;
        if (Math.abs(dy) > 1 && Math.abs(dy) < innerHeight * 1.4) {
          animations.push(rowEl.animate(
            [{transform: `translateY(${dy}px)`}, {transform: 'translateY(0px)'}],
            {duration: COMPARE_DURATION, easing: EASE_OUT},
          ));
        }
        const scoreCell = rowEl.querySelector<HTMLElement>('.entry-score');
        if (scoreCell && prev.scoreRect) {
          const dx = prev.scoreRect.left - scoreCell.getBoundingClientRect().left;
          if (Math.abs(dx) > 1 && Math.abs(dx) < 420) {
            animations.push(scoreCell.animate(
              [{transform: `translateX(${dx}px)`}, {transform: 'translateX(0px)'}],
              {duration: COMPARE_DURATION, easing: EASE_OUT},
            ));
          }
        }
        rowEl.querySelectorAll<HTMLElement>('.entry-progress, .entry-type, .game-list-achievements').forEach(cell => {
          animations.push(cell.animate(
            [{opacity: 0, transform: 'translateX(-10px)'}, {opacity: 1, transform: 'translateX(0px)'}],
            {duration: COMPARE_DURATION, delay: 40, easing: EASE_OUT, fill: 'backwards'},
          ));
        });
      } else {
        const stagger = Math.min(returningCount * 12, 100);
        returningCount++;
        animations.push(rowEl.animate(
          [
            {opacity: 0, transform: 'translateY(6px)'},
            {opacity: 1, transform: 'translateY(0px)'},
          ],
          {duration: COMPARE_DURATION, delay: stagger, easing: EASE_OUT, fill: 'backwards'},
        ));
      }
    });

    Promise.allSettled(animations.map(anim => anim.finished)).then(() => {
      if (activeMotionLayer === layer) cleanupMotionLayer();
    });
  };

  const ensureLocalIndexes = async (readSignal: AbortSignal): Promise<{target: ListIndexResponse; viewer: Map<number, number>} | null> => {
    const viewerUserId = document.body.dataset.cacheUser;
    const viewerUsername = document.body.dataset.cacheUsername;
    if (!viewerUserId || viewerUserId === 'anonymous' || !viewerUsername) return null;

    let targetSnap = host.getIndexSnapshot();
    const targetHasScores = Boolean(
      targetSnap?.complete && (
        !targetSnap.title_filters_only ||
        targetSnap.results.every(row => host.getState(row[0]) !== undefined)
      ),
    );
    let cachedViewer = viewerScores || readViewerCompareScores(viewerUserId, domain, scope, profileRefreshAge);

    const tasks: Promise<void>[] = [];
    if (!targetHasScores) {
      tasks.push((async () => {
        const res = await fetch(`${endpoint}/index`, {
          cache: 'no-store',
          signal: AbortSignal.any([readSignal, AbortSignal.timeout(15_000)]),
        });
        if (!res.ok) throw new Error('Target index unavailable');
        const incoming = await res.json() as ListIndexResponse;
        if (!incoming.complete) { serverFallback = true; return; }
        host.publishTargetIndex(incoming);
        targetSnap = incoming;
      })());
    }
    if (!cachedViewer) {
      const viewerEndpoint = domain === 'game'
        ? `/api/proxy/tracking/games/users/${encodeURIComponent(viewerUsername)}/index`
        : `/api/proxy/tracking/profile/${encodeURIComponent(viewerUsername)}/${scope}/index`;
      tasks.push((async () => {
        const res = await fetch(viewerEndpoint, {
          cache: 'no-store',
          signal: AbortSignal.any([readSignal, AbortSignal.timeout(15_000)]),
        });
        if (!res.ok) throw new Error('Viewer index unavailable');
        const incoming = await res.json() as ListIndexResponse;
        if (!incoming.complete) { serverFallback = true; return; }
        publishViewerCompareIndex(viewerUserId, domain, scope, incoming);
        cachedViewer = extractViewerScores(incoming.results);
      })());
    }

    if (tasks.length) await Promise.all(tasks);
    if (readSignal.aborted || serverFallback || !targetSnap?.complete || !cachedViewer) return null;
    viewerScores = cachedViewer;
    return {target: targetSnap, viewer: cachedViewer};
  };

  const fetchServerCompare = async (readSignal: AbortSignal): Promise<CompareSelection> => {
    const encodedUser = encodeURIComponent(username);
    const compareUrl = domain === 'game'
      ? `/api/proxy/tracking/games/users/${encodedUser}/compare`
      : `/api/proxy/tracking/profile/${encodedUser}/${scope}/compare`;
    const filters = readActiveFilters();
    const params = new URLSearchParams({show_all: String(showAll), sort});
    if (filters.status) params.set('status', filters.status);
    if (filters.q) params.set('q', filters.q);
    if (filters.genre) params.set('genre', filters.genre);
    if (filters.year) params.set('year', filters.year);
    if (filters.favorites) params.set('favorites', 'true');

    const response = await fetch(`${compareUrl}?${params}`, {
      cache: 'no-store',
      signal: AbortSignal.any([readSignal, AbortSignal.timeout(15_000)]),
    });
    if (!response.ok) throw new Error('Comparison unavailable');
    const payload = await response.json() as {
      results?: ServerCompareRow[];
      viewer_profile_color?: string;
      status_counts?: Record<string, number>;
      group_counts?: Record<string, number>;
    };
    if (payload.viewer_profile_color) viewerColor = payload.viewer_profile_color;
    const statuses = host.getStatuses();
    const groupsMap = new Map<string, CompareEntry[]>();
    for (const [status] of statuses) groupsMap.set(status, []);
    const orderedIds: number[] = [];
    serverRowsById = new Map();

    for (const [rank, row] of (payload.results || []).entries()) {
      const id = Number(row.list_id ?? row.id);
      serverRowsById.set(id, row);
      const st = row.status || statuses[0]?.[0] || '';
      let bucket = groupsMap.get(st);
      if (!bucket) { bucket = []; groupsMap.set(st, bucket); }
      bucket.push({
        id,
        status: st,
        score: row.score ?? null,
        compareScore: row.compare_score ?? null,
        title: row.title || '',
        year: row.year ?? null,
        genres: [],
        favorite: Boolean(row.favorite),
        rank,
        base: null,
      });
      orderedIds.push(id);
    }

    const groupCounts: Record<string, number> = payload.group_counts || {};
    if (!Object.keys(groupCounts).length) {
      for (const [status, bucket] of groupsMap) if (bucket.length) groupCounts[status] = bucket.length;
    }
    return {
      groups: groupsMap,
      total: orderedIds.length,
      statusCounts: payload.status_counts || groupCounts,
      groupCounts,
      orderedIds,
    };
  };

  const refreshCompare = async (mode: 'enter' | 'update') => {
    fetchController?.abort();
    rowFetchController?.abort();
    const currentFetch = new AbortController();
    fetchController = currentFetch;
    const readSignal = AbortSignal.any([signal, currentFetch.signal]);

    setLoading(true);
    try {
      const filters = readActiveFilters();
      const needsServer = serverFallback || /[^\x00-\x7f]/.test(filters.q);
      let nextSelection: CompareSelection | null = null;

      if (!needsServer) {
        const localData = await ensureLocalIndexes(readSignal);
        if (readSignal.aborted || !active) return;
        if (localData) {
          serverRowsById.clear();
          nextSelection = selectCompareGroups(
            localData.target.results,
            host.getStatuses(),
            localData.viewer,
            {...filters, showAll, sort},
            localData.target.title_filters_only ? (id => host.getState(id)?.score ?? null) : undefined,
          );
        }
      }
      if (!nextSelection) {
        nextSelection = await fetchServerCompare(readSignal);
        if (readSignal.aborted || !active) return;
      }

      // Hydrate the first viewport's missing rows and pre-decode covers BEFORE swapping the DOM.
      const initialIds = nextSelection.orderedIds.slice(0, 24);
      if (initialIds.length) {
        await fetchMissingRows(initialIds, readSignal);
        if (readSignal.aborted || !active) return;
        const firstEntries: CompareEntry[] = [];
        for (const bucket of nextSelection.groups.values()) {
          for (const item of bucket) {
            firstEntries.push(item);
            if (firstEntries.length >= 16) break;
          }
          if (firstEntries.length >= 16) break;
        }
        await preloadVisibleCovers(firstEntries, readSignal);
        if (readSignal.aborted || !active) return;
      }

      const rowHeight = readRowHeight(root);
      const nonEmptyGroups = [...nextSelection.groups.values()].filter(bucket => bucket.length > 0).length;
      const estimatedHeight = nextSelection.total * rowHeight + nonEmptyGroups * 110;
      const listTop = listTopPosition(root);
      const willScrollToTop = mode === 'enter' && shouldScrollToListTop(scrollY, listTop, estimatedHeight, innerHeight);

      const nextKeys = new Set(nextSelection.orderedIds.map(String));
      const before = willScrollToTop
        ? {rows: new Map(), nonMatchedRows: [], removedHeaders: [], scoreHeaderRects: new Map()}
        : mode === 'enter'
          ? captureNormalRows(groups, nextKeys)
          : captureCompareRows(groups, nextKeys);

      selection = nextSelection;

      if (mode === 'enter') {
        host.setCompareActive(true);
        groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]').forEach(section => { section.hidden = true; });
        if (emptyEl) emptyEl.hidden = true;
      }

      ensureCompareSections();
      syncControlStates();
      host.setStatusCounts(selection.statusCounts);

      const emptyState = ensureCompareEmpty();
      const isEmpty = selection.total === 0;
      root.dataset.compareEmpty = isEmpty ? 'true' : 'false';
      emptyState.hidden = !isEmpty;
      if (isEmpty) {
        emptyState.querySelector<HTMLElement>('[data-compare-empty-title]')!.textContent =
          showAll ? 'No matching titles' : 'No shared rated titles';
        emptyState.querySelector<HTMLElement>('[data-compare-empty-body]')!.textContent =
          showAll
            ? 'Try a different search or filter.'
            : 'No entries in this view have scores from both profiles yet.';
        emptyState.querySelector<HTMLButtonElement>('[data-compare-empty-action]')!.hidden = showAll;
      }

      if (willScrollToTop) window.scrollTo(0, listTop);
      paintVisibleWindows(true);
      runEnterOrUpdateMotion(before, mode, willScrollToTop);

      if (liveRegion) {
        const sortName = sort === 'viewer' ? 'your score' : `${username}'s score`;
        liveRegion.textContent = `${selection.total} compared ${selection.total === 1 ? 'entry' : 'entries'}, sorted by ${sortName}`;
      }
    } catch (err) {
      if ((err as Error)?.name === 'AbortError' || readSignal.aborted) return;
      if (mode === 'enter') {
        active = false;
        host.setCompareActive(false);
        syncControlStates();
        return;
      }
      const emptyState = ensureCompareEmpty();
      root.dataset.compareEmpty = 'true';
      emptyState.hidden = false;
      emptyState.querySelector<HTMLElement>('[data-compare-empty-title]')!.textContent = 'Comparison unavailable';
      emptyState.querySelector<HTMLElement>('[data-compare-empty-body]')!.textContent = 'Please try again in a moment.';
      emptyState.querySelector<HTMLButtonElement>('[data-compare-empty-action]')!.hidden = true;
    } finally {
      if (fetchController === currentFetch) setLoading(false);
    }
  };

  const open = () => {
    if (active) return;
    active = true;
    syncControlStates();
    void refreshCompare('enter');
  };

  const close = (restoreMotion = true) => {
    if (!active) return;
    active = false;
    fetchController?.abort();
    rowFetchController?.abort();
    setLoading(false);

    const visibleCompare = restoreMotion ? captureCompareRows(groups) : null;
    for (const {section} of compareSections.values()) section.remove();
    compareSections.clear();
    if (compareEmptyEl) compareEmptyEl.hidden = true;
    delete root.dataset.compareEmpty;
    selection = null;
    serverRowsById.clear();

    host.setStatusCounts(null);
    host.setCompareActive(false);
    syncControlStates();

    if (visibleCompare) {
      const restoredIds = new Set(
        [...groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden]) [data-list-entry]')]
          .map(node => node.dataset.listEntry || ''),
      );
      const keepRows = new Map<string, CapturedRow>();
      const exitingRows: CapturedState['nonMatchedRows'] = [...visibleCompare.nonMatchedRows];
      for (const [key, data] of visibleCompare.rows) {
        if (restoredIds.has(key)) keepRows.set(key, data);
        else exitingRows.push({rect: data.rect, html: '', className: 'compare-row'});
      }
      // The list renderer restores its virtualized rows as part of
      // setCompareActive(false). Wait one frame before measuring them so the
      // exit FLIP animation starts from the actual list geometry. Measuring in
      // the same turn races the renderer and can leave the list looking empty
      // after the first close, especially when compare is opened repeatedly.
      requestAnimationFrame(() => {
        if (active || signal.aborted) return;
        runExitMotion({
          ...visibleCompare,
          rows: keepRows,
          nonMatchedRows: exitingRows,
        });
      });
    }
  };

  scopeSwitch.querySelectorAll<HTMLButtonElement>('[data-compare-scope-btn]').forEach(scopeBtn => {
    scopeBtn.addEventListener('click', () => {
      const nextAll = scopeBtn.dataset.compareScopeBtn === 'all';
      if (nextAll === showAll) return;
      showAll = nextAll;
      syncControlStates();
      void refreshCompare('update');
    }, {signal});
  });

  button.addEventListener('click', () => (active ? close() : open()), {signal});
  mobileEnterBtn.addEventListener('click', () => open(), {signal});
  mobileExitBtn.addEventListener('click', () => close(), {signal});

  window.addEventListener('scroll', schedulePaint, {passive: true, signal});
  window.addEventListener('resize', () => { if (active) paintVisibleWindows(true); }, {signal});

  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && active && !document.querySelector('dialog[open]')) {
      close();
      if (matchMedia('(min-width: 1041px)').matches) button.focus();
    }
  }, {signal});

  root.addEventListener('anylist:list-filters-changed', () => {
    if (active) void refreshCompare('update');
  }, {signal});

  panel.addEventListener('anylist:panel-active', () => {
    syncControlStates();
  }, {signal});

  panel.addEventListener('anylist:panel-inactive', () => {
    if (active) close(false);
    mobilePortal.hidden = true;
    document.body.dataset.profileCompareActive = 'false';
  }, {signal});

  signal.addEventListener('abort', () => {
    fetchController?.abort();
    rowFetchController?.abort();
    cancelAnimationFrame(renderFrame);
    cleanupMotionLayer();
    mobilePortal.remove();
    if (active) document.body.dataset.profileCompareActive = 'false';
  }, {once: true});

  syncControlStates();
}

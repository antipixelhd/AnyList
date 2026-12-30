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

type CapturedCol = {
  key: string;
  rect: DOMRect;
  text: string;
};

type CapturedRow = {
  key: string;
  sectionKey: string;
  rect: DOMRect;
  html: string;
  className: string;
  isCompare: boolean;
  cols: Map<string, CapturedCol>;
};

type CapturedSection = {
  key: string;
  rect: DOMRect;
  tableRect: DOMRect;
  headCols: Map<string, CapturedCol>;
  rows: Map<string, CapturedRow>;
};

type CapturedState = {
  sections: Map<string, CapturedSection>;
  rows: Map<string, CapturedRow>;
};

const COMPARE_DURATION = 300;
const FOLD_DURATION = 180;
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

const emptyCapturedState = (): CapturedState => ({
  sections: new Map(),
  rows: new Map(),
});

function readNormalHeadCols(head: HTMLElement): Map<string, {el: HTMLElement; rect: DOMRect; text: string}> {
  const cols = new Map<string, {el: HTMLElement; rect: DOMRect; text: string}>();
  const scoreHead = head.querySelector<HTMLElement>('.entry-score-column') || head.children[2] as HTMLElement | undefined;
  if (scoreHead && !scoreHead.hidden) {
    const rect = scoreHead.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cols.set('col:target', {el: scoreHead, rect, text: scoreHead.textContent?.trim() || ''});
    }
  }
  let extraIdx = 0;
  head.querySelectorAll<HTMLElement>('.entry-progress-column, .game-hours-column, .entry-type-column, .game-achievements-column').forEach(cell => {
    if (cell.hidden) return;
    const rect = cell.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const key = `col:extra:${cell.className.trim() || extraIdx++}`;
      cols.set(key, {el: cell, rect, text: cell.textContent?.trim() || ''});
    }
  });
  return cols;
}

function readNormalRowCols(rowEl: HTMLElement): Map<string, {el: HTMLElement; rect: DOMRect; text: string}> {
  const cols = new Map<string, {el: HTMLElement; rect: DOMRect; text: string}>();
  const scoreEl = rowEl.querySelector<HTMLElement>('.entry-score');
  if (scoreEl) {
    const rect = scoreEl.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cols.set('col:target', {el: scoreEl, rect, text: scoreEl.textContent?.trim() || ''});
    }
  }
  let extraIdx = 0;
  rowEl.querySelectorAll<HTMLElement>('.entry-progress, .entry-type, .game-hours, .game-list-achievements').forEach(cell => {
    if (cell.hidden) return;
    const rect = cell.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const text = cell.querySelector('[data-progress-label],[data-game-list-hours],[data-game-list-achievements]')?.textContent?.trim()
        || cell.textContent?.replace('+', '').trim() || '';
      const key = `col:extra:${cell.className.trim() || extraIdx++}`;
      cols.set(key, {el: cell, rect, text});
    }
  });
  return cols;
}

function readCompareCols(container: HTMLElement): Map<string, {el: HTMLElement; rect: DOMRect; text: string}> {
  const cols = new Map<string, {el: HTMLElement; rect: DOMRect; text: string}>();
  container.querySelectorAll<HTMLElement>('[data-compare-col]').forEach(cell => {
    if (cell.hidden) return;
    const rect = cell.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const key = `col:${cell.dataset.compareCol}`;
      cols.set(key, {el: cell, rect, text: cell.textContent?.trim() || ''});
    }
  });
  return cols;
}

function captureNormalState(groups: HTMLElement): CapturedState {
  const sections = new Map<string, CapturedSection>();
  const rows = new Map<string, CapturedRow>();

  groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden])').forEach(section => {
    const status = section.dataset.listGroup || '';
    const table = section.querySelector<HTMLElement>('.entry-table');
    if (!status || !table) return;
    const sectionRect = section.getBoundingClientRect();
    const tableRect = table.getBoundingClientRect();
    if (sectionRect.height <= 0) return;

    const headCols = new Map<string, CapturedCol>();
    const head = section.querySelector<HTMLElement>('.entry-head');
    if (head && inViewport(head.getBoundingClientRect())) {
      for (const [key, col] of readNormalHeadCols(head)) {
        headCols.set(key, {key, rect: col.rect, text: col.text});
      }
    }

    const sectionRows = new Map<string, CapturedRow>();
    section.querySelectorAll<HTMLElement>('[data-list-entry]').forEach(node => {
      const rowEl = node.classList.contains('entry-row') ? node : node.querySelector<HTMLElement>('.entry-row');
      if (!rowEl) return;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = node.dataset.listEntry || '';
      if (!key) return;
      const cols = new Map<string, CapturedCol>();
      for (const [colKey, col] of readNormalRowCols(rowEl)) {
        cols.set(colKey, {key: colKey, rect: col.rect, text: col.text});
      }
      const captured: CapturedRow = {
        key,
        sectionKey: status,
        rect,
        html: rowEl.innerHTML,
        className: rowEl.className,
        isCompare: false,
        cols,
      };
      sectionRows.set(key, captured);
      rows.set(key, captured);
    });

    sections.set(status, {key: status, rect: sectionRect, tableRect, headCols, rows: sectionRows});
  });

  return {sections, rows};
}

function captureCompareState(groups: HTMLElement): CapturedState {
  const sections = new Map<string, CapturedSection>();
  const rows = new Map<string, CapturedRow>();

  groups.querySelectorAll<HTMLElement>(':scope > [data-compare-group]:not([hidden])').forEach(section => {
    const status = section.dataset.compareGroup || '';
    const table = section.querySelector<HTMLElement>('.compare-table');
    if (!status || !table) return;
    const sectionRect = section.getBoundingClientRect();
    const tableRect = table.getBoundingClientRect();
    if (sectionRect.height <= 0) return;

    const headCols = new Map<string, CapturedCol>();
    const head = section.querySelector<HTMLElement>('.compare-head');
    if (head && inViewport(head.getBoundingClientRect())) {
      for (const [key, col] of readCompareCols(head)) {
        headCols.set(key, {key, rect: col.rect, text: col.text});
      }
    }

    const sectionRows = new Map<string, CapturedRow>();
    section.querySelectorAll<HTMLElement>('[data-compare-entry]').forEach(slot => {
      const rowEl = slot.querySelector<HTMLElement>('.compare-row') || slot;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = slot.dataset.compareEntry || '';
      if (!key) return;
      const cols = new Map<string, CapturedCol>();
      for (const [colKey, col] of readCompareCols(rowEl)) {
        cols.set(colKey, {key: colKey, rect: col.rect, text: col.text});
      }
      const captured: CapturedRow = {
        key,
        sectionKey: status,
        rect,
        html: rowEl.innerHTML,
        className: rowEl.className,
        isCompare: true,
        cols,
      };
      sectionRows.set(key, captured);
      rows.set(key, captured);
    });

    sections.set(status, {key: status, rect: sectionRect, tableRect, headCols, rows: sectionRows});
  });

  return {sections, rows};
}

function spawnRowGhost(
  layer: HTMLElement,
  origin: DOMRect,
  item: CapturedRow,
  inTable: boolean,
): Animation {
  const ghost = document.createElement('article');
  ghost.className = `${item.className} compare-motion-row-ghost${item.isCompare ? ' is-compare' : ' is-normal'}${inTable ? ' in-table' : ''}`;
  ghost.innerHTML = item.html;
  ghost.style.left = `${item.rect.left - origin.left}px`;
  ghost.style.top = `${item.rect.top - origin.top}px`;
  ghost.style.width = `${item.rect.width}px`;
  ghost.style.height = `${item.rect.height}px`;
  layer.append(ghost);
  return ghost.animate(
    [
      {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
      {opacity: 0, filter: 'blur(3px)', translate: '0px -4px'},
    ],
    {duration: FOLD_DURATION, easing: EASE_IN, fill: 'forwards'},
  );
}

function spawnCellGhost(
  layer: HTMLElement,
  origin: DOMRect,
  cell: CapturedCol,
  isHeader: boolean,
  exitDx: number,
): Animation | null {
  if (!cell.text) return null;
  const ghost = document.createElement('span');
  ghost.className = isHeader ? 'compare-motion-cell-ghost is-header' : 'compare-motion-cell-ghost';
  ghost.textContent = cell.text;
  ghost.style.left = `${cell.rect.left - origin.left}px`;
  ghost.style.top = `${cell.rect.top - origin.top}px`;
  ghost.style.width = `${cell.rect.width}px`;
  ghost.style.height = `${cell.rect.height}px`;
  layer.append(ghost);
  return ghost.animate(
    [
      {opacity: 0.9, filter: 'blur(0px)', translate: '0px 0px'},
      {opacity: 0, filter: 'blur(2.5px)', translate: `${exitDx}px 0px`},
    ],
    {duration: FOLD_DURATION, easing: EASE_IN, fill: 'forwards'},
  );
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
  let motionToken = 0;
  let activeMotionLayers: HTMLElement[] = [];
  let activeMotionAnimations: Animation[] = [];
  let animatedTables: HTMLElement[] = [];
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
    motionToken++;
    for (const anim of activeMotionAnimations) {
      try { anim.cancel(); } catch { /* ignore */ }
    }
    activeMotionAnimations = [];
    for (const layer of activeMotionLayers) layer.remove();
    activeMotionLayers = [];
    for (const table of animatedTables) {
      table.style.overflow = '';
      table.style.height = '';
    }
    animatedTables = [];
    delete groups.dataset.compareMotion;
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
        <span class="compare-score compare-score-target" data-compare-col="target" aria-label="${escapeHtml(username)} score">${escapeHtml(targetScore)}</span>
        <span class="compare-score compare-score-viewer" data-compare-col="viewer" aria-label="Your score">${escapeHtml(myScore)}</span>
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
              <span class="compare-head-cell compare-head-target" data-compare-col="target">
                <button type="button" class="compare-sort-btn compare-sort-target" data-compare-sort="target" aria-description="Sortable" title="Sort by ${escapeHtml(username)}'s score">
                  <span class="compare-color-dot" aria-hidden="true"></span>
                  <span class="compare-sort-name">${escapeHtml(username || 'Their')}</span>
                  <span class="compare-sort-caret" aria-hidden="true">${SORT_CARET_SVG}</span>
                </button>
              </span>
              <span class="compare-head-cell compare-head-viewer" data-compare-col="viewer">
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

  const runTransitionMotion = (
    before: CapturedState,
    mode: 'enter' | 'update' | 'exit',
    scrolledToTop: boolean,
  ) => {
    cleanupMotionLayer();
    if (prefersReducedMotion()) return;
    const token = motionToken;
    const isCompareTarget = mode !== 'exit';
    const sectionSelector = isCompareTarget
      ? ':scope > [data-compare-group]:not([hidden])'
      : ':scope > [data-list-group]:not([hidden])';

    if (scrolledToTop) {
      groups.querySelectorAll<HTMLElement>(sectionSelector).forEach((section, index) => {
        if (!inViewport(section.getBoundingClientRect())) return;
        activeMotionAnimations.push(section.animate(
          [
            {opacity: 0, filter: 'blur(2.5px)', translate: '0px 10px'},
            {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
          ],
          {duration: 240, delay: Math.min(index * 30, 90), easing: EASE_OUT, fill: 'backwards'},
        ));
      });
      return;
    }

    groups.dataset.compareMotion = 'true';
    const colEnterDx = mode === 'exit' ? -10 : 10;
    const colExitDx = mode === 'exit' ? 10 : -10;
    const visibleSections = [...groups.querySelectorAll<HTMLElement>(sectionSelector)];
    const survivingStatuses = new Set<string>();

    // Phase 1: Batch-read final geometry for all visible sections, tables, headers, and rows before animating.
    type TargetRow = {
      key: string;
      node: HTMLElement;
      rowEl: HTMLElement;
      rect: DOMRect;
      cols: Map<string, {el: HTMLElement; rect: DOMRect; text: string}>;
    };
    type TargetSection = {
      status: string;
      section: HTMLElement;
      table: HTMLElement | null;
      rect: DOMRect;
      tableRect: DOMRect | null;
      headCols: Map<string, {el: HTMLElement; rect: DOMRect; text: string}>;
      rows: TargetRow[];
    };

    const targets: TargetSection[] = [];
    for (const section of visibleSections) {
      const status = (isCompareTarget ? section.dataset.compareGroup : section.dataset.listGroup) || '';
      if (!status) continue;
      survivingStatuses.add(status);
      const rect = section.getBoundingClientRect();
      const table = section.querySelector<HTMLElement>(isCompareTarget ? '.compare-table' : '.entry-table');
      const tableRect = table ? table.getBoundingClientRect() : null;
      const head = section.querySelector<HTMLElement>(isCompareTarget ? '.compare-head' : '.entry-head');
      const headCols = head && inViewport(head.getBoundingClientRect())
        ? (isCompareTarget ? readCompareCols(head) : readNormalHeadCols(head))
        : new Map<string, {el: HTMLElement; rect: DOMRect; text: string}>();

      const rows: TargetRow[] = [];
      const rowNodes = section.querySelectorAll<HTMLElement>(isCompareTarget ? '[data-compare-entry]' : '[data-list-entry]');
      rowNodes.forEach(node => {
        const rowEl = isCompareTarget
          ? (node.querySelector<HTMLElement>('.compare-row') || node)
          : (node.classList.contains('entry-row') ? node : node.querySelector<HTMLElement>('.entry-row'));
        if (!rowEl) return;
        const rowRect = rowEl.getBoundingClientRect();
        if (!inViewport(rowRect)) return;
        const key = (isCompareTarget ? node.dataset.compareEntry : node.dataset.listEntry) || '';
        if (!key) return;
        const cols = isCompareTarget ? readCompareCols(rowEl) : readNormalRowCols(rowEl);
        rows.push({key, node, rowEl, rect: rowRect, cols});
      });

      targets.push({status, section, table, rect, tableRect, headCols, rows});
    }

    const groupsOrigin = groups.getBoundingClientRect();
    let backgroundLayer: HTMLElement | null = null;
    const ensureBackgroundLayer = () => {
      if (!backgroundLayer) {
        backgroundLayer = document.createElement('div');
        backgroundLayer.className = 'compare-motion-layer';
        backgroundLayer.setAttribute('aria-hidden', 'true');
        groups.append(backgroundLayer);
        activeMotionLayers.push(backgroundLayer);
      }
      return backgroundLayer;
    };

    const ensureTableLayer = (table: HTMLElement) => {
      const layer = document.createElement('div');
      layer.className = 'compare-table-motion-layer';
      layer.setAttribute('aria-hidden', 'true');
      table.append(layer);
      activeMotionLayers.push(layer);
      return layer;
    };

    // Phase 2: Departing sections (were visible before, hidden now) fade/blur behind live sections.
    let departingSectionGhosts = 0;
    for (const [status, prevSection] of before.sections) {
      if (survivingStatuses.has(status)) continue;
      if (!inViewport(prevSection.rect)) continue;
      const bg = ensureBackgroundLayer();
      for (const prevRow of prevSection.rows.values()) {
        if (departingSectionGhosts >= 12) break;
        departingSectionGhosts++;
        activeMotionAnimations.push(spawnRowGhost(bg, groupsOrigin, prevRow, false));
      }
    }

    // Phase 3: Simultaneously animate table anchors, table height expansion/contraction, rows, and columns.
    for (const target of targets) {
      const prevSection = before.sections.get(target.status);
      let sectionDy = 0;

      if (prevSection) {
        sectionDy = prevSection.rect.top - target.rect.top;
        if (Math.abs(sectionDy) > 1 && Math.abs(sectionDy) < innerHeight * 2) {
          activeMotionAnimations.push(target.section.animate(
            [{translate: `0px ${sectionDy}px`}, {translate: '0px 0px'}],
            {duration: COMPARE_DURATION, easing: EASE_OUT},
          ));
        }

        // Smoothly expand/contract the table container in lockstep with section anchor motion,
        // clipping departing rows inside so adjacent sections never overlap.
        if (target.table && target.tableRect) {
          const prevH = prevSection.tableRect.height;
          const nextH = target.tableRect.height;
          const bottomNearViewport =
            prevSection.tableRect.bottom < innerHeight + 260 ||
            target.tableRect.bottom < innerHeight + 260;
          if (bottomNearViewport && Math.abs(prevH - nextH) > 1 && Math.abs(prevH - nextH) < innerHeight * 2) {
            target.table.style.overflow = 'hidden';
            animatedTables.push(target.table);
            activeMotionAnimations.push(target.table.animate(
              [{height: `${prevH}px`}, {height: `${nextH}px`}],
              {duration: COMPARE_DURATION, easing: EASE_OUT},
            ));
          }
        }
      } else if (inViewport(target.rect)) {
        // Newly revealed section smoothly unfolds in sync with neighboring anchors.
        activeMotionAnimations.push(target.section.animate(
          [
            {opacity: 0, filter: 'blur(3px)', translate: '0px -8px'},
            {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
          ],
          {duration: COMPARE_DURATION, easing: EASE_OUT, fill: 'backwards'},
        ));
        if (target.table && target.tableRect && target.tableRect.height < innerHeight * 1.5) {
          target.table.style.overflow = 'hidden';
          animatedTables.push(target.table);
          activeMotionAnimations.push(target.table.animate(
            [{height: `${Math.min(target.tableRect.height, 44)}px`}, {height: `${target.tableRect.height}px`}],
            {duration: COMPARE_DURATION, easing: EASE_OUT},
          ));
        }
      }

      let tableLayer: HTMLElement | null = null;
      const getTableLayer = () => {
        if (!target.table) return null;
        if (!tableLayer) tableLayer = ensureTableLayer(target.table);
        return tableLayer;
      };

      // Header column transitions: diff generically by column key so unchanged columns (e.g. "You" on Shared<->All) stay static.
      if (prevSection) {
        for (const [colKey, nextCol] of target.headCols) {
          const prevCol = prevSection.headCols.get(colKey);
          if (prevCol) {
            const dx = prevCol.rect.left - nextCol.rect.left;
            if (Math.abs(dx) > 1 && Math.abs(dx) < 480) {
              activeMotionAnimations.push(nextCol.el.animate(
                [{translate: `${dx}px 0px`}, {translate: '0px 0px'}],
                {duration: COMPARE_DURATION, easing: EASE_OUT},
              ));
            }
          } else {
            activeMotionAnimations.push(nextCol.el.animate(
              [
                {opacity: 0, filter: 'blur(2px)', translate: `${colEnterDx}px 0px`},
                {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
              ],
              {duration: COMPARE_DURATION, easing: EASE_OUT, fill: 'backwards'},
            ));
          }
        }
        if (target.table) {
          for (const [colKey, prevCol] of prevSection.headCols) {
            if (target.headCols.has(colKey)) continue;
            const layer = getTableLayer();
            if (!layer) continue;
            const anim = spawnCellGhost(layer, prevSection.tableRect, prevCol, true, colExitDx);
            if (anim) activeMotionAnimations.push(anim);
          }
        }
      }

      // Departing rows inside this surviving section: fade + blur inside the clipped table layer.
      if (prevSection && target.table) {
        const nextRowKeys = new Set(target.rows.map(r => r.key));
        let departedInTable = 0;
        for (const [rowKey, prevRow] of prevSection.rows) {
          if (nextRowKeys.has(rowKey)) continue;
          if (departedInTable >= 14) break;
          departedInTable++;
          const layer = getTableLayer();
          if (layer) activeMotionAnimations.push(spawnRowGhost(layer, prevSection.tableRect, prevRow, true));
        }
      }

      // Surviving and newly entering rows inside this section.
      // Always animate `translate` (never `transform`) so virtualized `transform: translateY(var(--list-offset))` stays intact.
      let newlyEntered = 0;
      for (const row of target.rows) {
        const prevRow = before.rows.get(row.key);
        if (prevRow) {
          const rowDy = prevSection && prevRow.sectionKey === target.status
            ? (prevRow.rect.top - prevSection.rect.top) - (row.rect.top - target.rect.top)
            : (prevRow.rect.top - row.rect.top) - sectionDy;
          if (Math.abs(rowDy) > 1 && Math.abs(rowDy) < innerHeight * 1.4) {
            activeMotionAnimations.push(row.node.animate(
              [{translate: `0px ${rowDy}px`}, {translate: '0px 0px'}],
              {duration: COMPARE_DURATION, easing: EASE_OUT},
            ));
          }

          // Diff row columns generically by column key.
          for (const [colKey, nextCol] of row.cols) {
            const prevCol = prevRow.cols.get(colKey);
            if (prevCol) {
              const dx = prevCol.rect.left - nextCol.rect.left;
              if (Math.abs(dx) > 1 && Math.abs(dx) < 480) {
                activeMotionAnimations.push(nextCol.el.animate(
                  [{translate: `${dx}px 0px`}, {translate: '0px 0px'}],
                  {duration: COMPARE_DURATION, easing: EASE_OUT},
                ));
              }
            } else {
              activeMotionAnimations.push(nextCol.el.animate(
                [
                  {opacity: 0, filter: 'blur(2px)', translate: `${colEnterDx}px 0px`},
                  {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
                ],
                {duration: COMPARE_DURATION, easing: EASE_OUT, fill: 'backwards'},
              ));
            }
          }
          if (prevSection && target.table) {
            for (const [colKey, prevCol] of prevRow.cols) {
              if (row.cols.has(colKey)) continue;
              const layer = getTableLayer();
              if (!layer) continue;
              const anim = spawnCellGhost(layer, prevSection.tableRect, prevCol, false, colExitDx);
              if (anim) activeMotionAnimations.push(anim);
            }
          }
        } else if (prevSection) {
          // Newly entering row inside an existing section: fade + subtle unblur synced with table expansion.
          const stagger = Math.min(newlyEntered * 10, 60);
          newlyEntered++;
          activeMotionAnimations.push(row.node.animate(
            [
              {opacity: 0, filter: 'blur(2.5px)', translate: '0px -6px'},
              {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
            ],
            {duration: COMPARE_DURATION, delay: stagger, easing: EASE_OUT, fill: 'backwards'},
          ));
        }
      }
    }

    const tracked = [...activeMotionAnimations];
    Promise.allSettled(tracked.map(anim => anim.finished)).then(() => {
      if (motionToken === token) cleanupMotionLayer();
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

      cleanupMotionLayer();
      const before = willScrollToTop
        ? emptyCapturedState()
        : mode === 'enter'
          ? captureNormalState(groups)
          : captureCompareState(groups);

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
      runTransitionMotion(before, mode, willScrollToTop);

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

    cleanupMotionLayer();
    const visibleCompare = restoreMotion ? captureCompareState(groups) : null;
    for (const {section} of compareSections.values()) section.remove();
    compareSections.clear();
    if (compareEmptyEl) compareEmptyEl.hidden = true;
    delete root.dataset.compareEmpty;
    selection = null;
    serverRowsById.clear();

    host.setStatusCounts(null);
    host.setCompareActive(false);
    syncControlStates();

    if (visibleCompare && groups.querySelector(':scope > [data-list-group]:not([hidden]) [data-list-entry]')) {
      runTransitionMotion(visibleCompare, 'exit', false);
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

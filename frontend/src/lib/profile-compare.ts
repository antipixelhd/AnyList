import {
  publishViewerCompareIndex,
  readViewerCompareData,
  selectCompareGroups,
  shouldScrollToListTop,
  updateViewerCompareScore,
  type CompareDomain,
  type CompareEntry,
  type CompareSelection,
  type CompareSort,
  type ViewerCompareData,
} from './profile-compare-data';
import {entryId, type ListIndexResponse, type ListState} from './profile-list-index';
import {panelActive, profileRefreshAge} from './profile-panel';
import {responsiveArtwork} from './responsive-artwork';
import {scoreLabel} from './tracker';
import {showToast} from './toasts';
import {markFailureHandled} from './handled-failures';

const mountedCompareButtons = new WeakSet<HTMLButtonElement>();

export type CompareHost = {
  root: HTMLElement;
  panel: HTMLElement;
  signal: AbortSignal;
  domain: CompareDomain;
  scope: string;
  endpoint: string;
  autoOpen?: boolean;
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
  compare_favorite?: boolean;
};

type CapturedCol = {
  key: string;
  rect: DOMRect;
};

type CapturedRow = {
  key: string;
  sectionKey: string;
  rect: DOMRect;
  cols: Map<string, CapturedCol>;
};

type CapturedSection = {
  key: string;
  rect: DOMRect;
  tableRect: DOMRect;
  headCols: Map<string, CapturedCol>;
};

type CapturedState = {
  sections: Map<string, CapturedSection>;
  rows: Map<string, CapturedRow>;
};

const COMPARE_DURATION = 280;
const REVEAL_DURATION = 220;
const ROW_BATCH_LIMIT = 100;
const EASE_OUT = 'cubic-bezier(0.22, 1, 0.36, 1)';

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

function readNormalHeadCols(head: HTMLElement): Map<string, {el: HTMLElement; rect: DOMRect}> {
  const cols = new Map<string, {el: HTMLElement; rect: DOMRect}>();
  const scoreHead = head.querySelector<HTMLElement>('.entry-score-column') || head.children[2] as HTMLElement | undefined;
  if (scoreHead && !scoreHead.hidden) {
    const rect = scoreHead.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cols.set('col:target', {el: scoreHead, rect});
    }
  }
  let extraIdx = 0;
  head.querySelectorAll<HTMLElement>('.entry-progress-column, .game-hours-column, .entry-type-column, .game-achievements-column').forEach(cell => {
    if (cell.hidden) return;
    const rect = cell.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const key = `col:extra:${cell.className.trim() || extraIdx++}`;
      cols.set(key, {el: cell, rect});
    }
  });
  return cols;
}

function readNormalRowCols(rowEl: HTMLElement): Map<string, {el: HTMLElement; rect: DOMRect}> {
  const cols = new Map<string, {el: HTMLElement; rect: DOMRect}>();
  const scoreEl = rowEl.querySelector<HTMLElement>('.entry-score');
  if (scoreEl) {
    const rect = scoreEl.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      cols.set('col:target', {el: scoreEl, rect});
    }
  }
  let extraIdx = 0;
  rowEl.querySelectorAll<HTMLElement>('.entry-progress, .entry-type, .game-hours, .game-list-achievements').forEach(cell => {
    if (cell.hidden) return;
    const rect = cell.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const key = `col:extra:${cell.className.trim() || extraIdx++}`;
      cols.set(key, {el: cell, rect});
    }
  });
  return cols;
}

function readCompareCols(container: HTMLElement): Map<string, {el: HTMLElement; rect: DOMRect}> {
  const cols = new Map<string, {el: HTMLElement; rect: DOMRect}>();
  container.querySelectorAll<HTMLElement>('[data-compare-col]').forEach(cell => {
    if (cell.hidden) return;
    const rect = cell.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const key = `col:${cell.dataset.compareCol}`;
      cols.set(key, {el: cell, rect});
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
        headCols.set(key, {key, rect: col.rect});
      }
    }

    section.querySelectorAll<HTMLElement>('[data-list-entry]').forEach(node => {
      const rowEl = node.classList.contains('entry-row') ? node : node.querySelector<HTMLElement>('.entry-row');
      if (!rowEl) return;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = node.dataset.listEntry || '';
      if (!key) return;
      const cols = new Map<string, CapturedCol>();
      for (const [colKey, col] of readNormalRowCols(rowEl)) {
        cols.set(colKey, {key: colKey, rect: col.rect});
      }
      rows.set(key, {key, sectionKey: status, rect, cols});
    });

    sections.set(status, {key: status, rect: sectionRect, tableRect, headCols});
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
        headCols.set(key, {key, rect: col.rect});
      }
    }

    section.querySelectorAll<HTMLElement>('[data-compare-entry]').forEach(slot => {
      const rowEl = slot.querySelector<HTMLElement>('.compare-row') || slot;
      const rect = rowEl.getBoundingClientRect();
      if (!inViewport(rect)) return;
      const key = slot.dataset.compareEntry || '';
      if (!key) return;
      const cols = new Map<string, CapturedCol>();
      for (const [colKey, col] of readCompareCols(rowEl)) {
        cols.set(colKey, {key: colKey, rect: col.rect});
      }
      rows.set(key, {key, sectionKey: status, rect, cols});
    });

    sections.set(status, {key: status, rect: sectionRect, tableRect, headCols});
  });

  return {sections, rows};
}

let editorListenerBound = false;
function bindViewerScoreSync() {
  if (editorListenerBound) return;
  editorListenerBound = true;
  const sync = (title: {id?: number; type?: string; entry?: {score?: number | null; favorite?: boolean} | null}) => {
    if (!title?.id) return;
    const domain: CompareDomain = title.type === 'game' ? 'game' : 'screen';
    updateViewerCompareScore(
      document.body.dataset.cacheUser,
      domain,
      title.id,
      title.entry?.score ?? null,
      Boolean(title.entry),
      title.entry?.favorite,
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
  if (!button || !groups || !toolbar || !listContent || mountedCompareButtons.has(button)) return;
  mountedCompareButtons.add(button);
  delete button.dataset.compareMounted;
  toolbar.querySelectorAll('.compare-mode-switch').forEach(node => node.remove());
  listContent.querySelectorAll('.compare-empty-state').forEach(node => node.remove());
  groups.querySelectorAll('[data-compare-group]').forEach(node => node.remove());

  const username = button.dataset.compareUsername || '';
  const liveRegion = toolbar.querySelector<HTMLElement>('[aria-live]');

  let active = false;
  let showAll = false;
  let sort: CompareSort = 'target';
  let viewerColor = document.body.dataset.themeViewerColor || '#3db4f2';
  let serverFallback = false;
  const viewerUserId = document.body.dataset.cacheUser;
  const viewerUsername = document.body.dataset.cacheUsername || '';
  const viewerEndpoint = domain === 'game'
    ? `/api/proxy/tracking/games/users/${encodeURIComponent(viewerUsername)}`
    : `/api/proxy/tracking/profile/${encodeURIComponent(viewerUsername)}/${scope}`;
  const viewerStates = new Map<number, Pick<ListState, 'id' | 'title' | 'poster' | 'image_url'>>();
  let viewerOnlyIds = new Set<number>();
  let selection: CompareSelection | null = null;
  let serverRowsById = new Map<number, ServerCompareRow>();

  const compareSections = new Map<string, {section: HTMLElement; windowEl: HTMLElement; renderedSlice: string}>();
  let compareEmptyEl: HTMLElement | null = null;
  let motionToken = 0;
  let activeMotionAnimations: Animation[] = [];
  let animatedContainers: HTMLElement[] = [];
  let pendingHydrationPaint = false;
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

  // Both mobile controls share the slot above navigation.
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
    for (const container of animatedContainers) {
      container.style.overflow = '';
      container.style.height = '';
    }
    animatedContainers = [];
    delete groups.dataset.compareMotion;
  };

  const setLoading = (loading: boolean) => {
    button.toggleAttribute('data-compare-loading', loading);
    mobileEnterBtn.toggleAttribute('data-compare-loading', loading);
    groups.toggleAttribute('aria-busy', loading);
  };

  const rowState = (id: number) => viewerOnlyIds.has(id) ? viewerStates.get(id) : host.getState(id);

  const resolveRowVisual = (entry: CompareEntry) => {
    const state = rowState(entry.id);
    const fallback = serverRowsById.get(entry.id);
    const id = state?.id ?? fallback?.id ?? entry.id;
    const title = state?.title ?? fallback?.title ?? entry.title;
    const rawArt = domain === 'game'
      ? (state?.image_url ?? fallback?.image_url ?? '')
      : (state?.poster ?? fallback?.poster ?? '');
    const favorite = entry.favorite;
    const compareFavorite = Boolean(fallback?.compare_favorite ?? entry.compareFavorite);
    return {id, title, rawArt, favorite, compareFavorite, hydrated: Boolean(state || fallback)};
  };

  const buildRowHtml = (entry: CompareEntry, index: number, rowHeight: number, eager: boolean) => {
    const {id, title, rawArt, favorite, compareFavorite, hydrated} = resolveRowVisual(entry);
    const artwork = rawArt ? artworkFor(rawArt, domain) : null;
    const href = domain === 'game' ? `/games/${id}` : `/title/${id}`;
    const targetScore = scoreLabel(entry.score);
    const myScore = scoreLabel(entry.compareScore);
    const coverHtml = artwork?.src
      ? `<img class="entry-cover" src="${escapeHtml(artwork.src)}"${artwork.srcset ? ` srcset="${escapeHtml(artwork.srcset)}" sizes="${escapeHtml(artwork.sizes || '42px')}"` : ''} alt="" loading="${eager ? 'eager' : 'lazy'}" decoding="${eager ? 'sync' : 'async'}"/>`
      : hydrated
        ? '<span class="entry-cover"></span>'
        : '<span class="entry-cover compare-cover-pending loading-surface" aria-hidden="true"></span>';
    // Keep participant favorite hearts in the exact order of the score columns.
    const favoriteParticipants = [
      {key: 'target', active: favorite, label: `${username || 'Profile'} favorite`},
      {key: 'viewer', active: compareFavorite, label: 'Your favorite'},
    ].filter(participant => participant.active);
    const heartsHtml = favoriteParticipants.length
      ? `<span class="compare-favorites">${favoriteParticipants.map(p =>
          `<span class="row-favorite compare-favorite compare-favorite-${p.key}" data-compare-favorite="${p.key}" aria-label="${escapeHtml(p.label)}" title="${escapeHtml(p.label)}"><span class="ui-icon">${HEART_SVG}</span></span>`,
        ).join('')}</span>`
      : '';
    return `<div class="compare-entry-slot" data-compare-entry="${entry.id}" style="--list-row:${index};transform:translateY(${index * rowHeight}px)">
      <article class="compare-row" data-compare-row>
        <div class="entry-thumbnail"${rawArt ? ` data-preview-src="${escapeHtml(rawArt)}" data-artwork-path="${escapeHtml(rawArt)}"` : ''}>${coverHtml}</div>
        <div class="compare-title">
          <div class="list-title-main">
            <a class="entry-title-link" href="${href}"><span class="compare-title-text">${escapeHtml(title)}</span>${heartsHtml}</a>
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
      section.querySelectorAll<HTMLElement>('[data-compare-col]').forEach(cell => {
        const btn = cell.querySelector<HTMLButtonElement>('[data-compare-sort]');
        if (!btn) return;
        const isActiveSort = btn.dataset.compareSort === sort;
        if (isActiveSort) cell.setAttribute('aria-sort', 'descending');
        else cell.removeAttribute('aria-sort');
        btn.setAttribute('aria-pressed', String(isActiveSort));
      });
    }
  };

  const ensureCompareSections = () => {
    const statuses = [...host.getStatuses()];
    for (const [status, rows] of selection?.groups ?? []) {
      if (rows.length && !statuses.some(([key]) => key === status)) {
        statuses.push([status, status.replaceAll('_', ' ')]);
      }
    }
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
        groups.append(section);
      } else {
        const heading = existing.section.querySelector('h2');
        if (heading && heading.textContent !== label) heading.textContent = label;
        if (existing.section.parentElement !== groups) groups.append(existing.section);
      }
    }
    syncHeaderSortStates();
  };

  const fetchMissingRows = async (ids: number[], readSignal: AbortSignal) => {
    let loaded = 0;
    ids.forEach(id => rowFlights.add(id));
    try {
      await Promise.all([false, true].map(async viewerOnly => {
        const chunk = ids.filter(id => viewerOnlyIds.has(id) === viewerOnly);
        if (!chunk.length) return;
        const params = new URLSearchParams();
        chunk.forEach(id => params.append('ids', String(id)));
        const source = viewerOnly ? viewerEndpoint : endpoint;
        try {
          const response = await fetch(`${source}/rows?${params}`, {
            cache: 'no-store',
            signal: AbortSignal.any([readSignal, AbortSignal.timeout(15_000)]),
          });
          if (!response.ok) return;
          const incoming = await response.json() as ListState[];
          if (readSignal.aborted) return;
          for (const state of incoming) {
            if (viewerOnly) {
              const {id, title, poster, image_url} = state;
              viewerStates.set(entryId(state), {id, title, poster, image_url});
            } else host.rememberState(state);
            loaded++;
          }
        } catch {
          // Keep the index titles and scores usable if artwork is unavailable.
        }
      }));
    } finally {
      if (!readSignal.aborted) ids.forEach(id => rowFlights.delete(id));
    }
    return loaded;
  };

  const demandVisibleRows = (neededIds: number[]) => {
    const missing = neededIds.filter(id => !rowState(id) && !serverRowsById.has(id) && !rowFlights.has(id));
    if (!missing.length || !active || signal.aborted) return;
    rowFetchController ??= new AbortController();
    const readSignal = AbortSignal.any([signal, rowFetchController.signal]);
    void fetchMissingRows(missing.slice(0, ROW_BATCH_LIMIT), readSignal).then(loaded => {
      if (!loaded || readSignal.aborted || !active) return;
      // Avoid replacing row DOM nodes while a transition animation is still in flight.
      if (activeMotionAnimations.length > 0) {
        pendingHydrationPaint = true;
      } else {
        paintVisibleWindows(true);
      }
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
        if (!rowState(entry.id) && !serverRowsById.has(entry.id)) missingVisible.push(entry.id);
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

  const finishMotion = (token: number) => {
    const tracked = [...activeMotionAnimations];
    Promise.allSettled(tracked.map(anim => anim.finished)).then(() => {
      if (motionToken !== token) return;
      cleanupMotionLayer();
      if (pendingHydrationPaint && active) {
        pendingHydrationPaint = false;
        paintVisibleWindows(true);
      }
    });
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
            {opacity: 0, translate: '0px 8px'},
            {opacity: 1, translate: '0px 0px'},
          ],
          {duration: REVEAL_DURATION, delay: Math.min(index * 24, 72), easing: EASE_OUT, fill: 'backwards'},
        ));
      });
      finishMotion(token);
      return;
    }

    groups.dataset.compareMotion = 'true';
    // Mobile scores are right-aligned. The username header can be much wider
    // than the original score heading, so its left edge is not a stable anchor.
    const columnEdge = matchMedia('(max-width: 650px)').matches ? 'right' : 'left';
    const colEnterDx = mode === 'exit' ? -6 : 6;
    const visibleSections = [...groups.querySelectorAll<HTMLElement>(sectionSelector)];

    // Phase 1: Batch-read final geometry for all visible sections, tables, headers, and rows before animating.
    type TargetRow = {
      key: string;
      node: HTMLElement;
      rect: DOMRect;
      cols: Map<string, {el: HTMLElement; rect: DOMRect}>;
    };
    type TargetSection = {
      status: string;
      section: HTMLElement;
      table: HTMLElement | null;
      rect: DOMRect;
      tableRect: DOMRect | null;
      headCols: Map<string, {el: HTMLElement; rect: DOMRect}>;
      rows: TargetRow[];
    };

    const targets: TargetSection[] = [];
    for (const section of visibleSections) {
      const status = (isCompareTarget ? section.dataset.compareGroup : section.dataset.listGroup) || '';
      if (!status) continue;
      const rect = section.getBoundingClientRect();
      const table = section.querySelector<HTMLElement>(isCompareTarget ? '.compare-table' : '.entry-table');
      const tableRect = table ? table.getBoundingClientRect() : null;
      const head = section.querySelector<HTMLElement>(isCompareTarget ? '.compare-head' : '.entry-head');
      const headCols = head && inViewport(head.getBoundingClientRect())
        ? (isCompareTarget ? readCompareCols(head) : readNormalHeadCols(head))
        : new Map<string, {el: HTMLElement; rect: DOMRect}>();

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
        rows.push({key, node, rect: rowRect, cols});
      });

      targets.push({status, section, table, rect, tableRect, headCols, rows});
    }

    // Phase 2: Simultaneously animate table heights, residual section anchors, rows, and columns.
    // Track cumulative layout height shift already produced by animated sections/tables above so
    // lower sections never double-count the vertical shift with an extra FLIP translate.
    let cumulativeShiftAbove = 0;

    for (const target of targets) {
      const prevSection = before.sections.get(target.status);
      const shiftAboveThisSection = cumulativeShiftAbove;
      let residualSectionDy = 0;

      if (prevSection) {
        const rawDy = prevSection.rect.top - target.rect.top;
        const residual = rawDy - shiftAboveThisSection;
        const eitherInView = inViewport(prevSection.rect) || inViewport(target.rect);
        if (eitherInView && Math.abs(residual) > 1 && Math.abs(residual) < innerHeight * 1.5) {
          residualSectionDy = residual;
          activeMotionAnimations.push(target.section.animate(
            [{translate: `0px ${residualSectionDy}px`}, {translate: '0px 0px'}],
            {duration: COMPARE_DURATION, easing: EASE_OUT},
          ));
        }

        // Smoothly expand/contract the table container so lower sections ride in lockstep via document flow.
        if (target.table && target.tableRect) {
          const prevH = prevSection.tableRect.height;
          const nextH = target.tableRect.height;
          const bottomNearViewport =
            prevSection.tableRect.bottom < innerHeight + 260 ||
            target.tableRect.bottom < innerHeight + 260;
          if (bottomNearViewport && Math.abs(prevH - nextH) > 1 && Math.abs(prevH - nextH) < innerHeight * 1.5) {
            target.table.style.overflow = 'hidden';
            animatedContainers.push(target.table);
            activeMotionAnimations.push(target.table.animate(
              [{height: `${prevH}px`}, {height: `${nextH}px`}],
              {duration: COMPARE_DURATION, easing: EASE_OUT},
            ));
            cumulativeShiftAbove += prevH - nextH;
          }
        }
      } else if (inViewport(target.rect)) {
        // Newly revealed section smoothly unfolds in sync with neighboring anchors.
        if (target.rect.height < innerHeight * 1.5) {
          target.section.style.overflow = 'hidden';
          animatedContainers.push(target.section);
          activeMotionAnimations.push(target.section.animate(
            [
              {height: '0px', opacity: 0, filter: 'blur(1.5px)'},
              {height: `${target.rect.height}px`, opacity: 1, filter: 'blur(0px)'},
            ],
            {duration: COMPARE_DURATION, easing: EASE_OUT},
          ));
          cumulativeShiftAbove -= target.rect.height;
        } else {
          activeMotionAnimations.push(target.section.animate(
            [
              {opacity: 0, filter: 'blur(1.5px)', translate: '0px -6px'},
              {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
            ],
            {duration: REVEAL_DURATION, easing: EASE_OUT, fill: 'backwards'},
          ));
        }
      }

      // Header column transitions: diff generically by column key so unchanged columns (e.g. "You" on Shared<->All) stay static.
      const sectionColDx = new Map<string, number>();
      if (prevSection) {
        for (const [colKey, nextCol] of target.headCols) {
          const prevCol = prevSection.headCols.get(colKey);
          if (prevCol) {
            const dx = prevCol.rect[columnEdge] - nextCol.rect[columnEdge];
            if (Math.abs(dx) > 1 && Math.abs(dx) < 420) {
              sectionColDx.set(colKey, dx);
              activeMotionAnimations.push(nextCol.el.animate(
                [{translate: `${dx}px 0px`}, {translate: '0px 0px'}],
                {duration: COMPARE_DURATION, easing: EASE_OUT},
              ));
            }
          } else {
            activeMotionAnimations.push(nextCol.el.animate(
              [
                {opacity: 0, filter: 'blur(1.5px)', translate: `${colEnterDx}px 0px`},
                {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
              ],
              {duration: REVEAL_DURATION, easing: EASE_OUT, fill: 'backwards'},
            ));
          }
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
            : (prevRow.rect.top - row.rect.top) - (shiftAboveThisSection + residualSectionDy);
          if (Math.abs(rowDy) > 1 && Math.abs(rowDy) < innerHeight * 1.2) {
            activeMotionAnimations.push(row.node.animate(
              [{translate: `0px ${rowDy}px`}, {translate: '0px 0px'}],
              {duration: COMPARE_DURATION, easing: EASE_OUT},
            ));
          }

          // Diff row columns generically by column key.
          for (const [colKey, nextCol] of row.cols) {
            const prevCol = prevRow.cols.get(colKey);
            if (prevCol) {
              const dx = prevCol.rect[columnEdge] - nextCol.rect[columnEdge];
              if (Math.abs(dx) > 1 && Math.abs(dx) < 420) {
                activeMotionAnimations.push(nextCol.el.animate(
                  [{translate: `${dx}px 0px`}, {translate: '0px 0px'}],
                  {duration: COMPARE_DURATION, easing: EASE_OUT},
                ));
              }
            } else {
              activeMotionAnimations.push(nextCol.el.animate(
                [
                  {opacity: 0, filter: 'blur(1.5px)', translate: `${colEnterDx}px 0px`},
                  {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
                ],
                {duration: REVEAL_DURATION, easing: EASE_OUT, fill: 'backwards'},
              ));
            }
          }
        } else if (prevSection) {
          // Newly entering row inside an existing section: clean subtle settle synced with table expansion.
          const stagger = Math.min(newlyEntered * 8, 48);
          newlyEntered++;
          activeMotionAnimations.push(row.node.animate(
            [
              {opacity: 0, filter: 'blur(1.5px)', translate: '0px -4px'},
              {opacity: 1, filter: 'blur(0px)', translate: '0px 0px'},
            ],
            {duration: REVEAL_DURATION, delay: stagger, easing: EASE_OUT, fill: 'backwards'},
          ));
          // Keep shared columns (e.g. Score) aligned in one straight vertical rail with surviving rows.
          for (const [colKey, nextCol] of row.cols) {
            const dx = sectionColDx.get(colKey);
            if (dx !== undefined) {
              activeMotionAnimations.push(nextCol.el.animate(
                [{translate: `${dx}px 0px`}, {translate: '0px 0px'}],
                {duration: COMPARE_DURATION, easing: EASE_OUT},
              ));
            }
          }
        }
      }
    }

    finishMotion(token);
  };

  let indexFlight: Promise<{target: ListIndexResponse; viewer: ViewerCompareData} | null> | undefined;
  const loadIndexes = async () => {
    if (!viewerUserId || viewerUserId === 'anonymous' || !viewerUsername) return null;
    let targetSnap = host.getIndexSnapshot();
    const targetHasScores = Boolean(
      targetSnap?.complete && (
        !targetSnap.title_filters_only ||
        targetSnap.results.every(row => host.getState(row[0]) !== undefined)
      ),
    );
    let cachedViewer = readViewerCompareData(viewerUserId, domain, scope, profileRefreshAge, Date.now(), true);

    const tasks: Promise<void>[] = [];
    if (!targetHasScores) {
      tasks.push((async () => {
        const res = await fetch(`${endpoint}/index`, {
          cache: 'no-store',
          signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
        });
        if (!res.ok) throw new Error('Target index unavailable');
        const incoming = await res.json() as ListIndexResponse;
        if (signal.aborted) return;
        if (!incoming.complete) { serverFallback = true; return; }
        host.publishTargetIndex(incoming);
        targetSnap = incoming;
      })());
    }
    if (!cachedViewer) {
      tasks.push((async () => {
        const res = await fetch(`${viewerEndpoint}/index`, {
          cache: 'no-store',
          signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
        });
        if (!res.ok) throw new Error('Viewer index unavailable');
        const incoming = await res.json() as ListIndexResponse;
        if (signal.aborted) return;
        if (!incoming.complete) { serverFallback = true; return; }
        publishViewerCompareIndex(viewerUserId, domain, scope, incoming);
        cachedViewer = readViewerCompareData(viewerUserId, domain, scope, profileRefreshAge, Date.now(), true);
      })());
    }

    if (tasks.length) await Promise.all(tasks);
    if (signal.aborted || serverFallback || !targetSnap?.complete || !cachedViewer) return null;
    return {target: targetSnap, viewer: cachedViewer};
  };

  const ensureLocalIndexes = () => indexFlight ??= loadIndexes().finally(() => { indexFlight = undefined; });
  const warmCompare = () => {
    const connection = (navigator as Navigator & {connection?: {saveData?: boolean; effectiveType?: string}}).connection;
    if (serverFallback || !panelActive(panel) || connection?.saveData || /^(slow-)?2g$/.test(connection?.effectiveType || '')) return;
    void ensureLocalIndexes().catch(() => { /* Retry on explicit demand. */ });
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
        compareFavorite: Boolean(row.compare_favorite),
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
    rowFetchController = null;
    rowFlights.clear();
    const currentFetch = new AbortController();
    fetchController = currentFetch;
    const readSignal = AbortSignal.any([signal, currentFetch.signal]);

    if (!selection) mode = 'enter';
    setLoading(true);
    try {
      const filters = readActiveFilters();
      const needsServer = serverFallback || /[^\x00-\x7f]/.test(filters.q);
      let nextSelection: CompareSelection | null = null;

      if (!needsServer) {
        const localData = await ensureLocalIndexes().catch(() => null);
        if (readSignal.aborted || !active) return;
        if (localData) {
          serverRowsById.clear();
          nextSelection = selectCompareGroups(
            localData.target.results,
            host.getStatuses(),
            localData.viewer.scores,
            {...filters, showAll, sort},
            localData.target.title_filters_only ? (id => host.getState(id)?.score ?? null) : undefined,
            localData.viewer.favorites,
            localData.viewer.rows,
          );
        }
      }
      if (!nextSelection) {
        nextSelection = await fetchServerCompare(readSignal);
        if (readSignal.aborted || !active) return;
      }

      // Paint index titles and scores immediately. Only visible rows need artwork.
      viewerOnlyIds = new Set<number>();
      if (showAll) {
        for (const bucket of nextSelection.groups.values()) {
          for (const entry of bucket) if (entry.viewerOnly) viewerOnlyIds.add(entry.id);
        }
      }

      const rowHeight = readRowHeight(root);
      const nonEmptyGroups = [...nextSelection.groups.values()].filter(bucket => bucket.length > 0).length;
      const estimatedHeight = nextSelection.total * rowHeight + nonEmptyGroups * 110;
      const listTop = listTopPosition(root);
      const willScrollToTop = mode === 'enter' && shouldScrollToListTop(scrollY, listTop, estimatedHeight, innerHeight);

      cleanupMotionLayer();
      const prevScrollY = scrollY;
      const before = willScrollToTop
        ? emptyCapturedState()
        : mode === 'enter'
          ? captureNormalState(groups)
          : captureCompareState(groups);
      if (!willScrollToTop) groups.style.minHeight = `${groups.offsetHeight}px`;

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
      if (!willScrollToTop) {
        if (scrollY !== prevScrollY) window.scrollTo(0, prevScrollY);
        groups.style.minHeight = '';
      }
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
        markFailureHandled(err);
        showToast({kind: 'error', message: 'Comparison unavailable. Please try again.', shortMessage: 'Comparison failed.', key: 'profile-compare-error'});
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
    rowFetchController = null;
    rowFlights.clear();
    setLoading(false);

    cleanupMotionLayer();
    pendingHydrationPaint = false;
    const prevScrollY = scrollY;
    const visibleCompare = restoreMotion ? captureCompareState(groups) : null;
    if (restoreMotion) groups.style.minHeight = `${groups.offsetHeight}px`;
    for (const {section} of compareSections.values()) section.remove();
    compareSections.clear();
    if (compareEmptyEl) compareEmptyEl.hidden = true;
    delete root.dataset.compareEmpty;
    selection = null;
    viewerStates.clear();
    viewerOnlyIds.clear();
    serverRowsById.clear();

    host.setStatusCounts(null);
    host.setCompareActive(false);
    syncControlStates();
    if (restoreMotion) {
      if (scrollY !== prevScrollY) window.scrollTo(0, prevScrollY);
      groups.style.minHeight = '';
    }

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
    if (event.key === 'Escape' && active && !document.querySelector('dialog[open], .mobile-navigation-panel:popover-open')) {
      close();
      if (matchMedia('(min-width: 1041px)').matches) button.focus();
    }
  }, {signal});

  root.addEventListener('anylist:list-filters-changed', () => {
    if (active) void refreshCompare('update');
  }, {signal});

  warmCompare();
  panel.addEventListener('anylist:panel-active', () => {
    warmCompare();
    syncControlStates();
  }, {signal});

  panel.addEventListener('anylist:panel-inactive', () => {
    if (active) close(false);
    mobilePortal.hidden = true;
  }, {signal});

  signal.addEventListener('abort', () => {
    mountedCompareButtons.delete(button);
    fetchController?.abort();
    rowFetchController?.abort();
    rowFetchController = null;
    rowFlights.clear();
    cancelAnimationFrame(renderFrame);
    cleanupMotionLayer();
    mobilePortal.remove();
  }, {once: true});

  syncControlStates();
  if (host.autoOpen) open();
}

import { responsiveArtwork } from './responsive-artwork';
import { scoreLabel } from './tracker';

type CompareRow = {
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
  extraCells: { rect: DOMRect; text: string; align: string }[];
};

type CapturedState = {
  rows: Map<string, CapturedRow>;
  nonMatchedRows: { rect: DOMRect; html: string; className: string }[];
  removedHeaders: { rect: DOMRect; text: string }[];
  scoreHeaderRect: DOMRect | null;
  viewerHeaderRect: DOMRect | null;
};

const COMPARE_DURATION = 340;
const FOLD_DURATION = 240;
const EASE_OUT = 'cubic-bezier(0.22, 1, 0.36, 1)';
const EASE_IN = 'cubic-bezier(0.4, 0, 0.2, 1)';
const HEART_SVG = '<svg class="ui-icon-svg" aria-hidden="true" focusable="false" viewBox="0 0 512 512"><path fill="currentColor" d="M47.6 300.4L228.3 469.1c7.5 7 17.4 10.9 27.7 10.9s20.2-3.9 27.7-10.9L464.4 300.4c30.4-28.3 47.6-68 47.6-109.5v-5.8c0-69.9-50.5-129.5-119.4-141C347 36.5 300.6 51.4 268 84L256 96 244 84c-32.6-32.6-79-47.5-124.6-39.9C50.5 55.6 0 115.2 0 185.1v5.8c0 41.5 17.2 81.2 47.6 109.5z"/></svg>';

const escapeHtml = (value: unknown) => String(value ?? '').replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[char]!));

const rowKey = (row: CompareRow) => String(row.list_id ?? row.id);
const prefersReducedMotion = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
const inViewport = (rect: DOMRect) => rect.height > 0 && rect.bottom > -80 && rect.top < innerHeight + 80;

function readRowHeight(root: HTMLElement): number {
  return parseFloat(getComputedStyle(root).getPropertyValue('--list-row-height')) || (innerWidth <= 650 ? 68 : 56);
}

function captureNormalRows(groups: HTMLElement, keepKeys: Set<string>): CapturedState {
  const rows = new Map<string, CapturedRow>();
  const nonMatchedRows: CapturedState['nonMatchedRows'] = [];
  const removedHeaders: CapturedState['removedHeaders'] = [];
  let scoreHeaderRect: DOMRect | null = null;

  const firstVisibleSection = [...groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden])')]
    .find(section => inViewport(section.getBoundingClientRect()));
  if (firstVisibleSection) {
    const head = firstVisibleSection.querySelector<HTMLElement>('.entry-head');
    if (head && inViewport(head.getBoundingClientRect())) {
      const scoreHead = head.querySelector<HTMLElement>('.entry-score-column') || head.children[2] as HTMLElement | undefined;
      if (scoreHead) scoreHeaderRect = scoreHead.getBoundingClientRect();
      head.querySelectorAll<HTMLElement>('.entry-progress-column, .game-hours-column, .entry-type-column, .game-achievements-column').forEach(cell => {
        const rect = cell.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0) {
          removedHeaders.push({ rect, text: cell.textContent?.trim() || '' });
        }
      });
    }
  }

  groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden]) [data-list-entry]').forEach(node => {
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
          extraCells.push({ rect: cellRect, text, align: getComputedStyle(cell).textAlign });
        }
      });
      rows.set(key, {
        rect,
        scoreRect: scoreEl ? scoreEl.getBoundingClientRect() : null,
        extraCells,
      });
    } else if (nonMatchedRows.length < 18) {
      nonMatchedRows.push({ rect, html: rowEl.innerHTML, className: rowEl.className });
    }
  });

  return { rows, nonMatchedRows, removedHeaders, scoreHeaderRect, viewerHeaderRect: null };
}

function captureCompareRows(section: HTMLElement, keepKeys?: Set<string>): CapturedState {
  const rows = new Map<string, CapturedRow>();
  const nonMatchedRows: CapturedState['nonMatchedRows'] = [];
  const head = section.querySelector<HTMLElement>('.compare-entry-head');
  const scoreHeaderRect = head?.querySelector<HTMLElement>('[data-compare-sort="target"]')?.getBoundingClientRect() ?? null;
  const viewerHeaderRect = head?.querySelector<HTMLElement>('[data-compare-sort="viewer"]')?.getBoundingClientRect() ?? null;
  const removedHeaders: CapturedState['removedHeaders'] = [];
  if (viewerHeaderRect && viewerHeaderRect.width > 0) {
    removedHeaders.push({ rect: viewerHeaderRect, text: head?.querySelector<HTMLElement>('[data-compare-sort="viewer"]')?.textContent?.trim() || 'You' });
  }

  section.querySelectorAll<HTMLElement>('[data-compare-entry]').forEach(node => {
    const rowEl = node.querySelector<HTMLElement>('.entry-row') || node;
    const rect = rowEl.getBoundingClientRect();
    if (!inViewport(rect)) return;
    const key = node.dataset.compareEntry || '';
    const keep = !keepKeys || keepKeys.has(key);
    if (keep) {
      const targetScore = rowEl.querySelector<HTMLElement>('.compare-score-target');
      const viewerScore = rowEl.querySelector<HTMLElement>('.compare-score-viewer');
      const extraCells: CapturedRow['extraCells'] = [];
      if (viewerScore) {
        const vr = viewerScore.getBoundingClientRect();
        if (vr.width > 0 && vr.height > 0) {
          extraCells.push({ rect: vr, text: viewerScore.textContent?.trim() || '', align: 'center' });
        }
      }
      rows.set(key, {
        rect,
        scoreRect: targetScore ? targetScore.getBoundingClientRect() : null,
        extraCells,
      });
    } else if (nonMatchedRows.length < 18) {
      nonMatchedRows.push({ rect, html: rowEl.innerHTML, className: rowEl.className });
    }
  });

  return { rows, nonMatchedRows, removedHeaders, scoreHeaderRect, viewerHeaderRect };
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
  removedCells: { rect: DOMRect; text: string; isHeader?: boolean }[],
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
        { opacity: 1, transform: 'scaleY(1) translateY(0px)' },
        { opacity: 0, transform: 'scaleY(0.18) translateY(-6px)' },
      ],
      { duration: FOLD_DURATION, easing: EASE_IN, fill: 'forwards' },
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
        { opacity: 0.92, transform: 'translateX(0px) scaleX(1)' },
        { opacity: 0, transform: 'translateX(14px) scaleX(0.76)' },
      ],
      { duration: FOLD_DURATION, easing: EASE_IN, fill: 'forwards' },
    ));
  }

  return animations;
}

function mountCompare() {
  document.querySelectorAll<HTMLButtonElement>('[data-profile-compare]').forEach(button => {
    if (button.dataset.compareMounted) return;
    button.dataset.compareMounted = 'yes';
    const root = button.closest<HTMLElement>('[data-virtual-list]');
    const groups = root?.querySelector<HTMLElement>('#entry-groups');
    const emptyEl = root?.querySelector<HTMLElement>('#list-empty');
    if (!root || !groups) return;

    const domain = button.dataset.compareDomain === 'game' ? 'game' : 'screen';
    const username = button.dataset.compareUsername || '';
    const scope = button.dataset.compareScope || 'all';
    const pageController = new AbortController();
    const { signal } = pageController;
    document.addEventListener('astro:before-swap', () => pageController.abort(), { signal, once: true });

    let active = false;
    let showAll = false;
    let sort: 'target' | 'viewer' = 'target';
    let rows: CompareRow[] = [];
    let viewerColor = document.body.dataset.themeViewerColor || '#3db4f2';
    let compareSection: HTMLElement | null = null;
    let compareWindow: HTMLElement | null = null;
    let activeMotionLayer: HTMLElement | null = null;
    let fetchController: AbortController | null = null;
    let renderFrame = 0;
    let renderedSlice = '';

    const getTargetColor = () => document.body.dataset.themeOwnerColor || '#3db4f2';
    const getViewerDisplayColor = () => {
      const target = getTargetColor();
      return viewerColor.toLowerCase() === target.toLowerCase()
        ? `color-mix(in srgb, ${viewerColor} 64%, white)`
        : viewerColor;
    };

    const readActiveFilters = (): URLSearchParams => {
      const params = new URLSearchParams({ show_all: String(showAll), sort });
      const form = root.querySelector<HTMLFormElement>('[data-list-filter-form]');
      if (form) {
        const data = new FormData(form);
        for (const key of ['status', 'q', 'genre', 'year']) {
          const val = String(data.get(key) ?? '').trim();
          if (val && val !== 'all' && val !== '0') params.set(key, val);
        }
        if (String(data.get('favorites') ?? '') === 'true' || root.dataset.favorites === 'true') {
          params.set('favorites', 'true');
        }
      } else {
        const current = new URLSearchParams(location.search);
        for (const key of ['status', 'q', 'genre', 'year', 'favorites']) {
          const val = current.get(key);
          if (val !== null) params.set(key, val);
        }
      }
      return params;
    };

    const buildRowHtml = (row: CompareRow, index: number, rowHeight: number) => {
      const id = row.id ?? row.list_id;
      const key = rowKey(row);
      const rawArt = row.poster || row.image_url || '';
      const artwork = responsiveArtwork(rawArt, {
        size: domain === 'game' ? 'w185' : 'w342',
        sizes: '(max-width:650px) 44px, 40px',
        route: 'direct',
      });
      const href = domain === 'game' ? `/games/${id}` : `/title/${id}`;
      const targetScore = scoreLabel(row.score);
      const myScore = scoreLabel(row.compare_score);
      const hasBoth = row.score != null && row.compare_score != null;
      const diff = hasBoth ? Number((row.compare_score! - row.score!).toFixed(1)) : null;
      const coverHtml = artwork?.src
        ? `<img class="entry-cover" src="${escapeHtml(artwork.src)}"${artwork.srcset ? ` srcset="${escapeHtml(artwork.srcset)}" sizes="${escapeHtml(artwork.sizes || '40px')}"` : ''} alt="" loading="lazy"/>`
        : '<span class="entry-cover"></span>';
      const heartHtml = row.favorite
        ? `<span class="row-favorite" aria-label="Favorite"><span class="ui-icon">${HEART_SVG}</span></span>`
        : '';
      return `<div class="compare-entry-slot" data-compare-entry="${escapeHtml(key)}" style="--list-row:${index};transform:translateY(${index * rowHeight}px)">
        <article class="entry-row compare-entry-row" data-compare-diff="${diff != null && diff > 0 ? 'higher' : diff != null && diff < 0 ? 'lower' : 'even'}">
          <div class="entry-thumbnail" ${rawArt ? `data-preview-src="${escapeHtml(rawArt)}" data-artwork-path="${escapeHtml(rawArt)}"` : ''}>${coverHtml}</div>
          <div class="entry-title">
            <div class="list-title-main">
              <a class="entry-title-link" href="${href}">${escapeHtml(row.title)}${heartHtml}</a>
            </div>
          </div>
          <span class="entry-score compare-score-target" aria-label="${escapeHtml(username)} score">${escapeHtml(targetScore)}</span>
          <span class="entry-score compare-score-viewer" aria-label="Your score">${escapeHtml(myScore)}</span>
        </article>
      </div>`;
    };

    const paintVisibleWindow = (force = false) => {
      renderFrame = 0;
      if (!active || !compareWindow) return;
      const rowHeight = readRowHeight(root);
      compareWindow.style.height = `${rows.length * rowHeight}px`;
      if (!rows.length) {
        compareWindow.replaceChildren();
        renderedSlice = '';
        return;
      }
      const rect = compareWindow.getBoundingClientRect();
      const overscan = 10;
      const start = Math.max(0, Math.floor(-rect.top / rowHeight) - overscan);
      const visibleCount = Math.ceil(innerHeight / rowHeight) + overscan * 2;
      const end = Math.min(rows.length, start + visibleCount);
      const sliceKey = `${start}:${end}:${rowHeight}:${rows.length}`;
      if (!force && sliceKey === renderedSlice) return;
      renderedSlice = sliceKey;
      const chunks: string[] = [];
      for (let i = start; i < end; i++) chunks.push(buildRowHtml(rows[i], i, rowHeight));
      compareWindow.innerHTML = chunks.join('');
    };

    const scheduleWindow = () => {
      if (!active || renderFrame || signal.aborted) return;
      renderFrame = requestAnimationFrame(() => paintVisibleWindow(false));
    };

    const ensureSection = () => {
      if (compareSection) return compareSection;
      const targetColor = getTargetColor();
      const myColor = getViewerDisplayColor();
      const section = document.createElement('section');
      section.className = 'status-section compare-section';
      section.dataset.compareSection = 'true';
      section.setAttribute('aria-label', 'Score comparison');
      section.style.setProperty('--compare-target', targetColor);
      section.style.setProperty('--compare-viewer', myColor);
      section.innerHTML = `
        <div class="compare-section-header">
          <div class="compare-heading-group">
            <h2>Comparison</h2>
            <span class="compare-count" data-compare-count></span>
          </div>
          <div class="compare-mode-switch" role="radiogroup" aria-label="Comparison scope">
            <button type="button" role="radio" data-compare-scope-btn="shared" aria-checked="${String(!showAll)}">Shared</button>
            <button type="button" role="radio" data-compare-scope-btn="all" aria-checked="${String(showAll)}">All</button>
          </div>
        </div>
        <div class="entry-table compare-entry-table">
          <div class="entry-head compare-entry-head">
            <span class="entry-cover-column" aria-hidden="true"></span>
            <span class="entry-title-column">Title</span>
            <span class="compare-head-cell">
              <button type="button" class="compare-sort-btn compare-sort-target" data-compare-sort="target" aria-pressed="${String(sort === 'target')}">
                <span class="compare-color-dot" aria-hidden="true"></span>
                <span>${escapeHtml(username || 'Their')}</span>
              </button>
            </span>
            <span class="compare-head-cell">
              <button type="button" class="compare-sort-btn compare-sort-viewer" data-compare-sort="viewer" aria-pressed="${String(sort === 'viewer')}">
                <span class="compare-color-dot" aria-hidden="true"></span>
                <span>You</span>
              </button>
            </span>
          </div>
          <div class="compare-list-window" data-compare-window></div>
          <p class="compare-empty" data-compare-empty hidden>No titles have scores from both profiles.</p>
        </div>
      `;
      section.querySelectorAll<HTMLButtonElement>('[data-compare-scope-btn]').forEach(btn => {
        btn.addEventListener('click', () => {
          const nextAll = btn.dataset.compareScopeBtn === 'all';
          if (nextAll === showAll) return;
          showAll = nextAll;
          syncSectionControls();
          void refreshCompare('update');
        });
      });
      section.querySelectorAll<HTMLButtonElement>('[data-compare-sort]').forEach(btn => {
        btn.addEventListener('click', () => {
          const nextSort = btn.dataset.compareSort === 'viewer' ? 'viewer' : 'target';
          if (nextSort === sort) return;
          sort = nextSort;
          syncSectionControls();
          void refreshCompare('update');
        });
      });
      groups.prepend(section);
      compareSection = section;
      compareWindow = section.querySelector<HTMLElement>('[data-compare-window]');
      return section;
    };

    const syncSectionControls = () => {
      if (!compareSection) return;
      compareSection.style.setProperty('--compare-target', getTargetColor());
      compareSection.style.setProperty('--compare-viewer', getViewerDisplayColor());
      const countEl = compareSection.querySelector<HTMLElement>('[data-compare-count]');
      if (countEl) countEl.textContent = rows.length ? String(rows.length) : '';
      compareSection.querySelectorAll<HTMLButtonElement>('[data-compare-scope-btn]').forEach(btn => {
        btn.setAttribute('aria-checked', String((btn.dataset.compareScopeBtn === 'all') === showAll));
      });
      compareSection.querySelectorAll<HTMLButtonElement>('[data-compare-sort]').forEach(btn => {
        btn.setAttribute('aria-pressed', String(btn.dataset.compareSort === sort));
      });
      const emptyMsg = compareSection.querySelector<HTMLElement>('[data-compare-empty]');
      if (emptyMsg) {
        emptyMsg.textContent = showAll ? 'No matching titles to compare.' : 'No titles have scores from both profiles.';
        emptyMsg.hidden = rows.length > 0;
      }
    };

    const cleanupMotionLayer = () => {
      activeMotionLayer?.remove();
      activeMotionLayer = null;
    };

    const runEnterOrUpdateMotion = (before: CapturedState, mode: 'enter' | 'update') => {
      if (prefersReducedMotion() || !compareSection) return;
      cleanupMotionLayer();
      const origin = groups.getBoundingClientRect();
      const layer = spawnGhostLayer(groups);
      activeMotionLayer = layer;
      const animations: Animation[] = [];

      const removedCells: { rect: DOMRect; text: string; isHeader?: boolean }[] = [
        ...before.removedHeaders.map(h => ({ ...h, isHeader: true })),
      ];
      if (mode === 'enter') {
        for (const captured of before.rows.values()) {
          for (const extra of captured.extraCells) removedCells.push({ rect: extra.rect, text: extra.text });
        }
      }
      animations.push(...animateDepartingGhosts(layer, origin, before.nonMatchedRows, removedCells));

      // Header column FLIP + arrival for You header
      const head = compareSection.querySelector<HTMLElement>('.compare-entry-head');
      if (head && mode === 'enter') {
        const targetHead = head.querySelector<HTMLElement>('[data-compare-sort="target"]');
        const viewerHead = head.querySelector<HTMLElement>('[data-compare-sort="viewer"]');
        if (targetHead && before.scoreHeaderRect) {
          const dx = before.scoreHeaderRect.left - targetHead.getBoundingClientRect().left;
          if (Math.abs(dx) > 1) {
            animations.push(targetHead.animate(
              [{ transform: `translateX(${dx}px)` }, { transform: 'translateX(0px)' }],
              { duration: COMPARE_DURATION, easing: EASE_OUT },
            ));
          }
        }
        if (viewerHead) {
          animations.push(viewerHead.animate(
            [{ opacity: 0, transform: 'translateX(14px)' }, { opacity: 1, transform: 'translateX(0px)' }],
            { duration: COMPARE_DURATION, delay: 40, easing: EASE_OUT, fill: 'backwards' },
          ));
        }
        const sectionHead = compareSection.querySelector<HTMLElement>('.compare-section-header');
        if (sectionHead) {
          animations.push(sectionHead.animate(
            [{ opacity: 0, transform: 'translateY(-4px)' }, { opacity: 1, transform: 'translateY(0px)' }],
            { duration: 240, easing: EASE_OUT },
          ));
        }
      }

      // Row FLIP + Score column glide + You column slide-in + New row unfold
      let newlyEntered = 0;
      compareSection.querySelectorAll<HTMLElement>('[data-compare-entry]').forEach(slot => {
        const rowEl = slot.querySelector<HTMLElement>('.entry-row');
        if (!rowEl) return;
        const rect = rowEl.getBoundingClientRect();
        if (!inViewport(rect)) return;
        const key = slot.dataset.compareEntry || '';
        const prev = before.rows.get(key);
        if (prev) {
          const dy = prev.rect.top - rect.top;
          if (Math.abs(dy) > 1) {
            animations.push(rowEl.animate(
              [{ transform: `translateY(${dy}px)` }, { transform: 'translateY(0px)' }],
              { duration: COMPARE_DURATION, easing: EASE_OUT },
            ));
          }
          if (mode === 'enter') {
            const targetCell = rowEl.querySelector<HTMLElement>('.compare-score-target');
            const viewerCell = rowEl.querySelector<HTMLElement>('.compare-score-viewer');
            if (targetCell && prev.scoreRect) {
              const dx = prev.scoreRect.left - targetCell.getBoundingClientRect().left;
              if (Math.abs(dx) > 1) {
                animations.push(targetCell.animate(
                  [{ transform: `translateX(${dx}px)` }, { transform: 'translateX(0px)' }],
                  { duration: COMPARE_DURATION, easing: EASE_OUT },
                ));
              }
            }
            if (viewerCell) {
              animations.push(viewerCell.animate(
                [{ opacity: 0, transform: 'translateX(14px)' }, { opacity: 1, transform: 'translateX(0px)' }],
                { duration: COMPARE_DURATION, delay: 45, easing: EASE_OUT, fill: 'backwards' },
              ));
            }
          }
        } else {
          const stagger = Math.min(newlyEntered * 16, 120);
          newlyEntered++;
          animations.push(rowEl.animate(
            [
              { opacity: 0, transform: 'translateY(10px) scaleY(0.92)' },
              { opacity: 1, transform: 'translateY(0px) scaleY(1)' },
            ],
            { duration: COMPARE_DURATION, delay: stagger, easing: EASE_OUT, fill: 'backwards' },
          ));
        }
      });

      Promise.allSettled(animations.map(a => a.finished)).then(() => {
        if (activeMotionLayer === layer) cleanupMotionLayer();
      });
    };

    const runExitMotion = (before: CapturedState) => {
      if (prefersReducedMotion()) return;
      cleanupMotionLayer();
      const origin = groups.getBoundingClientRect();
      const layer = spawnGhostLayer(groups);
      activeMotionLayer = layer;
      const animations: Animation[] = [];

      const removedCells: { rect: DOMRect; text: string; isHeader?: boolean }[] = [
        ...before.removedHeaders.map(h => ({ ...h, isHeader: true })),
      ];
      for (const captured of before.rows.values()) {
        for (const extra of captured.extraCells) removedCells.push({ rect: extra.rect, text: extra.text });
      }
      animations.push(...animateDepartingGhosts(layer, origin, before.nonMatchedRows, removedCells));

      // Header cells glide back
      const firstVisibleSection = [...groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden])')]
        .find(section => inViewport(section.getBoundingClientRect()));
      if (firstVisibleSection) {
        const head = firstVisibleSection.querySelector<HTMLElement>('.entry-head');
        if (head) {
          const scoreHead = head.querySelector<HTMLElement>('.entry-score-column') || head.children[2] as HTMLElement | undefined;
          if (scoreHead && before.scoreHeaderRect) {
            const dx = before.scoreHeaderRect.left - scoreHead.getBoundingClientRect().left;
            if (Math.abs(dx) > 1) {
              animations.push(scoreHead.animate(
                [{ transform: `translateX(${dx}px)` }, { transform: 'translateX(0px)' }],
                { duration: COMPARE_DURATION, easing: EASE_OUT },
              ));
            }
          }
          head.querySelectorAll<HTMLElement>('.entry-progress-column, .game-hours-column, .entry-type-column, .game-achievements-column').forEach(cell => {
            animations.push(cell.animate(
              [{ opacity: 0, transform: 'translateX(-12px)' }, { opacity: 1, transform: 'translateX(0px)' }],
              { duration: COMPARE_DURATION, delay: 40, easing: EASE_OUT, fill: 'backwards' },
            ));
          });
        }
      }

      // Normal rows glide/unfold back into place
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
          if (Math.abs(dy) > 1) {
            animations.push(rowEl.animate(
              [{ transform: `translateY(${dy}px)` }, { transform: 'translateY(0px)' }],
              { duration: COMPARE_DURATION, easing: EASE_OUT },
            ));
          }
          const scoreCell = rowEl.querySelector<HTMLElement>('.entry-score');
          if (scoreCell && prev.scoreRect) {
            const dx = prev.scoreRect.left - scoreCell.getBoundingClientRect().left;
            if (Math.abs(dx) > 1) {
              animations.push(scoreCell.animate(
                [{ transform: `translateX(${dx}px)` }, { transform: 'translateX(0px)' }],
                { duration: COMPARE_DURATION, easing: EASE_OUT },
              ));
            }
          }
          rowEl.querySelectorAll<HTMLElement>('.entry-progress, .entry-type, .game-list-achievements').forEach(cell => {
            animations.push(cell.animate(
              [{ opacity: 0, transform: 'translateX(-12px)' }, { opacity: 1, transform: 'translateX(0px)' }],
              { duration: COMPARE_DURATION, delay: 45, easing: EASE_OUT, fill: 'backwards' },
            ));
          });
        } else {
          const stagger = Math.min(returningCount * 14, 110);
          returningCount++;
          animations.push(rowEl.animate(
            [
              { opacity: 0, transform: 'translateY(8px) scaleY(0.92)' },
              { opacity: 1, transform: 'translateY(0px) scaleY(1)' },
            ],
            { duration: COMPARE_DURATION, delay: stagger, easing: EASE_OUT, fill: 'backwards' },
          ));
        }
      });

      Promise.allSettled(animations.map(a => a.finished)).then(() => {
        if (activeMotionLayer === layer) cleanupMotionLayer();
      });
    };

    const refreshCompare = async (mode: 'enter' | 'update') => {
      fetchController?.abort();
      const currentFetch = new AbortController();
      fetchController = currentFetch;
      const readSignal = AbortSignal.any([signal, currentFetch.signal]);

      button.dataset.compareLoading = 'true';
      compareSection?.setAttribute('aria-busy', 'true');
      try {
        const encodedUser = encodeURIComponent(username);
        const endpoint = domain === 'game'
          ? `/api/proxy/tracking/games/users/${encodedUser}/compare`
          : `/api/proxy/tracking/profile/${encodedUser}/${scope}/compare`;
        const params = readActiveFilters();
        const response = await fetch(`${endpoint}?${params}`, { cache: 'no-store', signal: readSignal });
        if (!response.ok) throw new Error('Comparison unavailable');
        const payload = await response.json() as { results?: CompareRow[]; viewer_profile_color?: string };
        if (readSignal.aborted || !active) return;

        if (payload.viewer_profile_color) viewerColor = payload.viewer_profile_color;
        const nextRows = Array.isArray(payload.results) ? payload.results : [];
        const nextKeys = new Set(nextRows.map(rowKey));

        // Capture BEFORE geometry immediately prior to mutating the DOM!
        const before = mode === 'enter'
          ? captureNormalRows(groups, nextKeys)
          : compareSection
            ? captureCompareRows(compareSection, nextKeys)
            : { rows: new Map(), nonMatchedRows: [], removedHeaders: [], scoreHeaderRect: null, viewerHeaderRect: null };

        rows = nextRows;

        if (mode === 'enter') {
          root.dataset.compareActive = 'true';
          root.dispatchEvent(new CustomEvent('anylist:compare-toggle', { detail: { active: true } }));
          groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]').forEach(section => { section.hidden = true; });
          if (emptyEl) emptyEl.hidden = true;
        }

        ensureSection();
        syncSectionControls();
        paintVisibleWindow(true);
        runEnterOrUpdateMotion(before, mode);
      } catch (err) {
        if ((err as Error)?.name === 'AbortError' || readSignal.aborted) return;
        if (mode === 'enter') {
          active = false;
          button.setAttribute('aria-pressed', 'false');
          delete root.dataset.compareActive;
          return;
        }
        if (compareSection) {
          const emptyMsg = compareSection.querySelector<HTMLElement>('[data-compare-empty]');
          if (emptyMsg) {
            emptyMsg.textContent = 'Comparison is temporarily unavailable.';
            emptyMsg.hidden = false;
          }
        }
      } finally {
        if (fetchController === currentFetch) {
          delete button.dataset.compareLoading;
          compareSection?.removeAttribute('aria-busy');
        }
      }
    };

    const open = () => {
      if (active) return;
      active = true;
      button.setAttribute('aria-pressed', 'true');
      void refreshCompare('enter');
    };

    const close = () => {
      if (!active) return;
      active = false;
      fetchController?.abort();
      delete button.dataset.compareLoading;
      button.setAttribute('aria-pressed', 'false');

      // Determine which currently visible normal rows will match our compare rows
      const visibleCompare = compareSection ? captureCompareRows(compareSection) : null;
      compareSection?.remove();
      compareSection = null;
      compareWindow = null;
      renderedSlice = '';

      delete root.dataset.compareActive;
      // Virtual list restores section visibility and renders mounted rows synchronously!
      root.dispatchEvent(new CustomEvent('anylist:compare-toggle', { detail: { active: false } }));

      if (visibleCompare) {
        // Re-partition visibleCompare into rows that still exist in the restored normal list vs compare-only rows
        const restoredIds = new Set(
          [...groups.querySelectorAll<HTMLElement>(':scope > [data-list-group]:not([hidden]) [data-list-entry]')]
            .map(node => node.dataset.listEntry || ''),
        );
        const keepRows = new Map<string, CapturedRow>();
        const exitingRows: CapturedState['nonMatchedRows'] = [...visibleCompare.nonMatchedRows];
        for (const [key, data] of visibleCompare.rows) {
          if (restoredIds.has(key)) keepRows.set(key, data);
          else {
            // Simple fade-fold placeholder for compare-only rows (e.g. from "All" mode)
            exitingRows.push({ rect: data.rect, html: '', className: 'entry-row compare-entry-row' });
          }
        }
        runExitMotion({
          ...visibleCompare,
          rows: keepRows,
          nonMatchedRows: exitingRows,
        });
      }
    };

    button.addEventListener('click', () => (active ? close() : open()), { signal });
    window.addEventListener('scroll', scheduleWindow, { passive: true, signal });
    window.addEventListener('resize', () => { if (active) paintVisibleWindow(true); }, { signal });
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && active && !document.querySelector('dialog[open]')) {
        close();
        button.focus();
      }
    }, { signal });
    root.addEventListener('anylist:list-filters-changed', () => {
      if (active) void refreshCompare('update');
    }, { signal });
    signal.addEventListener('abort', () => {
      fetchController?.abort();
      cancelAnimationFrame(renderFrame);
      cleanupMotionLayer();
    }, { once: true });
  });
}

document.addEventListener('astro:page-load', mountCompare);
if (document.readyState !== 'loading') mountCompare();

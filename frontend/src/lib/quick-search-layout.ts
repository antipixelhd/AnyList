/** Keep the first row in reading order, then use the earliest free space. */
export function quickSearchPanelPositions(heights: number[], columns: number, gap: number) {
  const ends = Array<number>(columns).fill(0);
  return heights.map((height, index) => {
    const column = index < columns ? index : ends.indexOf(Math.min(...ends));
    const top = ends[column];
    ends[column] = top + height + gap;
    return {column: column + 1, top, height};
  });
}

export type QuickSearchPoint = {x: number; y: number};
export type QuickSearchRect = {left: number; top: number; right: number; bottom: number};

/** Expand a visual region by the forgiving hit area used by Quick Search. */
export function expandQuickSearchRegion(rect: QuickSearchRect, horizontal = 18, top = 12, bottom = 0): QuickSearchRect {
  return {
    left: rect.left - horizontal,
    top: rect.top - top,
    right: rect.right + horizontal,
    bottom: rect.bottom + bottom,
  };
}

/** Return whether a pointer is inside any of the keep-open regions. */
export function quickSearchPointInRegions(point: QuickSearchPoint, regions: readonly QuickSearchRect[]): boolean {
  return regions.some(region => point.x >= region.left && point.x <= region.right
    && point.y >= region.top && point.y <= region.bottom);
}

function clientRect(element: Element): QuickSearchRect {
  const rect = element.getBoundingClientRect();
  return {left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom};
}

/** Return whether an event landed on an empty backdrop container (dialog or results grid). */
export function isQuickSearchBackdropTarget(
  target: EventTarget | null,
  dialog: Element,
  resultShell: Element | null,
): boolean {
  return target === dialog || (resultShell !== null && target === resultShell);
}

/**
 * Build independent keep-open regions from the currently rendered header and cards.
 * The regions deliberately do not use the dialog's overall bounding box, which can
 * extend to the bottom of a taller masonry column.
 */
export function quickSearchKeepOpenRegions(dialog: HTMLElement, maxResults = 8): QuickSearchRect[] {
  const regions: QuickSearchRect[] = [];
  const bar = dialog.querySelector<HTMLElement>('.quick-search-bar');
  const hint = dialog.querySelector<HTMLElement>('.quick-search-hint');
  const headerRects = [bar, hint].filter((element): element is HTMLElement => !!element && element.getClientRects().length > 0)
    .map(clientRect);
  if (headerRects.length) {
    const header = headerRects.reduce((merged, rect) => ({
      left: Math.min(merged.left, rect.left), top: Math.min(merged.top, rect.top),
      right: Math.max(merged.right, rect.right), bottom: Math.max(merged.bottom, rect.bottom),
    }));
    regions.push(expandQuickSearchRegion(header, 18, 14, 16));
  }
  const results = dialog.querySelector<HTMLElement>('.quick-search-results');
  const columnGap = results ? parseFloat(getComputedStyle(results).columnGap) || 0 : 0;
  const horizontal = Math.max(18, Math.ceil(columnGap / 2));
  for (const card of dialog.querySelectorAll<HTMLElement>('.quick-search-results > .quick-search-card')) {
    if (card.hidden || !card.getClientRects().length) continue;
    const count = Number(card.dataset.searchItemCount ?? card.querySelectorAll('.quick-search-result').length);
    const bottomBuffer = count < maxResults ? 18 : 0;
    regions.push(expandQuickSearchRegion(clientRect(card), horizontal, 16, bottomBuffer));
  }
  for (const selector of ['.quick-search-mobile-tabs', '.quick-search-state']) {
    const element = dialog.querySelector<HTMLElement>(selector);
    if (element && !element.hidden && element.getClientRects().length) {
      regions.push(expandQuickSearchRegion(clientRect(element), 18, 12, 12));
    }
  }
  return regions;
}

/** Keep layout measurements separate from result fetching and respond to panel resizes. */
export function mountQuickSearchLayout(shell: HTMLElement, phone: MediaQueryList, signal: AbortSignal) {
  const narrow = matchMedia('(max-width:1400px)');
  const reducedMotion = matchMedia('(prefers-reduced-motion:reduce)');
  const cards = [...shell.querySelectorAll<HTMLElement>(':scope > .quick-search-card')];
  const moves = new Map<HTMLElement, Animation>();
  let frame = 0;
  const clear = () => {
    shell.removeAttribute('data-masonry');
    for (const card of cards) { card.style.removeProperty('grid-column'); card.style.removeProperty('grid-row'); }
  };
  const layout = () => {
    if (signal.aborted || shell.hidden || phone.matches) { clear(); return; }
    const visible = cards.filter(card => !card.hidden);
    const columns = narrow.matches ? 2 : 3;
    if (visible.length <= columns) { clear(); return; }
    const heights = visible.map(card => card.offsetHeight);
    if (heights.some(height => !height)) { clear(); return; }
    const positions = quickSearchPanelPositions(heights, columns, parseFloat(getComputedStyle(shell).columnGap));
    for (let i = 0; i < visible.length; i++) {
      const {column, top, height} = positions[i];
      visible[i].style.gridColumn = String(column);
      visible[i].style.gridRow = `${top + 1} / span ${height}`;
    }
    shell.setAttribute('data-masonry', '');
  };
  const schedule = () => {
    if (!frame) frame = requestAnimationFrame(() => { frame = 0; layout(); });
  };
  const observer = new ResizeObserver(schedule);
  cards.forEach(card => observer.observe(card));
  phone.addEventListener('change', schedule, {signal});
  narrow.addEventListener('change', schedule, {signal});
  signal.addEventListener('abort', () => {
    observer.disconnect();
    cancelAnimationFrame(frame);
    moves.forEach(move => move.cancel());
    clear();
  }, {once:true});

  return (change: () => void) => {
    // Measure the running transition too, so another response can move a panel from where it is now.
    const before = new Map<HTMLElement, DOMRect>();
    if (!phone.matches && !reducedMotion.matches && !shell.hidden) {
      for (const card of cards) if (!card.hidden) before.set(card, card.getBoundingClientRect());
    }
    moves.forEach(move => move.cancel());
    moves.clear();
    change();
    layout();
    for (const [card, previous] of before) {
      if (shell.hidden || card.hidden) continue;
      const next = card.getBoundingClientRect();
      const x = previous.left - next.left, y = previous.top - next.top;
      if (Math.abs(x) < 1 && Math.abs(y) < 1) continue;
      const move = card.animate({translate: [`${x}px ${y}px`, '0px 0px']}, {duration: 230, easing: 'cubic-bezier(.2,.7,.2,1)'});
      moves.set(card, move);
      move.onfinish = () => { if (moves.get(card) === move) moves.delete(card); };
    }
  };
}

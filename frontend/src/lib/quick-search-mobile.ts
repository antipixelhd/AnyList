import type {SearchSection} from './quick-search-data.ts';

function normalize(value: string) {
  return value.toLowerCase().normalize('NFD').replace(/\p{M}/gu, '')
    .replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
}

export function createMobileSearchTabs() {
  let current = '', query = '';
  let manual: SearchSection | undefined;
  return {
    reset(value = '') {
      if (value && value === current) return;
      current = value;
      query = normalize(value);
      manual = undefined;
    },
    select(tab: SearchSection) { manual = tab; },
    get selected() { return manual; },
    best(available: SearchSection[], label: (tab: SearchSection) => string | undefined) {
      if (manual && available.includes(manual)) return manual;
      let best: SearchSection | undefined;
      let highest = 0;
      // Keep panel order for ties, independent of response arrival order.
      for (const tab of available) {
        const name = label(tab);
        if (!name || !query) continue;
        const text = normalize(name);
        const score = text === query ? 5
          : text.startsWith(query) ? 4
          : text.includes(' ' + query) ? 3
          : text.includes(query) ? 2 : 1;
        if (score > highest) {
          highest = score;
          best = tab;
        }
      }
      return best;
    },
  };
}

export function bindSearchSwipe(dialog: HTMLDialogElement, input: HTMLInputElement | null,
  enabled: () => boolean, step: (direction: number) => void, signal: AbortSignal) {
  let start: Touch | undefined;
  dialog.addEventListener('touchstart', event => {
    start = enabled() && event.target !== input && event.touches.length === 1
      ? event.touches[0] : undefined;
  }, {passive: true, signal});
  const reset = () => { start = undefined; };
  dialog.addEventListener('touchcancel', reset, {signal});
  dialog.addEventListener('close', reset, {signal});
  dialog.addEventListener('touchend', event => {
    const origin = start;
    reset();
    if (!origin || !enabled()) return;
    const touch = Array.from(event.changedTouches).find(t => t.identifier === origin.identifier);
    if (!touch) return;
    const dx = touch.clientX - origin.clientX, dy = touch.clientY - origin.clientY;
    if (Math.abs(dx) < 45 || Math.abs(dx) < Math.abs(dy) * 1.25) return;
    event.preventDefault();
    step(dx < 0 ? 1 : -1);
  }, {passive: false, signal});
  return reset;
}

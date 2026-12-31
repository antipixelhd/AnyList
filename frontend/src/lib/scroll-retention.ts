/**
 * One scroll owner for ClientRouter navigations. History entries carry only a
 * small opaque key and coordinates. The in-memory map keeps the state scoped
 * to this document and avoids retaining DOM or page data.
 */
type ScrollPoint = { x: number; y: number };
type ScrollRetention = {
  save(): void;
  restore(point: ScrollPoint): void;
  cancel(): void;
  destroy(): void;
};
type RetentionWindow = Window & { __anyListScrollRetention?: ScrollRetention };
import {pageScrollPosition} from './page-scroll-position.ts';

const KEY = '__anyListScrollKey';
const POINT = '__anyListScrollPoint';

const finitePoint = (value: unknown): ScrollPoint | undefined => {
  if (!value || typeof value !== 'object') return;
  const point = value as Record<string, unknown>;
  const x = Number(point.x), y = Number(point.y);
  return Number.isFinite(x) && Number.isFinite(y) && x >= 0 && y >= 0 ? { x, y } : undefined;
};

export function installScrollRetention(target: Window = window) {
  const existing = (target as RetentionWindow).__anyListScrollRetention;
  if (existing) return existing;
  const entries = new Map<string, ScrollPoint>();
  let cancelled = false;
  let restoring = false;
  let traversalPaused = false;
  let traversalSwap = false;
  let pendingTraversal: {key:string; point:ScrollPoint} | undefined;
  let observer: ResizeObserver | undefined;
  let mutation: MutationObserver | undefined;
  let timer: number | undefined;
  let saveFrame = 0;
  let restoreFrame = 0;
  let activeKey = '';
  let currentHref = target.location?.href || '';

  const state = () => (target.history.state && typeof target.history.state === 'object' ? target.history.state : {});
  const keyFor = (value = state()) => {
    const key = value[KEY];
    return typeof key === 'string' && key ? key : undefined;
  };
  const ensureKey = () => {
    const current = state();
    const key = keyFor(current) || `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
    if (current[KEY] !== key) target.history.replaceState({ ...current, [KEY]: key }, '');
    return key;
  };
  const pageY = () => pageScrollPosition(target.scrollY, (document.body as HTMLElement | undefined)?.style || ({position:'', top:''} as CSSStyleDeclaration));
  const saveMemory = () => {
    if (restoring || traversalPaused || !activeKey) return;
    entries.set(activeKey, { x: target.scrollX, y: pageY() });
  };
  const save = () => {
    if (restoring || traversalPaused) return;
    const key = ensureKey(), point = { x: target.scrollX, y: pageY() };
    activeKey = key;
    entries.set(key, point);
    const current = state();
    if (current[POINT]?.x !== point.x || current[POINT]?.y !== point.y) {
      target.history.replaceState({ ...current, [POINT]: point, scrollX: point.x, scrollY: point.y }, '');
    }
  };
  const stop = () => {
    if (timer !== undefined) target.clearTimeout(timer);
    timer = undefined;
    if (saveFrame) target.cancelAnimationFrame(saveFrame);
    if (restoreFrame) target.cancelAnimationFrame(restoreFrame);
    saveFrame = restoreFrame = 0;
    observer?.disconnect(); mutation?.disconnect(); observer = undefined; mutation = undefined;
    restoring = false;
  };
  const cancel = () => { if (restoring) { cancelled = true; stop(); } };
  const restore = (point: ScrollPoint) => {
    pendingTraversal = undefined;
    traversalPaused = false;
    stop(); cancelled = false; restoring = true;
    const started = performance.now();
    const apply = () => {
      if (cancelled || !restoring) return true;
      const max = Math.max(0, document.documentElement.scrollHeight - target.innerHeight);
      if (max >= point.y || performance.now() - started > 2200) {
        target.scrollTo({ left: point.x, top: Math.min(point.y, max), behavior: 'instant' as ScrollBehavior });
        if (Math.abs(target.scrollY - point.y) <= 2 || performance.now() - started > 2200) { stop(); return true; }
      }
      return false;
    };
    const settle = () => {
      if (apply()) return;
      restoreFrame = target.requestAnimationFrame(() => { restoreFrame = 0; settle(); });
    };
    observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(() => { if (!restoreFrame) restoreFrame = target.requestAnimationFrame(() => { restoreFrame = 0; settle(); }); }) : undefined;
    observer?.observe(document.documentElement);
    mutation = typeof MutationObserver !== 'undefined' ? new MutationObserver(() => { if (!restoreFrame) restoreFrame = target.requestAnimationFrame(() => { restoreFrame = 0; settle(); }); }) : undefined;
    if (document.body) mutation?.observe(document.body, { childList: true, subtree: true });
    settle();
    timer = target.setTimeout(stop, 2500);
  };
  const onTraverse = () => {
    // popstate fires while the outgoing document is still at its old scroll
    // position. Save that position under the outgoing entry before reading the
    // destination state.
    if (activeKey) entries.set(activeKey, { x: target.scrollX, y: pageY() });
    const nextHref = target.location?.href || '';
    let routeChanged = false;
    try {
      const prev = new URL(currentHref || nextHref);
      const next = new URL(nextHref || currentHref);
      routeChanged = prev.pathname !== next.pathname || prev.search !== next.search;
    } catch {
      routeChanged = nextHref !== currentHref;
    }
    currentHref = nextHref;
    const current = state(), key = keyFor(current), point = (key && entries.get(key)) || finitePoint(current[POINT]) || finitePoint({ x: current.scrollX, y: current.scrollY });
    activeKey = key || ensureKey();
    if (!point) return;
    pendingTraversal = {key: activeKey, point};
    traversalPaused = true;
    traversalSwap = routeChanged;
    if (!routeChanged) {
      queueMicrotask(() => {
        if (pendingTraversal && !traversalSwap) {
          const pending = pendingTraversal; pendingTraversal = undefined; traversalPaused = false; restore(pending.point);
        }
      });
    }
  };
  const onNavigation = (event: Event) => {
    // A traversal has already selected its destination point in popstate.
    // ClientRouter's swap must not cancel that pending async restoration.
    const transition = event as CustomEvent & { navigationType?: string; signal?: AbortSignal };
    if (transition.navigationType === 'traverse') {
      traversalSwap = true;
      transition.signal?.addEventListener('abort', () => {
        traversalSwap = false;
        traversalPaused = false;
        pendingTraversal = undefined;
      }, { once: true });
      return;
    }
    // Capture the outgoing page synchronously. A click can happen between the
    // last scroll frame and Astro's swap, and a fixed modal body stores its
    // real page offset in `top`.
    pendingTraversal = undefined;
    traversalPaused = false;
    traversalSwap = false;
    save();
    stop(); cancelled = true;
  };
  const onAfterSwap = () => {
    traversalSwap = false;
    if (!pendingTraversal) { traversalPaused = false; return; }
    const pending = pendingTraversal; pendingTraversal = undefined; traversalPaused = false; restore(pending.point);
  };
  const onUserInput = (event: Event) => {
    if (event.type === 'keydown') {
      const key = (event as KeyboardEvent).key;
      if (!['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(key)) return;
    }
    cancel();
  };
  activeKey = ensureKey();
  target.addEventListener('scrollend', save, { passive: true });
  target.addEventListener('scroll', () => {
    if (!restoring && !traversalPaused) {
      if (saveFrame) target.cancelAnimationFrame(saveFrame);
      saveFrame = target.requestAnimationFrame(() => { saveFrame = 0; saveMemory(); });
    }
  }, { passive: true });
  target.addEventListener('popstate', onTraverse, { capture: true });
  document.addEventListener('astro:before-preparation', onNavigation);
  document.addEventListener('astro:before-swap', onNavigation);
  document.addEventListener('astro:after-swap', onAfterSwap);
  document.addEventListener('astro:page-load', () => { currentHref = target.location?.href || currentHref; activeKey = ensureKey(); onAfterSwap(); });
  target.addEventListener('anylist:history-entry', () => { currentHref = target.location?.href || currentHref; activeKey = ensureKey(); });
  for (const event of ['wheel', 'touchstart', 'pointerdown', 'mousedown', 'keydown']) target.addEventListener(event, onUserInput, { passive: true, capture: true });
  const api = { save, restore, cancel: stop, destroy: () => { stop(); entries.clear(); } };
  (target as RetentionWindow).__anyListScrollRetention = api;
  return api;
}

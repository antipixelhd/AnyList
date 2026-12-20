type QuickSearchRuntime = typeof import('./quick-search');

let runtimePromise: Promise<QuickSearchRuntime> | undefined;
let runtimeReady = false;
let bootstrapped = false;
const importRuntime = () => runtimePromise ||= import('./quick-search');
const isShortcut = (event: KeyboardEvent) =>
  (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey &&
  !event.isComposing && (event.key.toLowerCase() === 's' || event.key.toLowerCase() === 'k');

export function bootstrapQuickSearch() {
  if (bootstrapped) return;
  bootstrapped = true;
  document.addEventListener('astro:page-load', () => {
    if (runtimeReady) void runtimePromise?.then(({mountQuickSearch}) => mountQuickSearch());
  });
  document.addEventListener('pointerover', event => {
    if ((event.target as Element | null)?.closest?.('[data-quick-search-open]')) void importRuntime().catch(() => { runtimePromise = undefined; });
  }, {capture: true, passive: true});
  document.addEventListener('click', event => {
    if (runtimeReady) return;
    const trigger = (event.target as Element | null)?.closest<HTMLElement>('[data-quick-search-open]');
    if (!trigger) return;
    event.preventDefault();
    event.stopPropagation();
    void importRuntime().then(({mountQuickSearch}) => {
      mountQuickSearch();
      runtimeReady = true;
      if (trigger.isConnected) trigger.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
    });
  }, {capture: true});
  document.addEventListener('keydown', event => {
    if (runtimeReady || !isShortcut(event)) return;
    event.preventDefault();
    event.stopPropagation();
    void importRuntime().then(({mountQuickSearch}) => {
      mountQuickSearch();
      runtimeReady = true;
      document.dispatchEvent(new KeyboardEvent('keydown', {
        key: event.key,
        code: event.code,
        bubbles: true,
        cancelable: true,
        ctrlKey: event.ctrlKey,
        metaKey: event.metaKey,
      }));
    });
  }, {capture: true});
}

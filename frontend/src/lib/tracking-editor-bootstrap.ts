type TrackingRuntime = typeof import('./tracking-editor-runtime');

const editorTriggerSelector = '[data-edit-entry],[data-edit-game],[data-open-editor],[data-quick-rate-id],[data-quick-rate-game]';
let runtimePromise: Promise<TrackingRuntime> | undefined;
let runtimeReady = false;
let bootstrapped = false;

const importRuntime = () => runtimePromise ||= import('./tracking-editor-runtime');
const prefetchRuntime = () => { void importRuntime().catch(() => { runtimePromise = undefined; }); };

function replayClick(event: MouseEvent, target: HTMLElement) {
  if (!target.isConnected) return;
  target.dispatchEvent(new MouseEvent('click', {
    bubbles: true,
    cancelable: true,
    view: window,
    detail: event.detail,
    screenX: event.screenX,
    screenY: event.screenY,
    clientX: event.clientX,
    clientY: event.clientY,
    ctrlKey: event.ctrlKey,
    shiftKey: event.shiftKey,
    altKey: event.altKey,
    metaKey: event.metaKey,
    button: event.button,
    buttons: event.buttons,
  }));
}

export function bootstrapTrackingEditor() {
  if (bootstrapped) return;
  bootstrapped = true;
  let idleScheduled = false;
  const schedulePrefetch = () => {
    if (idleScheduled || runtimePromise) return;
    idleScheduled = true;
    const run = () => { idleScheduled = false; prefetchRuntime(); };
    const idle = (window as Window & {requestIdleCallback?: (callback: () => void, options?: {timeout: number}) => number}).requestIdleCallback;
    if (idle) idle(run, {timeout: 1200});
    else window.setTimeout(run, 1200);
  };

  document.addEventListener('pointerover', event => {
    if ((event.target as Element | null)?.closest?.(editorTriggerSelector)) schedulePrefetch();
  }, {capture: true, passive: true});
  document.addEventListener('astro:page-load', () => {
    if (runtimeReady) void runtimePromise?.then(({ensureTrackingEditor}) => ensureTrackingEditor());
  });
  document.addEventListener('click', event => {
    if (runtimeReady) return;
    const target = (event.target as Element | null)?.closest<HTMLElement>(editorTriggerSelector);
    if (!target) return;
    event.preventDefault();
    event.stopPropagation();
    void importRuntime().then(({ensureTrackingEditor}) => {
      ensureTrackingEditor();
      runtimeReady = true;
      replayClick(event, target);
    });
  }, {capture: true});
  document.addEventListener('anylist:open-editor', event => {
    if (runtimeReady) return;
    event.preventDefault();
    event.stopPropagation();
    const detail = (event as CustomEvent<{opener?: HTMLElement}>).detail;
    void importRuntime().then(({ensureTrackingEditor}) => {
      ensureTrackingEditor();
      runtimeReady = true;
      document.dispatchEvent(new CustomEvent('anylist:open-editor', {
        bubbles: false,
        cancelable: true,
        detail,
      }));
    });
  }, {capture: true});
}

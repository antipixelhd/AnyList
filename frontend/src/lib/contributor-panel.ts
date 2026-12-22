import {LOADING_REVEAL_WAIT_MS,revealReadyContent} from './loading-reveal.ts';
import {scaleEntranceDuration,scaleEntranceFrames} from './scroll-motion.ts';
import {prepareContributorBanner} from './contributor-banner.ts';
import {localizeDateTimes} from './date-time-dom.ts';

// Run before first paint on a new visit or a shell handoff. Restored scroll
// positions and background validation keep already visible content stationary.
export function revealContributor(root: HTMLElement, signal: AbortSignal) {
  const view = root.ownerDocument?.defaultView;
  if (!view || signal.aborted || view.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  for (const element of root.querySelectorAll<HTMLElement>('.contributor-sidebar,.contributor-heading')) {
    revealReadyContent(element, signal, 8);
  }
  const cards = root.querySelectorAll<HTMLElement>('[data-contributor-works] .browse-card-body');
  for (const card of cards) {
    const bounds = card.getBoundingClientRect();
    if (bounds.top >= view.innerHeight) break;
    if (!bounds.width || bounds.bottom <= 0) continue;
    const animation = card.animate(scaleEntranceFrames, {duration:scaleEntranceDuration,easing:'linear'});
    const cancel = () => animation.cancel();
    signal.addEventListener('abort',cancel,{once:true});
    const cleanup = () => signal.removeEventListener('abort',cancel);
    void animation.finished.then(cleanup,cleanup);
  }
}

export async function requestContributorPanel(url: string, signal: AbortSignal) {
  const read = () => fetch(url, {signal, cache:'no-store', headers:{'X-Contributor-Panel':'1'}});
  let response = await read();
  // Only an unresolved provider-only identity needs a second panel attempt.
  for (let attempt=0; response.status===202 && attempt<6; attempt++) {
    await response.body?.cancel();
    await new Promise<void>((resolve, reject) => {
      signal.throwIfAborted();
      const abort = () => { clearTimeout(timer); reject(signal.reason); };
      const timer = setTimeout(() => {
        signal.removeEventListener('abort', abort);
        resolve();
      }, Math.min(5000, 1000 * (attempt+1)));
      signal.addEventListener('abort', abort, {once:true});
    });
    response = await read();
  }
  if (response.status===202) throw new Error('Person preparation is still pending');
  if (response.redirected) return null;
  if (!response.ok && response.status !== 404) throw new Error();
  return new DOMParser().parseFromString(await response.text(), 'text/html');
}

const pending = new WeakMap<HTMLElement, ReturnType<typeof requestContributorPanel>>();

// Spend the short anti-flash window on the outgoing page. Once swapped,
// either the complete article or the skeleton is visible on the first frame.
export function prepareContributorPanel(event: Event & {
  loader: () => Promise<void>; newDocument: Document; signal: AbortSignal; to: URL; from: URL;
}) {
  const load = event.loader;
  const started = performance.now();
  event.loader = async () => {
    await load();
    if (event.signal.aborted || event.defaultPrevented) return;
    const doc = event.newDocument;
    const shell = doc.querySelector<HTMLElement>('[data-contributor-shell]');
    const origin = document.querySelector<HTMLImageElement>('[data-media-detail] .lab-hero-image');
    const previous = origin && (event.from.pathname.match(/^\/title\/(\d+)/)?.[1] || origin.currentSrc || origin.src);
    if (!shell) {
      const root=doc.querySelector<HTMLElement>('[data-contributor-page]');
      if (root && previous) prepareContributorBanner(root,previous);
      return;
    }
    if (previous) shell.dataset.previousArtwork=previous;
    const request = requestContributorPanel(event.to.href, event.signal);
    pending.set(shell, request);
    const remaining = Math.max(0, LOADING_REVEAL_WAIT_MS - (performance.now() - started));
    let timer: number | undefined;
    try {
      const page = await Promise.race([request, new Promise<undefined>(resolve => {
        timer = setTimeout(resolve, remaining);
      })]);
      if (!page || event.signal.aborted || page.body.dataset.cacheUser !== doc.body.dataset.cacheUser) return;
      const root = page.querySelector<HTMLElement>('[data-contributor-page]');
      if (!root) return;
      prepareContributorBanner(root,shell.dataset.previousArtwork);
      doc.title = page.title;
      if (page.body.dataset.gamesAccess) doc.body.dataset.gamesAccess = page.body.dataset.gamesAccess;
      shell.replaceWith(root);
      pending.delete(shell);
    } catch { /* The shell owns the retry UI for failed requests. */ }
    finally { clearTimeout(timer); }
  };
}

/** Only a cold SSR response mounts this loader. Keep the current history entry and scroll. */
export function loadContributorPanel(shell: HTMLElement, signal: AbortSignal,
  initialize: (root: HTMLElement, signal: AbortSignal) => void) {
  const url = location.href;
  let invalidated = false;
  document.addEventListener('anylist:cache-invalidated', () => { invalidated = true; }, {signal});
  const error = shell.querySelector<HTMLElement>('[role=alert]')!;
  const retry = error.querySelector('button')!;
  const load = async () => {
    if (signal.aborted || retry.disabled) return;
    retry.disabled = true;
    error.hidden = true;
    shell.setAttribute('aria-busy','true');
    try {
      const request = pending.get(shell);
      pending.delete(shell);
      const page = await (request ?? requestContributorPanel(url, signal));
      if (signal.aborted || !shell.isConnected) return;
      if (!page) { location.replace(url); return; }
      if (page.body.dataset.cacheUser !== document.body.dataset.cacheUser) {
        location.replace(url);
        return;
      }
      const root = page.querySelector<HTMLElement>('[data-contributor-page],.contributor-error');
      if (!root) throw new Error();
      document.title = page.title;
      if (page.body.dataset.gamesAccess) document.body.dataset.gamesAccess = page.body.dataset.gamesAccess;
      prepareContributorBanner(root,shell.dataset.previousArtwork);
      localizeDateTimes(root);
      shell.replaceWith(root);
      if (root.hasAttribute('data-contributor-page')) {
        // Snapshot the complete layout before interactive controls mutate the article.
        if (!invalidated && location.href === url) document.dispatchEvent(new Event('anylist:contributor-ready'));
        revealContributor(root,signal);
        initialize(root, signal);
      }
    } catch (cause) {
      if (signal.aborted) return;
      if (!shell.isConnected) throw cause;
      retry.disabled = false;
      error.hidden = false;
      shell.setAttribute('aria-busy','false');
    }
  };
  retry.addEventListener('click',load,{signal});
  void load();
}

// A background read can replace an untouched snapshot. Once interaction starts,
// the live controller owns filters, pagination, optimistic writes and artwork.
export function watchContributorValidation(root: HTMLElement, signal: AbortSignal,
  replace: (next: HTMLElement) => void) {
  let touched = false;
  const interact = () => { touched = true; };
  for (const type of ['pointerdown','click','keydown','input','change']) {
    root.addEventListener(type, interact, {capture:true, signal});
  }
  document.addEventListener('anylist:editor-state', interact, {signal});
  root.addEventListener('anylist:contributor-validated', event => {
    if (touched || root.contains(document.activeElement) || document.querySelector('dialog[open]')) return;
    const page = (event as CustomEvent<Document>).detail;
    const next = page.querySelector<HTMLElement>('[data-contributor-page]');
    const data = (article: HTMLElement) => article.querySelector('[data-contributor-data]')?.textContent;
    if (!next || !data(next) || data(root) === data(next)) return;
    const current=root.querySelector<HTMLImageElement>('[data-contributor-banner]');
    const incoming=next.querySelector<HTMLImageElement>('[data-contributor-banner]');
    if (current?.naturalWidth && incoming && current.src===incoming.src) {
      current.setAttribute('data-already-visible','');
      incoming.replaceWith(current);
    }
    localizeDateTimes(next);
    document.title = page.title;
    replace(next);
  }, {once:true, signal});
}

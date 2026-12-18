import {LOADING_REVEAL_WAIT_MS} from './loading-reveal.ts';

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
    const reveal = setTimeout(() => {
      if (!signal.aborted && shell.isConnected) shell.setAttribute('data-show-placeholder','');
    }, LOADING_REVEAL_WAIT_MS);
    try {
      const response = await fetch(url, {signal, cache:'no-store', headers:{'X-Contributor-Panel':'1'}});
      if (response.redirected) {
        if (!signal.aborted && shell.isConnected) location.replace(url);
        return;
      }
      if (!response.ok && response.status !== 404) throw new Error();
      const html = await response.text();
      if (signal.aborted || !shell.isConnected) return;
      const page = new DOMParser().parseFromString(html, 'text/html');
      if (page.body.dataset.cacheUser !== document.body.dataset.cacheUser) {
        location.replace(url);
        return;
      }
      const root = page.querySelector<HTMLElement>('[data-contributor-page],.contributor-error');
      if (!root) throw new Error();
      document.title = page.title;
      if (page.body.dataset.gamesAccess) document.body.dataset.gamesAccess = page.body.dataset.gamesAccess;
      shell.replaceWith(root);
      if (root.hasAttribute('data-contributor-page')) {
        // Snapshot the complete layout before interactive controls mutate the article.
        if (!invalidated && location.href === url) document.dispatchEvent(new Event('anylist:contributor-ready'));
        initialize(root, signal);
      }
    } catch (cause) {
      if (signal.aborted) return;
      if (!shell.isConnected) throw cause;
      retry.disabled = false;
      error.hidden = false;
      shell.setAttribute('aria-busy','false');
    } finally {
      clearTimeout(reveal);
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
    document.title = page.title;
    replace(next);
  }, {once:true, signal});
}

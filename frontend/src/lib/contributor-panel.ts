/** Only a cold SSR response mounts this loader. Keep the current history entry and scroll. */
export function loadContributorPanel(shell: HTMLElement, signal: AbortSignal,
  initialize: (root: HTMLElement, signal: AbortSignal) => void) {
  const url = location.href;
  const error = shell.querySelector<HTMLElement>('[role=alert]')!;
  const retry = error.querySelector('button')!;
  const load = async () => {
    if (signal.aborted || retry.disabled) return;
    retry.disabled = true;
    error.hidden = true;
    shell.setAttribute('aria-busy','true');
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
      if (root.hasAttribute('data-contributor-page')) initialize(root, signal);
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

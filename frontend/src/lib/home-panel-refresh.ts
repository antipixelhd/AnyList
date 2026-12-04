type Options = {
  signal: AbortSignal;
  isBusy: () => boolean;
  getRevision?: () => number;
  getValidator: () => string;
  replace: (fresh: DocumentFragment, afterCommit: boolean) => void;
};

/** Apply an authorized sidebar snapshot only if it still matches this page's write state. */
export function createHomePanelRefresh({signal, isBusy, getRevision=()=>0, getValidator, replace}: Options) {
  let pending: {done: Promise<void>; request: {revision: number; afterCommit: boolean}} | undefined;
  const refresh = (afterCommit = false): Promise<void> => {
    if (signal.aborted || isBusy()) return Promise.resolve();
    const revision = getRevision();
    if (pending) {
      if (pending.request.revision !== revision) return pending.done.then(() => refresh(afterCommit));
      pending.request.afterCommit ||= afterCommit;
      return pending.done;
    }
    const request = {revision, afterCommit};
    const done = (async () => {
      const response = await fetch('/partials/home-sidebar', {
        cache:'no-store', signal, priority:'low', headers:{'X-AnyList-Home-Sidebar':getValidator()},
      });
      if (response.status === 204 || signal.aborted) return;
      if (!response.ok || response.redirected || !response.headers.get('Content-Type')?.startsWith('text/html')) {
        throw new Error('Home panel refresh failed.');
      }
      const html = await response.text();
      if (signal.aborted || isBusy() || revision !== getRevision()) return;
      // Parse the same-origin, server-rendered fragment without loading its detached artwork.
      const template = document.createElement('template');
      template.innerHTML = html;
      replace(template.content, request.afterCommit);
    })().catch(error => {
      if (!signal.aborted) console.debug('Home panel refresh deferred.', error);
    }).finally(() => { pending = undefined; });
    pending = {done, request};
    return done;
  };
  return refresh;
}

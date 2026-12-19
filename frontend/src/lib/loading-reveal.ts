export const LOADING_REVEAL_WAIT_MS=100;
// MUI entering-screen timing; deceleration makes the response immediate at
// the start, with enough settling time to connect the two states visually.
export const LOADING_REVEAL_DURATION_MS=225;
export const ARTWORK_PULSE_DELAY_MS=120;
export const ARTWORK_PULSE_DURATION_MS=180;
const active = new Map<HTMLElement, () => void>();
const artworkPulses = new WeakMap<HTMLElement, () => void>();

function revealContent(element: HTMLElement, signal: AbortSignal | undefined, offsetY: number, duration: number, startOpacity: number) {
  const view = element.ownerDocument?.defaultView;
  if (signal?.aborted || !element.isConnected || !view || typeof element.animate !== 'function' ||
    view.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  // A module entering the viewport already has its own motion.
  if (element.closest('.media-scroll-reveal, .browse-scroll-reveal, .stats-scroll-reveal')) return;
  const bounds = element.getBoundingClientRect();
  if (!bounds.width || !bounds.height || bounds.bottom <= 0 || bounds.top >= view.innerHeight) return;
  active.get(element)?.();
  const animation = element.animate({
    ...(startOpacity < 1 ? { opacity: [startOpacity, 1] } : {}),
    ...(offsetY ? { translate: [`0 ${offsetY}px`, '0 0'] } : {}),
  }, {
    duration,
    easing: 'cubic-bezier(0,0,.2,1)',
  });
  const cleanup = () => {
    signal?.removeEventListener('abort', cancel);
    if (active.get(element) === cancel) active.delete(element);
  };
  const cancel = () => {
    animation.cancel();
    cleanup();
  };
  active.set(element, cancel);
  signal?.addEventListener('abort', cancel, { once: true });
  void animation.finished.then(cleanup, cleanup);
}

export function revealReadyContent(element: HTMLElement, signal?: AbortSignal, offsetY = 6) {
  revealContent(element, signal, offsetY, LOADING_REVEAL_DURATION_MS, 0);
}

export const heroFade = {duration: 180, easing: 'cubic-bezier(0,0,.2,1)'};

/** Hold progressive frames until load. The empty end frame uses the banner's own CSS opacity. */
export function revealImageWhenReady(image: HTMLImageElement | null, signal: AbortSignal) {
  if (!image || image.complete || image.hidden || signal.aborted) return;
  const view = image.ownerDocument.defaultView;
  const reduced = view?.matchMedia('(prefers-reduced-motion: reduce)');
  if (!view || !reduced || reduced.matches) return;
  const fade = image.animate([{opacity: 0}, {}], heroFade);
  fade.pause();
  const lifetime = new AbortController();
  const options = {once: true, signal: lifetime.signal};
  const cancel = () => {
    lifetime.abort();
    fade.cancel();
  };
  image.addEventListener('load', () => {
    const box = image.getBoundingClientRect();
    if (!image.naturalWidth || !box.height || box.bottom <= 0 || box.top >= view.innerHeight) cancel();
    else fade.play();
  }, options);
  image.addEventListener('error', cancel, options);
  signal.addEventListener('abort', cancel, options);
  reduced.addEventListener('change', cancel, options);
  void fade.finished.then(() => lifetime.abort(), () => lifetime.abort());
  return cancel;
}

/** Fade decoded artwork in place unless a scroll entrance already owns the section. */
export function revealLoadedArtwork(image: HTMLImageElement, signal: AbortSignal) {
  revealContent(image, signal, 0, heroFade.duration, 0);
}

const profileFade = {duration: 220, easing: 'cubic-bezier(0,0,.2,1)'};

/** Reuse the detached panel for the outgoing paint without affecting layout or focus. */
export function settleProfileTab(incoming: HTMLElement, outgoing: HTMLElement | null, tabs: HTMLElement, signal: AbortSignal) {
  const doc = incoming.ownerDocument;
  const view = doc.defaultView;
  if (!view || signal.aborted || !incoming.isConnected || typeof incoming.animate !== 'function') return;
  const reduced = view.matchMedia('(prefers-reduced-motion: reduce)');
  if (reduced.matches || incoming.closest('.media-scroll-reveal, .browse-scroll-reveal, .stats-scroll-reveal')) return;
  const edge = tabs.getBoundingClientRect().bottom;
  if (edge >= view.innerHeight) return;
  active.get(incoming)?.();
  if (!outgoing || outgoing.isConnected || outgoing.contains(incoming)) {
    revealContent(incoming, signal, 0, profileFade.duration, .78);
    return;
  }
  const layer = doc.createElement('div');
  layer.inert = true;
  layer.style.cssText = `position:absolute;inset:${edge + view.scrollY}px 0 auto;height:${view.innerHeight - edge}px;overflow:clip;display:flow-root;pointer-events:none`;
  layer.append(outgoing);
  doc.body.append(layer);
  const exit = layer.animate({opacity:[1,0]}, profileFade);
  const enter = incoming.animate({opacity:[0,1]}, profileFade);
  const lifetime = new AbortController();
  const finish = () => {
    if (lifetime.signal.aborted) return;
    lifetime.abort();
    layer.remove();
    if (outgoing.parentElement === layer) outgoing.remove();
    exit.cancel();
    enter.cancel();
    active.delete(incoming);
  };
  active.set(incoming, finish);
  const options = {once:true,signal:lifetime.signal};
  signal.addEventListener('abort', finish, options);
  reduced.addEventListener('change', finish, options);
  doc.addEventListener('anylist:profile-tab-changed', finish, options);
  void Promise.all([exit.finished, enter.finished]).then(finish, finish);
}

export function settleNavigationContent(element: HTMLElement, kind: 'page' | 'tab', signal?: AbortSignal, offsetY = kind === 'page' ? 6 : 0, fade = true) {
  revealContent(element, signal, offsetY, kind === 'page' ? 285 : 220, fade ? .78 : 1);
}

/** Cached content and waits under 100ms never acquire a loading animation. */
export function createLoadingReveal(now = () => performance.now()) {
  let started: number | undefined;
  return {
    begin(since = now()) {
      started ??= since;
    },
    finish(target: HTMLElement | HTMLElement[], signal?: AbortSignal, offsetY = 6) {
      const elapsed = started === undefined ? 0 : now() - started;
      started = undefined;
      if (elapsed < LOADING_REVEAL_WAIT_MS) return;
      for (const element of Array.isArray(target) ? target : [target]) revealReadyContent(element, signal, offsetY);
    },
    cancel() {
      started = undefined;
    },
  };
}

/** A slow artwork slot gets one pulse. Loaded art can paint under its tail. */
export function scheduleArtworkPulse(holder: HTMLElement, signal: AbortSignal) {
  artworkPulses.get(holder)?.();
  const view = holder.ownerDocument?.defaultView;
  const reduced = view?.matchMedia('(prefers-reduced-motion: reduce)');
  if (!view || !reduced || reduced.matches || signal.aborted) return () => {};
  let overlay: HTMLElement | undefined;
  let animation: Animation | undefined;
  let delay: ReturnType<typeof setTimeout> | undefined;
  let observer: IntersectionObserver | undefined;
  const clear = () => {
    if (artworkPulses.get(holder) !== clear) return;
    artworkPulses.delete(holder);
    clearTimeout(delay);
    observer?.disconnect();
    animation?.cancel();
    overlay?.remove();
    signal.removeEventListener('abort', clear);
    reduced.removeEventListener('change', clear);
  };
  const inViewport = () => {
    const bounds = holder.getBoundingClientRect();
    return bounds.width > 0 && bounds.height > 0 && bounds.bottom > 0 && bounds.top < view.innerHeight &&
      bounds.right > 0 && bounds.left < view.innerWidth;
  };
  const play = () => {
    if (artworkPulses.get(holder) !== clear) return;
    if (!holder.isConnected) { clear(); return; }
    if (!inViewport()) { waitForView(); return; }
    overlay = holder.ownerDocument.createElement('span');
    overlay.className = 'artwork-skeleton-pulse';
    overlay.setAttribute('aria-hidden', 'true');
    holder.append(overlay);
    animation = overlay.animate({ opacity: [0, .14, 0] }, {
      duration: ARTWORK_PULSE_DURATION_MS,
      easing: 'ease-in-out',
    });
    void animation.finished.then(clear, clear);
  };
  const waitForView = () => {
    if (inViewport()) {
      delay = setTimeout(play, ARTWORK_PULSE_DELAY_MS);
    } else if (typeof view.IntersectionObserver === 'function') {
      observer = new view.IntersectionObserver(entries => {
        if (artworkPulses.get(holder) !== clear || !entries.some(entry => entry.isIntersecting)) return;
        observer?.disconnect();
        observer = undefined;
        delay = setTimeout(play, ARTWORK_PULSE_DELAY_MS);
      });
      observer.observe(holder);
    }
  };
  artworkPulses.set(holder, clear);
  signal.addEventListener('abort', clear, { once: true });
  reduced.addEventListener('change', clear, { once: true });
  waitForView();
  return (ready = false) => {
    if (!ready || !animation) clear();
  };
}

export function cancelLoadingReveals(root?: HTMLElement) {
  for (const [element, cancel] of active) {
    if (!root || element === root || root.contains(element)) cancel();
  }
}

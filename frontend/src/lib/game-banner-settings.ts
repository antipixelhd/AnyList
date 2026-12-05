import type {DetailLoadState} from './detail-background';
import {gameBannerVisit} from './game-banner-visit.js';
import {detailHeroArtwork} from './detail-artwork.ts';

type Background = {
  backdrop?: string;
  pinned_banner?: string | null;
  pinned_banner_artwork_id?: string | null;
  banner_artwork_ids?: Record<string, string>;
  background_status?: DetailLoadState & {banner_binding?:string;banner_until?:number};
  banners?: string[];
  cycle_banners?: string[];
};
type BannerSeed = {binding?: string; animation?: string | null; until?: number};
type InitialBanner = Background & {seed?: BannerSeed; scenes?: string[]; galleryScenes?: string[]; selected?: string; primaryPending?: boolean};

export function mountGameBannerSettings(root: HTMLElement, id: number, viewer: string, signal: AbortSignal,
  apply: (data: Background) => void, mobile = false, initial: InitialBanner = {}) {
  const key = `game-banner:${viewer}:${id}`;
  const motion = typeof matchMedia === 'function' ? matchMedia('(prefers-reduced-motion: reduce)') : undefined;
  const memory = new Map<string, string>();
  const storage = {
    getItem: (name: string) => memory.get(name) ?? localStorage.getItem(name),
    setItem(name: string, value: string) {
      try {
        localStorage.setItem(name, value);
        memory.delete(name);
      } catch { memory.set(name, value); }
    },
  };
  let seed = initial.seed;
  let primaryPending = !!initial.primaryPending;
  let localScenes = mobile && initial.backdrop ? initial.scenes : undefined;
  let galleryScenes = initial.galleryScenes;
  const resolveVisit = () => gameBannerVisit(() => storage, key, mobile, !!motion?.matches, seed?.binding, localScenes, seed);
  let visit = resolveVisit();
  let waitingForChoice = false;
  let selectedBanner: string | undefined;
  const cycleOnEntry = visit.settings.cycle;
  let advanced = false, cycleChoice = initial.selected, pin = initial.pinned_banner || null;
  let pinnedArtworkId = initial.pinned_banner_artwork_id;
  let primary = initial.backdrop;
  let primaryReady = !!initial.pinned_banner || !!localScenes || ['ready', 'unavailable'].includes(initial.background_status?.state || '');
  let timer: ReturnType<typeof setTimeout> | undefined;
  let request: {promise: Promise<void>; controller: AbortController} | undefined;
  const galleries = new Map<string, Background>();
  const controls = [...root.querySelectorAll<HTMLInputElement>('[data-banner-setting]')];
  const stop = () => {
    clearTimeout(timer);
    request?.controller.abort();
    request = undefined;
  };
  signal.addEventListener('abort', stop, {once: true});

  function status(text = '') {
    const node = root.querySelector<HTMLElement>('[data-banner-status]');
    if (node) {
      node.textContent = text;
      node.hidden = !text;
    }
  }

  function show(references = visit.available, gallery?: Background) {
    const selected = pin || visit.choose(references, primary, cycleChoice);
    selectedBanner = selected;
    waitingForChoice = false;
    if (!pin && visit.settings.cycle && references?.cycle.includes(selected)) {
      cycleChoice = selected;
      if (cycleOnEntry && !advanced) {
        visit.advance(references, selected);
        advanced = true;
      }
    }
    apply({backdrop: selected, pinned_banner: pin, pinned_banner_artwork_id: pinnedArtworkId,
      banners: gallery?.banners, banner_artwork_ids: gallery?.banner_artwork_ids});
    if (visit.automatic && references && !pin) {
      status(visit.animated && !references.animation ? 'No animated banners available.'
        : visit.settings.cycle && references.cycle.length < 2
          ? mobile ? 'Only one banner available.' : 'Only one banner meets the rating threshold.' : '');
    } else status();
  }

  function read() {
    if (signal.aborted) return Promise.resolve();
    if (request) return request.promise;
    clearTimeout(timer);
    const {animated, mode} = visit;
    const controller = new AbortController();
    const promise = (async () => {
      try {
        const response = await fetch(`/api/proxy/tracking/games/works/${id}/background?animated=${animated}${mobile ? '&provider=igdb' : ''}`,
          {signal: controller.signal});
        if (!response.ok) throw new Error('Unable to load banners');
        const data: Background = await response.json();
        if (controller.signal.aborted) return;
        pin = data.pinned_banner || null;
        pinnedArtworkId = data.pinned_banner_artwork_id;
        const settled = ['ready', 'unavailable'].includes(data.background_status?.state || '');
        const retry = ['pending', 'deferred'].includes(data.background_status?.state || '');
        const animation = animated ? detailHeroArtwork(data.banners?.[0], 'direct')?.src : undefined;
        const cycle = bannerReferences(data.cycle_banners);
        const {banner_binding, banner_until} = data.background_status ?? {};
        const references = settled && (!animated || data.background_status?.state === 'ready')
          && (!banner_binding || banner_binding === seed?.binding)
          ? visit.remember(animation, cycle, banner_until) : visit.filter(animation, cycle);
        if (!pin && (!animated || !animation) && data.backdrop) {
          primary = data.backdrop;
          primaryReady = settled;
        }
        if (settled) galleries.set(mode, data);
        if (!retry || data.background_status?.error || pin || !visit.automatic || animation || visit.settings.cycle && cycle.length) {
          show(references, data);
        }
        if (retry) {
          timer = setTimeout(() => void read(), Math.max(2, data.background_status?.retry_after || 10) * 1000);
        }
      } catch {
        if (controller.signal.aborted) return;
        show();
        status('Couldn’t load banners. Try again.');
      }
    })();
    request = {promise, controller};
    void promise.finally(() => { if (request?.controller === controller) request = undefined; });
    return promise;
  }

  function resolve() {
    waitingForChoice = visit.automatic && !pin && !visit.available;
    const gallery = galleries.get(visit.mode);
    if (gallery) {
      show(visit.filter(visit.animated ? detailHeroArtwork(gallery.banners?.[0], 'direct')?.src : undefined,
        bannerReferences(gallery.cycle_banners)), gallery);
    } else if (pin || visit.automatic && visit.available || !visit.automatic && primary && primaryReady) {
      show();
    } else if (!visit.animated || !primaryPending || seed?.binding && !seed.binding.endsWith(':')) void read();
  }

  for (const input of controls) {
    const name = input.dataset.bannerSetting as 'animated' | 'cycle';
    input.checked = visit.settings[name];
    if (mobile && name === 'animated') input.closest('label')?.setAttribute('hidden', '');
    input.addEventListener('change', () => {
      visit.change(name, input.checked);
      stop();
      visit = resolveVisit();
      resolve();
    }, {signal});
  }
  motion?.addEventListener('change', () => {
    stop();
    visit = resolveVisit();
    resolve();
  }, {signal});
  root.addEventListener('anylist:banner-pinned', event => {
    stop();
    const change = (event as CustomEvent<{url: string | null; artworkId?: string}>).detail;
    pin = change.url;
    pinnedArtworkId = change.artworkId;
    visit = resolveVisit();
    resolve();
  }, {signal});
  resolve();
  return {
    load() {
      if (localScenes) show(visit.available, {banners: galleryScenes ?? localScenes});
      return localScenes || galleries.has(visit.mode) ? Promise.resolve() : read();
    },
    forget: (url: string) => resolveVisit().forget(url),
    updateFallback(backdrop?: string, mobileBackdrop?: string) {
      primary = (mobile ? mobileBackdrop || backdrop : backdrop) || primary;
      if (primary && !selectedBanner && !waitingForChoice && !request) show();
    },
    updatePrimary(data: Background & {game_banner?: BannerSeed; backdrop_mobile?: string; backdrop_fallbacks?: string[]}) {
      primaryPending = false;
      primary = (mobile ? data.backdrop_mobile || data.backdrop : data.backdrop) || primary;
      primaryReady = !!primary && (mobile || ['ready', 'unavailable'].includes(data.background_status?.state || ''));
      if (mobile && data.backdrop_fallbacks) {
        galleryScenes = data.backdrop_fallbacks;
        localScenes = bannerReferences(galleryScenes);
      }
      if (data.game_banner && data.game_banner.binding !== seed?.binding) {
        galleries.clear();
        cycleChoice = undefined;
        stop();
      }
      seed = data.game_banner ?? seed;
      visit = resolveVisit();
      resolve();
    },
  };
}

function bannerReferences(urls: string[] | undefined) {
  return (urls ?? []).slice(0, 6).map(url => detailHeroArtwork(url, 'direct')?.src ?? url);
}

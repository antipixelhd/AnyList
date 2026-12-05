/** Shared by the parser-time hero and the mounted settings. Keep this function self-contained. */
export function gameBannerVisit(storage, key, mobile, reducedMotion, binding = '', scenes) {
  const viewerKey = key.slice(0, key.lastIndexOf(':'));
  const defaultsKey = `${viewerKey}:defaults`;
  const read = (name, fallback) => {
    try { return JSON.parse(storage().getItem(name)) ?? fallback; } catch { return fallback; }
  };
  const write = (name, value) => {
    try { storage().setItem(name, JSON.stringify(value)); } catch {}
  };
  const flags = value => Object.fromEntries(['animated', 'cycle']
    .filter(name => typeof value?.[name] === 'boolean').map(name => [name, value[name]]));
  const defaults = flags(read(defaultsKey, {}));
  const overrides = flags(read(key, {}));
  const settings = {animated: false, cycle: false, ...defaults, ...overrides};
  const animated = settings.animated && !mobile && !reducedMotion;
  const automatic = animated || settings.cycle;
  const mode = mobile ? 'mobile' : String(animated);
  const positionKey = `${key}:position:${mode}`;
  const savedPosition = read(positionKey, 0);
  const position = Number.isSafeInteger(savedPosition) && savedPosition >= 0 ? savedPosition : 0;
  const storageKey = 'game-banner:references:v1';
  const slot = `${key}:${mode}:${binding}`;
  const isImage = value => typeof value === 'string' && value.startsWith('https://') && value.length <= 2048;
  const references = (animation, cycle) => ({
    animation: isImage(animation) ? animation : undefined,
    cycle: Array.isArray(cycle) ? cycle.slice(0, 6).filter(isImage) : [],
  });
  const entries = () => {
    const stored = read(storageKey, []);
    const now = Date.now();
    return Array.isArray(stored) ? stored.slice(0, 24).filter(row =>
      typeof row?.slot === 'string' && row.until > now && row.until <= now + 15 * 60_000) : [];
  };
  const saved = automatic && !Array.isArray(scenes) ? entries().find(row => row.slot === slot) : undefined;
  const available = mobile && Array.isArray(scenes) ? references(undefined, scenes)
    : saved ? references(saved.animation, saved.cycle) : undefined;

  return {
    settings, animated, automatic, mode, available,
    choose(data, fallback, keep) {
      const list = settings.cycle ? data?.cycle ?? [] : [];
      if (list.length) return list.includes(keep) ? keep : list[position % list.length];
      return animated && data?.animation || fallback;
    },
    advance(data, selected) {
      if (settings.cycle && data.cycle.includes(selected)) {
        write(positionKey, (data.cycle.indexOf(selected) + 1) % data.cycle.length);
      }
    },
    change(name, checked) {
      const currentOverrides = flags(read(key, {}));
      delete currentOverrides[name];
      write(key, currentOverrides);
      write(defaultsKey, {...flags(read(defaultsKey, {})), [name]: checked});
    },
    remember(animation, cycle) {
      const next = references(animation, cycle);
      if (!Array.isArray(scenes)) {
        write(storageKey, [{slot, until: Date.now() + 15 * 60_000, ...next},
          ...entries().filter(row => row.slot !== slot)].slice(0, 24));
      }
      return next;
    },
    forget(url) {
      if (available?.animation === url || available?.cycle.includes(url)) {
        write(storageKey, entries().filter(row => row.slot !== slot));
      }
    },
  };
}

/** Prepare only the incoming game hero, before the document can display it. */
export function prepareGameBanner(root, select) {
  const image = root?.querySelector('[data-game-banner-image]');
  if (!image || image.dataset.prepared) return;
  image.dataset.prepared = 'true';
  const mobile = matchMedia('(max-width:650px)').matches;
  const fallback = mobile && image.dataset.mobile || image.dataset.desktop;
  const scenes = mobile && root.dataset.gameBannerScenes ? JSON.parse(root.dataset.gameBannerScenes) : undefined;
  const visit = select(() => localStorage, root.dataset.gameBannerKey, mobile,
    matchMedia('(prefers-reduced-motion: reduce)').matches, root.dataset.gameBannerBinding, scenes);
  if (visit.automatic && !visit.available) {
    root.dataset.gameBannerPending = 'true';
    return;
  }
  const selected = visit.choose(visit.available, fallback);
  if (!selected) return;
  if (selected === image.dataset.desktop && image.dataset.srcset) {
    image.sizes = image.dataset.sizes || '100vw';
    image.srcset = image.dataset.srcset;
  }
  root.dataset.gameBannerInitial = selected;
  image.src = selected;
  image.hidden = false;
}

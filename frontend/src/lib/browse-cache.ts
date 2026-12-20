const BROWSE_STORAGE_KEYS = {
  results: 'anylist:browse:v4:results',
  facets: 'anylist:browse:v2:facets',
};
const LEGACY_RESULTS_KEY = 'anylist:browse:v2:results';
const LOCAL_ONLY_RESULTS_KEY = 'anylist:browse:v3:results';

const MINUTE = 60_000;

/** Bound client reuse on top of TMDB's 30-minute response cache. */
export function browseResultTtl(path: string, now: number): number {
  const url = new URL(path, 'https://anylist.invalid');
  const sort = url.searchParams.get('sort');
  const status = url.searchParams.get('status');
  const dateSensitive = url.pathname.endsWith('/sections') ||
    !!url.searchParams.get('q') ||
    ['trending', 'newest', 'upcoming'].includes(sort || '') ||
    ['airing', 'returning', 'upcoming'].includes(status || '') ||
    url.searchParams.has('timeline') || url.searchParams.has('cinema') ||
    url.searchParams.has('provider');
  const duration = (dateSensitive ? 30 : 60) * MINUTE;
  if (!dateSensitive) return duration;
  const nextUtcDay = Math.floor(now / 86_400_000) * 86_400_000 + 86_400_000;
  return Math.min(duration, nextUtcDay - now);
}

export const BROWSE_FACET_TTL = 6 * 60 * MINUTE;

/** A view change stops waiting for a result without discarding useful in-flight work. */
export function createBrowseSharedRequests<T>(fetcher: (key: string, signal: AbortSignal) => Promise<T>,
  onResult: (key: string, value: T) => void, lifetime: AbortSignal, limit = 4) {
  const pending = new Map<string, {controller: AbortController; promise: Promise<T>}>();
  const clear = () => {
    for (const entry of pending.values()) entry.controller.abort();
    pending.clear();
  };
  lifetime.addEventListener('abort', clear, {once: true});
  const start = (key: string) => {
    const existing = pending.get(key);
    if (existing) return existing.promise;
    if (pending.size >= limit) {
      const oldest = pending.keys().next().value;
      if (oldest) { pending.get(oldest)?.controller.abort(); pending.delete(oldest); }
    }
    const controller = new AbortController();
    const promise = fetcher(key, controller.signal);
    const entry = {controller, promise};
    pending.set(key, entry);
    void promise.then(value => { if (!controller.signal.aborted && !lifetime.aborted) onResult(key, value); }, () => {})
      .finally(() => { if (pending.get(key) === entry) pending.delete(key); });
    return promise;
  };
  return {
    prefetch(key: string) { if (!lifetime.aborted) void start(key).catch(() => {}); },
    consume(key: string, consumer: AbortSignal) {
      if (consumer.aborted || lifetime.aborted) return Promise.reject(new DOMException('Aborted', 'AbortError'));
      return new Promise<T>((resolve, reject) => {
        const abort = () => { consumer.removeEventListener('abort', abort); reject(new DOMException('Aborted', 'AbortError')); };
        consumer.addEventListener('abort', abort, {once: true});
        void start(key).then(value => { consumer.removeEventListener('abort', abort); if (!consumer.aborted) resolve(value); },
          error => { consumer.removeEventListener('abort', abort); if (!consumer.aborted) reject(error); });
      });
    },
    clear,
  };
}

export function clearStoredBrowseCache(storage: Storage) {
  try {
    storage.removeItem(LEGACY_RESULTS_KEY);
    storage.removeItem(LOCAL_ONLY_RESULTS_KEY);
    for (const key of Object.values(BROWSE_STORAGE_KEYS)) storage.removeItem(key);
  } catch { /* Storage is optional. */ }
}

/** Bounded cache; persistence is optional and scoped to one viewer and browser tab. */
export function createBrowseCache<T>(now = () => Date.now(), ttl: number | ((key: string, now: number) => number) = 5 * MINUTE, limit = 40,
  persistence?: {storage: Storage; name: 'results' | 'facets'; viewer: string}) {
  const entries = new Map<string, {value: T; expires: number}>();
  const storageKey = persistence && BROWSE_STORAGE_KEYS[persistence.name];
  try {
    if (persistence?.name === 'results') {
      persistence.storage.removeItem(LEGACY_RESULTS_KEY);
      persistence.storage.removeItem(LOCAL_ONLY_RESULTS_KEY);
    }
    const saved = storageKey && persistence?.storage.getItem(storageKey);
    const data = saved && JSON.parse(saved);
    if (data?.viewer === persistence?.viewer && Array.isArray(data.entries)) {
      for (const [key, entry] of data.entries.slice(-limit)) {
        if (typeof key === 'string' && entry && typeof entry.expires === 'number' && entry.expires > now()) entries.set(key, entry);
      }
    }
  } catch { /* Unavailable or corrupt storage falls back to memory. */ }
  const persist = () => {
    if (!storageKey || !persistence) return;
    try {
      const saved = [...entries];
      let encoded = JSON.stringify({viewer: persistence.viewer, entries: saved});
      while (encoded.length > 1_000_000 && saved.length) {
        saved.shift();
        encoded = JSON.stringify({viewer: persistence.viewer, entries: saved});
      }
      persistence.storage.setItem(storageKey, encoded);
    } catch {
      try { persistence.storage.removeItem(storageKey); } catch { /* Storage is optional. */ }
    }
  };
  return {
    get(key: string): T | undefined {
      const entry = entries.get(key);
      if (!entry) return;
      if (entry.expires <= now()) {
        entries.delete(key);
        persist();
        return;
      }
      entries.delete(key);
      entries.set(key, entry);
      return entry.value;
    },
    set(key: string, value: T, refresh = true) {
      const stamp = now();
      const duration = typeof ttl === 'function' ? ttl(key, stamp) : ttl;
      const expires = !refresh && entries.get(key)?.expires || stamp + duration;
      entries.delete(key);
      entries.set(key, {value, expires});
      while (entries.size > limit) entries.delete(entries.keys().next().value!);
      persist();
    },
    values() { return [...entries.values()].map(entry => entry.value); },
    clear() { entries.clear(); persist(); },
  };
}

export function waitForBrowseRequest(delay: number, signal: AbortSignal) {
  if (signal.aborted) return Promise.reject(new DOMException('Aborted', 'AbortError'));
  if (!delay) return Promise.resolve();
  return new Promise<void>((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      reject(new DOMException('Aborted', 'AbortError'));
    };
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', abort);
      resolve();
    }, delay);
    signal.addEventListener('abort', abort, {once: true});
  });
}

/** The full request always owns pagination, empty states and expansion. */
export async function waitWithBrowsePreview<T>(
  delay:number, signal:AbortSignal, path:string,
  read:(path:string, signal:AbortSignal)=>Promise<{results:T[]}>, publish:(rows:T[])=>void,
) {
  const params = new URLSearchParams(path.split('?')[1]);
  if (!delay || signal.aborted || (params.get('q')?.trim().length ?? 0)<2 ||
      params.has('cursor') || params.has('unfiltered') || params.has('timeline') ||
      params.has('provider') || params.has('cinema') || Number(params.get('min_metacritic'))>0 || Number(params.get('min_igdb_score'))>0 ||
      (path.startsWith('browse?') && (params.has('status') || params.get('sort')==='upcoming'))) {
    return waitForBrowseRequest(delay, signal);
  }
  const preview = new AbortController();
  const cancel = () => preview.abort();
  signal.addEventListener('abort',cancel,{once:true});
  // Superseded input, a slow index or an unavailable preview must not delay the grid.
  void read(path+'&preview=true', preview.signal).then(page => {
    if (!preview.signal.aborted && page.results?.length) publish(page.results);
  }).catch(() => { /* The full request provides error handling. */ });
  try {
    await waitForBrowseRequest(delay, signal);
  } finally {
    signal.removeEventListener('abort',cancel);
    cancel();
  }
}

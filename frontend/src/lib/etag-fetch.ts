/**
 * Viewer-scoped, strictly in-memory conditional ETag client cache for
 * same-origin ``GET /api/proxy/...`` JSON reads.
 *
 * Keeps ``Cache-Control: private, no-store`` intact (nothing private is ever
 * written to browser disk cache), while sending ``If-None-Match`` so FastAPI
 * returns 0-byte ``304 Not Modified`` whenever data is unchanged.
 */

type CachedEntry = {
  etag: string;
  body: ArrayBuffer;
  contentType: string;
  cacheControl: string | null;
  vary: string | null;
  bytes: number;
};

const ELIGIBLE_PREFIXES = [
  '/api/proxy/tracking/',
  '/api/proxy/catalogue/',
  '/api/proxy/lists/',
  '/api/proxy/shows/',
  '/api/proxy/media/poster-wall',
  '/api/proxy/media/discover',
  '/api/proxy/media/search',
  '/api/proxy/media/trending',
];
const MAX_ENTRIES = 128;
const MAX_TOTAL_BYTES = 16 * 1024 * 1024;
const MAX_ENTRY_BYTES = 2 * 1024 * 1024;

export interface EtagFetchController {
  fetch: typeof fetch;
  clear: () => void;
  stats: () => { entries: number; bytes: number; hits304: number; stores: number };
}

function isEligibleUrl(url: URL, origin: string): boolean {
  if (url.origin !== origin) return false;
  if (!ELIGIBLE_PREFIXES.some((prefix) => url.pathname.startsWith(prefix))) return false;
  const stream = url.searchParams.get('stream');
  if (stream === 'true' || stream === '1') return false;
  return true;
}

export function createEtagFetch(
  baseFetch: typeof fetch,
  getUser: () => string,
  getOrigin: () => string = () => location.origin,
): EtagFetchController {
  let activeUser = getUser();
  const entries = new Map<string, CachedEntry>();
  let totalBytes = 0;
  let hits304 = 0;
  let stores = 0;

  const clear = () => {
    entries.clear();
    totalBytes = 0;
  };

  const syncUser = () => {
    const next = getUser();
    if (next !== activeUser) {
      activeUser = next;
      clear();
    }
    return activeUser;
  };

  const evict = (key: string) => {
    const prev = entries.get(key);
    if (!prev) return;
    entries.delete(key);
    totalBytes -= prev.bytes;
  };

  const remember = (key: string, entry: CachedEntry) => {
    if (entry.bytes > MAX_ENTRY_BYTES || entry.bytes > MAX_TOTAL_BYTES) return;
    if (entries.has(key)) evict(key);
    while (entries.size >= MAX_ENTRIES || (entries.size > 0 && totalBytes + entry.bytes > MAX_TOTAL_BYTES)) {
      const oldest = entries.keys().next().value;
      if (oldest === undefined) break;
      evict(oldest);
    }
    entries.set(key, entry);
    totalBytes += entry.bytes;
    stores += 1;
  };

  const wrappedFetch: typeof fetch = async (input, init) => {
    const request = input instanceof Request ? input : null;
    const method = String(init?.method || request?.method || 'GET').toUpperCase();
    if (method !== 'GET') return baseFetch(input, init);

    let url: URL;
    try {
      url = new URL(request?.url || String(input), getOrigin());
    } catch {
      return baseFetch(input, init);
    }
    if (!isEligibleUrl(url, getOrigin())) return baseFetch(input, init);

    const headers = new Headers(request?.headers);
    if (init?.headers) {
      new Headers(init.headers).forEach((value, key) => headers.set(key, value));
    }
    // Respect explicit caller-managed conditional requests.
    if (headers.has('if-none-match') || headers.has('if-modified-since')) {
      return baseFetch(input, init);
    }

    const userAtStart = syncUser();
    const key = `${url.pathname}${url.search}`;
    const cached = entries.get(key);
    if (cached) {
      // Touch LRU order.
      entries.delete(key);
      entries.set(key, cached);
      headers.set('If-None-Match', cached.etag);
    }

    const nextInit: RequestInit = { ...init, headers };
    const response = await baseFetch(request ? new Request(request, { headers }) : input, request ? init : nextInit);

    if (response.status === 304 && cached) {
      if (getUser() !== userAtStart) {
        // Account changed mid-flight; retry cleanly without stale cache.
        clear();
        headers.delete('If-None-Match');
        return baseFetch(input, init);
      }
      hits304 += 1;
      const syntheticHeaders = new Headers();
      syntheticHeaders.set('Content-Type', cached.contentType);
      syntheticHeaders.set('ETag', response.headers.get('ETag') || cached.etag);
      const cc = response.headers.get('Cache-Control') || cached.cacheControl;
      if (cc) syntheticHeaders.set('Cache-Control', cc);
      const vary = response.headers.get('Vary') || cached.vary;
      if (vary) syntheticHeaders.set('Vary', vary);
      syntheticHeaders.set('X-AnyList-ETag-Cache', '304');
      return new Response(cached.body.slice(0), {
        status: 200,
        statusText: 'OK',
        headers: syntheticHeaders,
      });
    }

    if (response.status === 200) {
      const etag = response.headers.get('ETag');
      const contentType = response.headers.get('Content-Type') || '';
      if (etag && contentType.toLowerCase().startsWith('application/json') && getUser() === userAtStart) {
        const bytes = await response.arrayBuffer();
        remember(key, {
          etag,
          body: bytes,
          contentType,
          cacheControl: response.headers.get('Cache-Control'),
          vary: response.headers.get('Vary'),
          bytes: bytes.byteLength,
        });
        return new Response(bytes.slice(0), {
          status: response.status,
          statusText: response.statusText,
          headers: response.headers,
        });
      }
    }

    return response;
  };

  return {
    fetch: wrappedFetch,
    clear,
    stats: () => ({ entries: entries.size, bytes: totalBytes, hits304, stores }),
  };
}

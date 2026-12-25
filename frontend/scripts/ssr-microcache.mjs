import { EventEmitter } from 'node:events';

const CRAWLER_UA_RE =
  /(?:Discordbot|WhatsApp|TelegramBot|Twitterbot|facebookexternalhit|Facebot|Slackbot|LinkedInBot|SkypeUriPreview|Applebot)/i;

// Strict allowlist of public catalog / marketing SSR routes eligible for
// anonymous micro-caching and singleflight coalescing. User-owned pages
// (/user/*, /profile/*, /list/*, /stats/*), settings, admin, auth, and
// API/proxy paths are intentionally excluded.
const PUBLIC_SSR_PATH_RE =
  /^(?:\/|\/browse(?:\/(?:staff|studios))?|\/title\/[1-9]\d*|\/games\/[1-9]\d*|\/(?:person|studio|actors)\/(?:(?:catalogue|tmdb)(?:%3[Aa]|:))?[1-9]\d*|\/network\/[1-9]\d*|\/media\/(?:movie|episode)\/[1-9]\d*|\/show\/(?:tvdb\/)?[1-9]\d*|\/movies|\/shows|\/airing-today|\/trending\/(?:movies|shows)|\/about|\/privacy|\/impressum|\/legal-notice)\/?$/;

// Only harmless display/region cookies are permitted on cached anonymous pages.
// Any other cookie (including `token`, `anylist_<slot>_token`, session, CSRF,
// or reverse-proxy auth cookies) forces an immediate full bypass.
const ALLOWED_ANON_COOKIES = new Set([
  'blur_explicit',
  'time_format_24h',
  'anylist_device_country',
]);

const HOP_BY_HOP = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
]);

export function isPublicSsrPath(pathname) {
  return typeof pathname === 'string' && PUBLIC_SSR_PATH_RE.test(pathname);
}

/**
 * Parse cookies strictly and return a normalized variant string if and only if
 * EVERY cookie in the header is in `ALLOWED_ANON_COOKIES`. Any auth/session or
 * unknown cookie returns `null` (must bypass micro-cache completely).
 */
export function parseSafeAnonymousCookies(cookieHeader) {
  if (!cookieHeader) return '';
  const pairs = [];
  for (const part of String(cookieHeader).split(';')) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const eq = trimmed.indexOf('=');
    if (eq <= 0) return null;
    const name = trimmed.slice(0, eq).trim();
    const value = trimmed.slice(eq + 1).trim();
    if (!ALLOWED_ANON_COOKIES.has(name)) return null;
    if (value.length > 32) return null;
    pairs.push([name, value]);
  }
  pairs.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  return pairs.map(([k, v]) => `${k}=${v}`).join('&');
}

export function cacheKeyForRequest(request, rawPath, rawUrl) {
  const method = request.method || 'GET';
  if (method !== 'GET' && method !== 'HEAD') return null;
  if (!isPublicSsrPath(rawPath)) return null;

  const headers = request.headers || {};
  if (
    headers.authorization ||
    headers['x-api-key'] ||
    headers['x-profile-panel'] ||
    headers['x-contributor-panel']
  ) {
    return null;
  }

  const reqCacheControl = String(headers['cache-control'] || '').toLowerCase();
  if (/(?:^|,|\s)(?:no-cache|no-store|max-age=0)(?:\s*,|\s*$)/.test(reqCacheControl)) {
    return null;
  }

  const cookieVariant = parseSafeAnonymousCookies(headers.cookie);
  if (cookieVariant === null) return null;

  const ua = String(headers['user-agent'] || '');
  const variant = CRAWLER_UA_RE.test(ua) ? 'crawler' : 'browser';
  const normalizedUrl = rawUrl.length > 512 ? null : rawUrl;
  if (!normalizedUrl) return null;

  return `${variant}|${cookieVariant}|${normalizedUrl}`;
}

function getHeaderCI(headersObj, target) {
  const lower = target.toLowerCase();
  for (const [k, v] of Object.entries(headersObj)) {
    if (k.toLowerCase() === lower) return v;
  }
  return undefined;
}

export function isCacheableCapturedResponse(captured, maxEntryBytes) {
  if (!captured || captured.statusCode !== 200) return false;
  if (captured.body.byteLength > maxEntryBytes) return false;
  const contentType = String(getHeaderCI(captured.headers, 'content-type') || '').toLowerCase();
  if (!contentType.includes('text/html')) return false;
  if (getHeaderCI(captured.headers, 'set-cookie') !== undefined) return false;
  const cc = String(getHeaderCI(captured.headers, 'cache-control') || '').toLowerCase();
  if (/\b(?:private|no-store|no-cache)\b/.test(cc)) return false;
  return true;
}

/**
 * Minimal ServerResponse-compatible collector for capturing Astro SSR output
 * once per singleflight render without coupling to a live client socket.
 */
class CaptureResponse extends EventEmitter {
  constructor(request) {
    super();
    this.req = request;
    this.socket = request?.socket ?? null;
    this.statusCode = 200;
    this.statusMessage = 'OK';
    this.headersSent = false;
    this.writableEnded = false;
    this.writableFinished = false;
    this._headers = new Map();
    this._chunks = [];
    this._done = new Promise((resolve, reject) => {
      this._resolve = resolve;
      this._reject = reject;
    });
  }

  setHeader(name, value) {
    this._headers.set(String(name).toLowerCase(), value);
    return this;
  }

  getHeader(name) {
    return this._headers.get(String(name).toLowerCase());
  }

  getHeaders() {
    return Object.fromEntries(this._headers.entries());
  }

  getHeaderNames() {
    return Array.from(this._headers.keys());
  }

  hasHeader(name) {
    return this._headers.has(String(name).toLowerCase());
  }

  removeHeader(name) {
    this._headers.delete(String(name).toLowerCase());
  }

  appendHeader(name, value) {
    const key = String(name).toLowerCase();
    const prev = this._headers.get(key);
    if (prev === undefined) {
      this._headers.set(key, value);
    } else if (Array.isArray(prev)) {
      this._headers.set(key, prev.concat(value));
    } else {
      this._headers.set(key, [prev, value]);
    }
    return this;
  }

  flushHeaders() {
    this.headersSent = true;
  }

  writeHead(statusCode, statusMessage, headers) {
    this.statusCode = statusCode;
    let hdrs = headers;
    if (typeof statusMessage === 'string') {
      this.statusMessage = statusMessage;
    } else if (statusMessage && typeof statusMessage === 'object') {
      hdrs = statusMessage;
    }
    if (hdrs) {
      if (Array.isArray(hdrs)) {
        for (let i = 0; i < hdrs.length; i += 2) {
          this.setHeader(hdrs[i], hdrs[i + 1]);
        }
      } else {
        for (const [k, v] of Object.entries(hdrs)) {
          if (v !== undefined) this.setHeader(k, v);
        }
      }
    }
    this.headersSent = true;
    return this;
  }

  write(chunk, encoding, cb) {
    if (typeof encoding === 'function') {
      cb = encoding;
      encoding = undefined;
    }
    if (chunk !== undefined && chunk !== null && chunk.length !== 0) {
      this._chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), encoding || 'utf8'));
    }
    this.headersSent = true;
    if (typeof cb === 'function') cb();
    return true;
  }

  end(chunk, encoding, cb) {
    if (typeof chunk === 'function') {
      cb = chunk;
      chunk = undefined;
      encoding = undefined;
    } else if (typeof encoding === 'function') {
      cb = encoding;
      encoding = undefined;
    }
    if (chunk !== undefined && chunk !== null && chunk.length !== 0) {
      this._chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(String(chunk), encoding || 'utf8'));
    }
    this.headersSent = true;
    this.writableEnded = true;
    this.writableFinished = true;
    const headers = {};
    for (const [k, v] of this._headers.entries()) {
      if (!HOP_BY_HOP.has(k) && k !== 'content-length') {
        headers[k] = v;
      }
    }
    const body = this._chunks.length === 1 ? this._chunks[0] : Buffer.concat(this._chunks);
    this._resolve({
      statusCode: this.statusCode,
      headers,
      body,
    });
    if (typeof cb === 'function') cb();
    this.emit('finish');
    this.emit('close');
    return this;
  }

  destroy(err) {
    if (!this.writableEnded) {
      this.writableEnded = true;
      this._reject(err || new Error('SSR capture response destroyed'));
    }
    this.emit('close');
    return this;
  }
}

export function createSsrMicroCache({
  enabled = true,
  ttlMs = 30_000,
  swrMs = 60_000,
  maxBytes = 32 * 1024 * 1024,
  maxEntries = 512,
  maxEntryBytes = 1024 * 1024,
  allowEdgeCdn = false,
  now = () => Date.now(),
} = {}) {
  const store = new Map();
  const inflight = new Map();
  const revalidating = new Map();
  let totalBytes = 0;

  const stats = {
    hits: 0,
    staleHits: 0,
    misses: 0,
    coalesced: 0,
    bypasses: 0,
    evictions: 0,
  };

  function evictKey(key) {
    const existing = store.get(key);
    if (!existing) return;
    store.delete(key);
    totalBytes -= existing.body.byteLength;
  }

  function put(key, captured) {
    const size = captured.body.byteLength;
    if (size > maxBytes || size > maxEntryBytes) return;
    if (store.has(key)) evictKey(key);
    while (store.size >= maxEntries || (store.size > 0 && totalBytes + size > maxBytes)) {
      const oldest = store.keys().next().value;
      evictKey(oldest);
      stats.evictions += 1;
    }
    const ts = now();
    store.set(key, {
      statusCode: captured.statusCode,
      headers: captured.headers,
      body: captured.body,
      freshUntil: ts + ttlMs,
      staleUntil: ts + ttlMs + swrMs,
    });
    totalBytes += size;
  }

  function writeCaptured(response, method, captured, cacheState) {
    if (response.writableEnded || response.destroyed) return;
    response.statusCode = captured.statusCode;
    for (const [k, v] of Object.entries(captured.headers)) {
      if (v !== undefined) response.setHeader(k, v);
    }
    response.setHeader('X-AnyList-SSR-Cache', cacheState);
    if (allowEdgeCdn && (cacheState === 'HIT' || cacheState === 'STALE' || isCacheableCapturedResponse(captured, maxEntryBytes))) {
      if (!response.hasHeader('Cache-Control')) {
        const sMax = Math.max(1, Math.floor(ttlMs / 1000));
        const swr = Math.max(0, Math.floor(swrMs / 1000));
        response.setHeader('Cache-Control', `public, max-age=0, s-maxage=${sMax}, stale-while-revalidate=${swr}`);
      }
      const existingVary = String(response.getHeader('Vary') || '');
      if (!/\bcookie\b/i.test(existingVary)) {
        response.setHeader('Vary', existingVary ? `${existingVary}, Cookie` : 'Cookie');
      }
    }
    response.setHeader('Content-Length', String(captured.body.byteLength));
    response.end(method === 'HEAD' ? undefined : captured.body);
  }

  function captureRender(handler, request) {
    // Always invoke the upstream SSR handler as GET so a HEAD request can still
    // populate a complete cached body for subsequent GET requests.
    const renderReq =
      request.method === 'HEAD'
        ? Object.assign(Object.create(request), { method: 'GET' })
        : request;
    const capture = new CaptureResponse(renderReq);
    try {
      const maybePromise = handler(renderReq, capture);
      if (maybePromise && typeof maybePromise.then === 'function') {
        maybePromise.catch((err) => capture.destroy(err));
      }
    } catch (err) {
      capture.destroy(err);
    }
    return capture._done;
  }

  function runSingleflight(key, handler, request) {
    let promise = inflight.get(key);
    if (promise) {
      stats.coalesced += 1;
      return promise;
    }
    promise = captureRender(handler, request)
      .then((captured) => {
        if (isCacheableCapturedResponse(captured, maxEntryBytes)) {
          put(key, captured);
        }
        return captured;
      })
      .finally(() => {
        inflight.delete(key);
      });
    inflight.set(key, promise);
    return promise;
  }

  function triggerRevalidate(key, handler, request) {
    if (revalidating.has(key) || inflight.has(key)) return;
    const promise = captureRender(handler, request)
      .then((captured) => {
        if (isCacheableCapturedResponse(captured, maxEntryBytes)) {
          put(key, captured);
        }
      })
      .catch(() => {
        // Keep serving stale until staleUntil expires if background refresh fails.
      })
      .finally(() => {
        revalidating.delete(key);
      });
    revalidating.set(key, promise);
  }

  async function handle(request, response, handler, rawPath, rawUrl) {
    if (!enabled) {
      stats.bypasses += 1;
      return handler(request, response);
    }

    const key = cacheKeyForRequest(request, rawPath, rawUrl);
    if (!key) {
      stats.bypasses += 1;
      return handler(request, response);
    }

    const method = request.method || 'GET';
    const ts = now();
    const entry = store.get(key);
    if (entry) {
      if (ts < entry.freshUntil) {
        // Touch LRU order.
        store.delete(key);
        store.set(key, entry);
        stats.hits += 1;
        writeCaptured(response, method, entry, 'HIT');
        return;
      }
      if (ts < entry.staleUntil) {
        store.delete(key);
        store.set(key, entry);
        stats.staleHits += 1;
        writeCaptured(response, method, entry, 'STALE');
        triggerRevalidate(key, handler, request);
        return;
      }
      evictKey(key);
    }

    stats.misses += 1;
    try {
      const captured = await runSingleflight(key, handler, request);
      writeCaptured(response, method, captured, 'MISS');
    } catch (err) {
      if (!response.headersSent && !response.writableEnded) {
        response.statusCode = 500;
        response.setHeader('Content-Type', 'text/plain; charset=utf-8');
        response.end('Internal Server Error');
      }
    }
  }

  return {
    handle,
    clear() {
      store.clear();
      totalBytes = 0;
    },
    stats() {
      return {
        ...stats,
        entries: store.size,
        bytes: totalBytes,
        inflight: inflight.size,
        revalidating: revalidating.size,
      };
    },
  };
}

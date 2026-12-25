import { createHash } from 'node:crypto';
import { EventEmitter } from 'node:events';
import zlib from 'node:zlib';

const CRAWLER_UA_RE =
  /(?:Discordbot|WhatsApp|TelegramBot|Twitterbot|facebookexternalhit|Facebot|Slackbot|LinkedInBot|SkypeUriPreview|Applebot)/i;

// Strict allowlist of public catalog / marketing SSR routes eligible for
// anonymous micro-caching and singleflight coalescing. User-owned pages
// (/user/*, /profile/*, /list/*, /stats/*), settings, admin, auth, and
// private API paths are intentionally excluded.
const PUBLIC_SSR_PATH_RE =
  /^(?:\/|\/browse(?:\/(?:staff|studios))?|\/title\/[1-9]\d*|\/games\/[1-9]\d*|\/(?:person|studio|actors)\/(?:(?:catalogue|tmdb)(?:%3[Aa]|:))?[1-9]\d*|\/network\/[1-9]\d*|\/media\/(?:movie|episode)\/[1-9]\d*|\/show\/(?:tvdb\/)?[1-9]\d*|\/movies|\/shows|\/airing-today|\/trending\/(?:movies|shows)|\/about|\/privacy|\/impressum|\/legal-notice)\/?$/;

// Strict allowlist of read-only public catalog JSON API proxy routes eligible
// for short-TTL anonymous micro-caching + singleflight when the request carries
// ZERO auth cookies, Authorization headers, API keys, or streaming flags.
const PUBLIC_API_PATH_RE =
  /^\/api\/proxy\/(?:tracking\/(?:browse(?:\/(?:sections|facets|tags))?|games\/browse|title\/[1-9]\d*|contributors\/(?:person|actor|staff|studio)\/(?:catalogue|tmdb)(?:%3[Aa]|:)[1-9]\d*)|catalogue\/entities\/[1-9]\d*\/public-details|profile\/public-access-status)\/?$/;

const API_DISALLOWED_QUERY_RE = /(?:^|[?&])(?:token|api_key|stream)=/i;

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

export function isPublicApiPath(pathname) {
  return typeof pathname === 'string' && PUBLIC_API_PATH_RE.test(pathname);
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
  const isHtml = isPublicSsrPath(rawPath);
  const isApi = !isHtml && isPublicApiPath(rawPath);
  if (!isHtml && !isApi) return null;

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

  if (isApi && API_DISALLOWED_QUERY_RE.test(rawUrl)) return null;

  const ua = String(headers['user-agent'] || '');
  const variant = isApi ? 'api' : (CRAWLER_UA_RE.test(ua) ? 'crawler' : 'browser');
  const normalizedUrl = rawUrl.length > 512 ? null : rawUrl;
  if (!normalizedUrl) return null;

  return `${variant}|${isApi ? '' : cookieVariant}|${normalizedUrl}`;
}

function getHeaderCI(headersObj, target) {
  const lower = target.toLowerCase();
  for (const [k, v] of Object.entries(headersObj)) {
    if (k.toLowerCase() === lower) return v;
  }
  return undefined;
}

export function isCacheableCapturedResponse(captured, maxEntryBytes, { isApi = false } = {}) {
  if (!captured || captured.statusCode !== 200) return false;
  if (captured.body.byteLength > maxEntryBytes) return false;
  if (getHeaderCI(captured.headers, 'set-cookie') !== undefined) return false;
  const contentType = String(getHeaderCI(captured.headers, 'content-type') || '').toLowerCase();
  if (isApi) {
    return contentType.includes('application/json');
  }
  if (!contentType.includes('text/html')) return false;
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

  _toBuffer(chunk, encoding) {
    if (Buffer.isBuffer(chunk)) return chunk;
    if (ArrayBuffer.isView(chunk)) {
      return Buffer.from(chunk.buffer, chunk.byteOffset, chunk.byteLength);
    }
    return Buffer.from(String(chunk), encoding || 'utf8');
  }

  write(chunk, encoding, cb) {
    if (typeof encoding === 'function') {
      cb = encoding;
      encoding = undefined;
    }
    if (chunk !== undefined && chunk !== null && (chunk.byteLength ?? chunk.length) !== 0) {
      this._chunks.push(this._toBuffer(chunk, encoding));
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
    if (chunk !== undefined && chunk !== null && (chunk.byteLength ?? chunk.length) !== 0) {
      this._chunks.push(this._toBuffer(chunk, encoding));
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
    const existingEtag = getHeaderCI(headers, 'etag');
    const etag = existingEtag
      ? String(existingEtag)
      : `W/"${createHash('sha1').update(body).digest('base64url').slice(0, 16)}"`;
    this._resolve({
      statusCode: this.statusCode,
      headers,
      body,
      etag,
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
  apiTtlMs = 15_000,
  apiSwrMs = 30_000,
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

  function put(key, captured, { isApi = false } = {}) {
    const size = captured.body.byteLength;
    if (size > maxBytes || size > maxEntryBytes) return;
    if (store.has(key)) evictKey(key);
    while (store.size >= maxEntries || (store.size > 0 && totalBytes + size > maxBytes)) {
      const oldest = store.keys().next().value;
      evictKey(oldest);
      stats.evictions += 1;
    }
    const ts = now();
    const entryTtl = isApi ? apiTtlMs : ttlMs;
    const entrySwr = isApi ? apiSwrMs : swrMs;
    store.set(key, {
      statusCode: captured.statusCode,
      headers: captured.headers,
      body: captured.body,
      etag: captured.etag,
      freshUntil: ts + entryTtl,
      staleUntil: ts + entryTtl + entrySwr,
    });
    totalBytes += size;
  }

  function matchesIfNoneMatch(inm, etag) {
    if (!inm || !etag) return false;
    const raw = String(inm).trim();
    if (raw === '*') return true;
    const strip = (tag) => tag.trim().replace(/^W\//i, '');
    const target = strip(etag);
    return raw.split(',').some((part) => strip(part) === target);
  }

  function writeCaptured(request, response, method, captured, cacheState, { isApi = false } = {}) {
    if (response.writableEnded || response.destroyed) return;
    response.statusCode = captured.statusCode;
    for (const [k, v] of Object.entries(captured.headers)) {
      if (v !== undefined) response.setHeader(k, v);
    }
    response.setHeader('X-AnyList-SSR-Cache', cacheState);
    const cacheable = cacheState === 'HIT' || cacheState === 'STALE' || isCacheableCapturedResponse(captured, maxEntryBytes, { isApi });
    if (cacheable && captured.etag && !response.hasHeader('ETag')) {
      response.setHeader('ETag', captured.etag);
    }
    const existingVary = String(response.getHeader('Vary') || '');
    const appendVary = (token) => {
      const current = String(response.getHeader('Vary') || existingVary);
      if (!new RegExp(`\\b${token}\\b`, 'i').test(current)) {
        response.setHeader('Vary', current ? `${current}, ${token}` : token);
      }
    };
    if (cacheable) {
      if (!isApi && allowEdgeCdn && !response.hasHeader('Cache-Control')) {
        const sMax = Math.max(1, Math.floor(ttlMs / 1000));
        const swr = Math.max(0, Math.floor(swrMs / 1000));
        response.setHeader('Cache-Control', `public, max-age=0, s-maxage=${sMax}, stale-while-revalidate=${swr}`);
      } else if (!response.hasHeader('Cache-Control')) {
        response.setHeader('Cache-Control', 'private, no-cache');
      }
      appendVary('Cookie');
    }
    if (
      captured.statusCode === 200 &&
      cacheable &&
      captured.etag &&
      matchesIfNoneMatch(request?.headers?.['if-none-match'], captured.etag)
    ) {
      response.statusCode = 304;
      response.end();
      return;
    }
    let outBody = captured.body;
    const ae = String(request?.headers?.['accept-encoding'] || '').toLowerCase();
    const alreadyEncoded = response.hasHeader('Content-Encoding');
    if (!alreadyEncoded && captured.statusCode === 200 && captured.body.byteLength >= 1024 && ae) {
      if (/\bbr\b/.test(ae)) {
        if (captured.brBody === undefined) {
          const compressed = zlib.brotliCompressSync(captured.body, {
            params: {
              [zlib.constants.BROTLI_PARAM_QUALITY]: 4,
              [zlib.constants.BROTLI_PARAM_MODE]: zlib.constants.BROTLI_MODE_TEXT,
            },
          });
          captured.brBody = compressed.byteLength < captured.body.byteLength ? compressed : null;
        }
        if (captured.brBody) {
          outBody = captured.brBody;
          response.setHeader('Content-Encoding', 'br');
          appendVary('Accept-Encoding');
        }
      } else if (/\bgzip\b/.test(ae)) {
        if (captured.gzBody === undefined) {
          const compressed = zlib.gzipSync(captured.body, { level: 5 });
          captured.gzBody = compressed.byteLength < captured.body.byteLength ? compressed : null;
        }
        if (captured.gzBody) {
          outBody = captured.gzBody;
          response.setHeader('Content-Encoding', 'gzip');
          appendVary('Accept-Encoding');
        }
      }
    }
    response.setHeader('Content-Length', String(outBody.byteLength));
    response.end(method === 'HEAD' ? undefined : outBody);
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

  function runSingleflight(key, handler, request, { isApi = false } = {}) {
    let promise = inflight.get(key);
    if (promise) {
      stats.coalesced += 1;
      return promise;
    }
    promise = captureRender(handler, request)
      .then((captured) => {
        if (isCacheableCapturedResponse(captured, maxEntryBytes, { isApi })) {
          put(key, captured, { isApi });
        }
        return captured;
      })
      .finally(() => {
        inflight.delete(key);
      });
    inflight.set(key, promise);
    return promise;
  }

  function triggerRevalidate(key, handler, request, { isApi = false } = {}) {
    if (revalidating.has(key) || inflight.has(key)) return;
    const promise = captureRender(handler, request)
      .then((captured) => {
        if (isCacheableCapturedResponse(captured, maxEntryBytes, { isApi })) {
          put(key, captured, { isApi });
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

    const isApi = key.startsWith('api|');
    const method = request.method || 'GET';
    const ts = now();
    const entry = store.get(key);
    if (entry) {
      if (ts < entry.freshUntil) {
        // Touch LRU order.
        store.delete(key);
        store.set(key, entry);
        stats.hits += 1;
        writeCaptured(request, response, method, entry, 'HIT', { isApi });
        return;
      }
      if (ts < entry.staleUntil) {
        store.delete(key);
        store.set(key, entry);
        stats.staleHits += 1;
        writeCaptured(request, response, method, entry, 'STALE', { isApi });
        triggerRevalidate(key, handler, request, { isApi });
        return;
      }
      evictKey(key);
    }

    stats.misses += 1;
    try {
      const captured = await runSingleflight(key, handler, request, { isApi });
      writeCaptured(request, response, method, captured, 'MISS', { isApi });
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

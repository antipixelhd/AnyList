import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import test from 'node:test';
import {
  cacheKeyForRequest,
  createSsrMicroCache,
  isPublicApiPath,
  isPublicSsrPath,
  parseSafeAnonymousCookies,
} from '../scripts/ssr-microcache.mjs';

function makeReq(url, { method = 'GET', headers = {} } = {}) {
  const normalized = {};
  for (const [k, v] of Object.entries(headers)) {
    normalized[k.toLowerCase()] = v;
  }
  return { method, url, headers: normalized, socket: null };
}

class MockResponse extends EventEmitter {
  constructor() {
    super();
    this.statusCode = 200;
    this.headersSent = false;
    this.writableEnded = false;
    this.destroyed = false;
    this.headers = new Map();
    this.chunks = [];
    this.done = new Promise((resolve) => {
      this._resolve = resolve;
    });
  }
  setHeader(name, value) {
    this.headers.set(String(name).toLowerCase(), value);
  }
  getHeader(name) {
    return this.headers.get(String(name).toLowerCase());
  }
  hasHeader(name) {
    return this.headers.has(String(name).toLowerCase());
  }
  end(body) {
    if (body !== undefined && body !== null) {
      this.chunks.push(Buffer.isBuffer(body) ? body : Buffer.from(String(body)));
    }
    this.headersSent = true;
    this.writableEnded = true;
    this._resolve({
      statusCode: this.statusCode,
      headers: Object.fromEntries(this.headers.entries()),
      body: Buffer.concat(this.chunks).toString('utf8'),
    });
  }
}

test('route allowlist and strict anonymous cookie parsing reject private/auth requests', () => {
  assert.equal(isPublicSsrPath('/browse'), true);
  assert.equal(isPublicSsrPath('/title/1234'), true);
  assert.equal(isPublicSsrPath('/games/42'), true);
  assert.equal(isPublicSsrPath('/person/catalogue:7'), true);
  assert.equal(isPublicSsrPath('/studio/tmdb:99'), true);

  assert.equal(isPublicSsrPath('/profile'), false);
  assert.equal(isPublicSsrPath('/profile/12'), false);
  assert.equal(isPublicSsrPath('/user/alice'), false);
  assert.equal(isPublicSsrPath('/list/5'), false);
  assert.equal(isPublicSsrPath('/settings'), false);
  assert.equal(isPublicSsrPath('/api/proxy/tracking/browse'), false);
  assert.equal(isPublicApiPath('/api/proxy/tracking/browse'), true);
  assert.equal(isPublicApiPath('/api/proxy/tracking/browse/sections'), true);
  assert.equal(isPublicApiPath('/api/proxy/tracking/games/browse'), true);
  assert.equal(isPublicApiPath('/api/proxy/tracking/title/42'), true);
  assert.equal(isPublicApiPath('/api/proxy/tracking/contributors/studio/tmdb:420'), true);
  assert.equal(isPublicApiPath('/api/proxy/profile/me'), false);
  assert.equal(isPublicApiPath('/api/proxy/auth/page-context'), false);
  assert.equal(isPublicSsrPath('/login'), false);

  // Query tokens/api_keys/streams always bypass public API cache.
  assert.equal(
    cacheKeyForRequest(
      makeReq('/api/proxy/tracking/browse/sections?media_type=movie&stream=true'),
      '/api/proxy/tracking/browse/sections',
      '/api/proxy/tracking/browse/sections?media_type=movie&stream=true',
    ),
    null,
  );
  assert.equal(
    cacheKeyForRequest(
      makeReq('/api/proxy/tracking/browse?q=test&api_key=secret'),
      '/api/proxy/tracking/browse',
      '/api/proxy/tracking/browse?q=test&api_key=secret',
    ),
    null,
  );
  assert.equal(
    cacheKeyForRequest(
      makeReq('/api/proxy/tracking/browse?q=test', { headers: { Cookie: 'token=jwt' } }),
      '/api/proxy/tracking/browse',
      '/api/proxy/tracking/browse?q=test',
    ),
    null,
  );

  assert.equal(parseSafeAnonymousCookies(''), '');
  assert.equal(
    parseSafeAnonymousCookies('time_format_24h=true; blur_explicit=false'),
    'blur_explicit=false&time_format_24h=true',
  );
  assert.equal(parseSafeAnonymousCookies('token=secret-jwt'), null);
  assert.equal(parseSafeAnonymousCookies('anylist_beta_token=secret-jwt'), null);
  assert.equal(parseSafeAnonymousCookies('blur_explicit=true; token=secret'), null);
  assert.equal(parseSafeAnonymousCookies('unknown_cookie=1'), null);

  assert.equal(
    cacheKeyForRequest(makeReq('/title/42', { headers: { Authorization: 'Bearer abc' } }), '/title/42', '/title/42'),
    null,
  );
  assert.equal(
    cacheKeyForRequest(makeReq('/title/42', { headers: { Cookie: 'anylist_beta_token=xyz' } }), '/title/42', '/title/42'),
    null,
  );
  assert.equal(
    cacheKeyForRequest(makeReq('/title/42', { headers: { 'Cache-Control': 'no-cache' } }), '/title/42', '/title/42'),
    null,
  );
  assert.equal(
    cacheKeyForRequest(makeReq('/title/42', { method: 'POST' }), '/title/42', '/title/42'),
    null,
  );
});

test('singleflight coalesces 50 concurrent anonymous cold misses into 1 render and serves HIT afterward', async () => {
  let renders = 0;
  const cache = createSsrMicroCache({ ttlMs: 30_000, swrMs: 60_000, allowEdgeCdn: true });
  const handler = async (_req, res) => {
    renders += 1;
    await new Promise((r) => setTimeout(r, 25));
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.end(`<html><body>render-${renders}</body></html>`);
  };

  const results = await Promise.all(
    Array.from({ length: 50 }, async () => {
      const res = new MockResponse();
      await cache.handle(makeReq('/title/42'), res, handler, '/title/42', '/title/42');
      return res.done;
    }),
  );

  assert.equal(renders, 1);
  assert.equal(results.every((r) => r.statusCode === 200 && r.body === '<html><body>render-1</body></html>'), true);
  assert.equal(cache.stats().coalesced, 49);
  assert.match(results[0].headers['cache-control'], /s-maxage=30/);
  assert.match(results[0].headers['vary'], /Cookie/);

  const hitRes = new MockResponse();
  await cache.handle(makeReq('/title/42'), hitRes, handler, '/title/42', '/title/42');
  const hit = await hitRes.done;
  assert.equal(renders, 1);
  assert.equal(hit.headers['x-anylist-ssr-cache'], 'HIT');
  assert.equal(hit.body, '<html><body>render-1</body></html>');

  // HEAD request uses cached entry without body.
  const headRes = new MockResponse();
  await cache.handle(makeReq('/title/42', { method: 'HEAD' }), headRes, handler, '/title/42', '/title/42');
  const head = await headRes.done;
  assert.equal(head.headers['x-anylist-ssr-cache'], 'HIT');
  assert.equal(head.body, '');
});

test('auth cookies, Set-Cookie, private/no-store responses, and crawlers never cross-contaminate', async () => {
  let renders = 0;
  const cache = createSsrMicroCache({ ttlMs: 30_000, swrMs: 60_000, allowEdgeCdn: false });

  // 1. Authenticated user bypasses even when anonymous cache is hot.
  const publicHandler = (_req, res) => {
    renders += 1;
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.end(`public-${renders}`);
  };
  const r1 = new MockResponse();
  await cache.handle(makeReq('/browse'), r1, publicHandler, '/browse', '/browse');
  assert.equal((await r1.done).body, 'public-1');

  const rAuth = new MockResponse();
  await cache.handle(
    makeReq('/browse', { headers: { Cookie: 'token=user-session' } }),
    rAuth,
    (_req, res) => {
      renders += 1;
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.setHeader('Cache-Control', 'private, no-store');
      res.end('private-user-html');
    },
    '/browse',
    '/browse',
  );
  const authOut = await rAuth.done;
  assert.equal(authOut.body, 'private-user-html');
  assert.equal(authOut.headers['x-anylist-ssr-cache'], undefined);

  // 2. Crawler UA uses separate variant key and respects no-store.
  const rBot = new MockResponse();
  await cache.handle(
    makeReq('/browse', { headers: { 'User-Agent': 'Discordbot/2.0' } }),
    rBot,
    (_req, res) => {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.setHeader('Cache-Control', 'no-store');
      res.end('og-card-html');
    },
    '/browse',
    '/browse',
  );
  assert.equal((await rBot.done).body, 'og-card-html');
  assert.equal(cache.stats().entries, 1);

  // 3. Responses carrying Set-Cookie are never cached.
  const rSetCookie = new MockResponse();
  await cache.handle(
    makeReq('/title/99'),
    rSetCookie,
    (_req, res) => {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.setHeader('Set-Cookie', 'blur_explicit=true; Path=/');
      res.end('with-cookie');
    },
    '/title/99',
    '/title/99',
  );
  assert.equal((await rSetCookie.done).body, 'with-cookie');
  assert.equal(cache.stats().entries, 1);
});

test('stale-while-revalidate serves STALE immediately and refreshes once in background', async () => {
  let clock = 1_000_000;
  let renders = 0;
  const cache = createSsrMicroCache({
    ttlMs: 10_000,
    swrMs: 30_000,
    now: () => clock,
  });

  const handler = async (_req, res) => {
    renders += 1;
    await new Promise((r) => setTimeout(r, 15));
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.end(`version-${renders}`);
  };

  const r1 = new MockResponse();
  await cache.handle(makeReq('/games/7'), r1, handler, '/games/7', '/games/7');
  assert.equal((await r1.done).body, 'version-1');

  // Advance past fresh TTL (10s) into SWR window (15s).
  clock += 15_000;
  const [staleA, staleB] = await Promise.all([
    (async () => {
      const res = new MockResponse();
      await cache.handle(makeReq('/games/7'), res, handler, '/games/7', '/games/7');
      return res.done;
    })(),
    (async () => {
      const res = new MockResponse();
      await cache.handle(makeReq('/games/7'), res, handler, '/games/7', '/games/7');
      return res.done;
    })(),
  ]);

  assert.equal(staleA.headers['x-anylist-ssr-cache'], 'STALE');
  assert.equal(staleA.body, 'version-1');
  assert.equal(staleB.headers['x-anylist-ssr-cache'], 'STALE');

  // Wait for single background refresh to complete.
  await new Promise((r) => setTimeout(r, 35));
  assert.equal(renders, 2);

  const fresh = new MockResponse();
  await cache.handle(makeReq('/games/7'), fresh, handler, '/games/7', '/games/7');
  const freshOut = await fresh.done;
  assert.equal(freshOut.headers['x-anylist-ssr-cache'], 'HIT');
  assert.equal(freshOut.body, 'version-2');
});

test('LRU byte and entry caps bound memory usage', async () => {
  const cache = createSsrMicroCache({ maxEntries: 2, maxBytes: 100 });
  const makeHandler = (text) => (_req, res) => {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    res.end(text);
  };

  for (const id of [1, 2, 3]) {
    const res = new MockResponse();
    await cache.handle(makeReq(`/title/${id}`), res, makeHandler('x'.repeat(40)), `/title/${id}`, `/title/${id}`);
    await res.done;
  }

  assert.equal(cache.stats().entries, 2);
  assert.equal(cache.stats().bytes, 80);
  assert.equal(cache.stats().evictions, 1);
});

test('public catalog JSON proxy routes micro-cache for anonymous callers and bypass for authenticated callers', async () => {
  let calls = 0;
  const cache = createSsrMicroCache({ apiTtlMs: 15_000, apiSwrMs: 30_000 });
  const handler = async (_req, res) => {
    calls += 1;
    await new Promise((r) => setTimeout(r, 15));
    res.setHeader('Content-Type', 'application/json');
    res.setHeader('Cache-Control', 'private, no-store');
    res.end(JSON.stringify({ sections: [{ id: calls }] }));
  };

  const url = '/api/proxy/tracking/browse/sections?media_type=movie';
  const path = '/api/proxy/tracking/browse/sections';
  const burst = await Promise.all(
    Array.from({ length: 15 }, async () => {
      const res = new MockResponse();
      await cache.handle(makeReq(url), res, handler, path, url);
      return res.done;
    }),
  );
  assert.equal(calls, 1);
  assert.equal(burst.every((r) => r.statusCode === 200 && r.body === '{"sections":[{"id":1}]}'), true);

  // Subsequent anonymous call is a cache HIT.
  const hitRes = new MockResponse();
  await cache.handle(makeReq(url), hitRes, handler, path, url);
  const hit = await hitRes.done;
  assert.equal(calls, 1);
  assert.equal(hit.headers['x-anylist-ssr-cache'], 'HIT');

  // Authenticated caller with session cookie bypasses completely and hits backend.
  const authRes = new MockResponse();
  await cache.handle(makeReq(url, { headers: { Cookie: 'anylist_beta_token=secret' } }), authRes, handler, path, url);
  const auth = await authRes.done;
  assert.equal(calls, 2);
  assert.equal(auth.headers['x-anylist-ssr-cache'], undefined);
  assert.equal(auth.body, '{"sections":[{"id":2}]}');
});

test('Uint8Array chunks preserve UTF-8 HTML bytes, support ETag/304, and serve cached Brotli when requested', async () => {
  const zlib = await import('node:zlib');
  const cache = createSsrMicroCache({ ttlMs: 30_000, swrMs: 60_000, allowEdgeCdn: false });
  const html = `<!DOCTYPE html><html lang="en"><head><title>Browse · AnyList</title></head><body>${'<p>Hello AnyList</p>'.repeat(120)}</body></html>`;
  const encoder = new TextEncoder();

  const handler = (_req, res) => {
    res.setHeader('Content-Type', 'text/html; charset=utf-8');
    // Simulate @astrojs/node writing raw Uint8Array (non-Buffer) chunks.
    const bytes = encoder.encode(html);
    res.write(bytes.subarray(0, 64));
    res.end(bytes.subarray(64));
  };

  // 1. Plain request preserves exact UTF-8 HTML (never comma-separated bytes!) and sets ETag.
  const r1 = new MockResponse();
  await cache.handle(makeReq('/browse'), r1, handler, '/browse', '/browse');
  const out1 = await r1.done;
  assert.equal(out1.statusCode, 200);
  assert.equal(out1.body, html);
  assert.match(out1.headers.etag || '', /^W\/"/);

  // 2. Conditional If-None-Match returns 0-byte 304 Not Modified.
  const r304 = new MockResponse();
  await cache.handle(
    makeReq('/browse', { headers: { 'If-None-Match': out1.headers.etag } }),
    r304,
    handler,
    '/browse',
    '/browse',
  );
  const out304 = await r304.done;
  assert.equal(out304.statusCode, 304);
  assert.equal(out304.body, '');

  // 3. Accept-Encoding: br serves pre-compressed Brotli body from cached entry.
  const brChunks = [];
  const brRes = new MockResponse();
  brRes.end = (body) => {
    if (body) brChunks.push(Buffer.from(body));
    brRes.headersSent = true;
    brRes.writableEnded = true;
    brRes._resolve({
      statusCode: brRes.statusCode,
      headers: Object.fromEntries(brRes.headers.entries()),
      raw: Buffer.concat(brChunks),
    });
  };
  await cache.handle(
    makeReq('/browse', { headers: { 'Accept-Encoding': 'gzip, br' } }),
    brRes,
    handler,
    '/browse',
    '/browse',
  );
  const outBr = await brRes.done;
  assert.equal(outBr.statusCode, 200);
  assert.equal(outBr.headers['content-encoding'], 'br');
  assert.equal(zlib.brotliDecompressSync(outBr.raw).toString('utf8'), html);
  assert.ok(outBr.raw.byteLength < Buffer.byteLength(html) / 5);
});

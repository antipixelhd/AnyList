import assert from 'node:assert/strict';
import http from 'node:http';
import test from 'node:test';
import {
  createApiProxyFastPath,
  extractCookie,
  isAnonymousGatedApiRoute,
  isSameOrigin,
  requiresSameOrigin,
  sessionCookieName,
} from '../scripts/api-proxy-fastpath.mjs';
import { createSsrMicroCache } from '../scripts/ssr-microcache.mjs';

function listen(server) {
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address();
      resolve(addr.port);
    });
  });
}

function closeServer(server) {
  return new Promise((resolve) => server.close(() => resolve()));
}

function httpFetch(port, reqPath, { method = 'GET', headers = {}, body = null } = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      { hostname: '127.0.0.1', port, path: reqPath, method, headers },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          resolve({
            status: res.statusCode,
            headers: res.headers,
            body: Buffer.concat(chunks),
            text: () => Buffer.concat(chunks).toString('utf8'),
          });
        });
      },
    );
    req.on('error', reject);
    if (body !== null) req.write(body);
    req.end();
  });
}

test('sessionCookieName and extractCookie handle production and preview slots safely', () => {
  assert.equal(sessionCookieName('token', undefined), 'token');
  assert.equal(sessionCookieName('token', 'beta'), 'anylist_beta_token');
  assert.equal(sessionCookieName('token', 'development-1'), 'anylist_development_1_token');
  assert.throws(() => sessionCookieName('token', 'bad slot'));

  const header = 'token=prod; anylist_beta_token=beta%2Btok; anylist_development_1_token="dev1"';
  assert.equal(extractCookie(header, 'token'), 'prod');
  assert.equal(extractCookie(header, 'anylist_beta_token'), 'beta+tok');
  assert.equal(extractCookie(header, 'anylist_development_1_token'), 'dev1');
  assert.equal(extractCookie('token=%ZZ', 'token'), '%ZZ');
  assert.equal(extractCookie('', 'token'), undefined);
});

test('requiresSameOrigin and isSameOrigin match middleware CSRF rules', () => {
  assert.equal(requiresSameOrigin('GET', '/api/proxy/tracking/title/1', true, false), false);
  assert.equal(requiresSameOrigin('POST', '/api/proxy/tracking/entries', true, false), true);
  assert.equal(requiresSameOrigin('POST', '/api/proxy/tracking/entries', true, true), false);
  assert.equal(requiresSameOrigin('POST', '/api/proxy/tracking/catalog/movie/123', false, false), true);
  assert.equal(requiresSameOrigin('POST', '/api/proxy/tracking/games/resolve/456', false, false), true);
  assert.equal(requiresSameOrigin('POST', '/api/proxy/webhooks/test', false, false), false);

  assert.equal(
    isSameOrigin({ host: 'anylist.win', origin: 'https://anylist.win' }, 'https://anylist.win'),
    true,
  );
  assert.equal(
    isSameOrigin({ host: 'anylist.win', origin: 'https://evil.example' }, 'https://anylist.win'),
    false,
  );
  assert.equal(
    isSameOrigin({ host: 'anylist.win' }, 'https://anylist.win'),
    false,
  );
});

test('signed-in API requests bypass Astro, forward slot token as Bearer, strip cookies, and set security headers', async () => {
  const received = [];
  const backend = http.createServer((req, res) => {
    received.push({ url: req.url, method: req.method, headers: req.headers });
    res.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'private, no-store' });
    res.end(JSON.stringify({ ok: true }));
  });
  const backendPort = await listen(backend);

  let astroCalls = 0;
  const fastPath = createApiProxyFastPath({
    backendPort,
    previewSlot: 'beta',
    serverUrl: 'https://beta.anylist.win',
  });
  const frontend = http.createServer((req, res) => {
    void fastPath.handle(req, res, (_r, w) => {
      astroCalls += 1;
      w.writeHead(200);
      w.end('astro');
    });
  });
  const frontendPort = await listen(frontend);

  try {
    const res = await httpFetch(frontendPort, '/api/proxy/tracking/title/42?episodes=false', {
      headers: {
        Cookie: 'token=prod_should_be_ignored; anylist_beta_token=beta_secret',
        Accept: 'application/json',
      },
    });
    assert.equal(res.status, 200);
    assert.equal(astroCalls, 0);
    assert.equal(received.length, 1);
    assert.equal(received[0].url, '/tracking/title/42?episodes=false');
    assert.equal(received[0].headers.authorization, 'Bearer beta_secret');
    assert.equal(received[0].headers.cookie, undefined);
    assert.equal(res.headers['x-frame-options'], 'DENY');
    assert.equal(res.headers['x-content-type-options'], 'nosniff');
    assert.equal(res.headers['cache-control'], 'private, no-store');

    // Cross-origin cookie-authenticated write is rejected with 403 before touching backend
    const csrfRes = await httpFetch(frontendPort, '/api/proxy/tracking/entries', {
      method: 'POST',
      headers: {
        Host: 'beta.anylist.win',
        Origin: 'https://evil.example',
        Cookie: 'anylist_beta_token=beta_secret',
        'Content-Type': 'application/json',
      },
      body: '{"media_id":42}',
    });
    assert.equal(csrfRes.status, 403);
    assert.equal(received.length, 1);

    // Same-origin cookie-authenticated write succeeds and forwards body intact
    const okWrite = await httpFetch(frontendPort, '/api/proxy/tracking/entries', {
      method: 'POST',
      headers: {
        Host: 'beta.anylist.win',
        Origin: 'https://beta.anylist.win',
        Cookie: 'anylist_beta_token=beta_secret',
        'Content-Type': 'application/json',
      },
      body: '{"media_id":42}',
    });
    assert.equal(okWrite.status, 200);
    assert.equal(received.length, 2);
    assert.equal(received[1].method, 'POST');
  } finally {
    fastPath.close();
    await Promise.all([closeServer(frontend), closeServer(backend)]);
  }
});

test('anonymous gated routes check public-access-status and fall back to Astro when private or disabled', async () => {
  let loggedOutEnabled = true;
  let statusChecks = 0;
  const backend = http.createServer((req, res) => {
    if (req.url === '/profile/public-access-status') {
      statusChecks += 1;
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ enable_logged_out_navigation: loggedOutEnabled }));
      return;
    }
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ path: req.url }));
  });
  const backendPort = await listen(backend);

  let astroCalls = 0;
  const fastPath = createApiProxyFastPath({ backendPort });
  const frontend = http.createServer((req, res) => {
    void fastPath.handle(req, res, (_r, w) => {
      astroCalls += 1;
      w.writeHead(302, { Location: '/login' });
      w.end();
    });
  });
  const frontendPort = await listen(frontend);

  try {
    // Public catalog route fast-paths when logged-out navigation is enabled, caching status check
    const r1 = await httpFetch(frontendPort, '/api/proxy/tracking/browse?media_type=movie&q=star');
    const r2 = await httpFetch(frontendPort, '/api/proxy/tracking/browse/sections?media_type=movie');
    assert.equal(r1.status, 200);
    assert.equal(r2.status, 200);
    assert.equal(statusChecks, 1);
    assert.equal(astroCalls, 0);

    // Private API route without token falls back to Astro (login redirect)
    const priv = await httpFetch(frontendPort, '/api/proxy/auth/me');
    assert.equal(priv.status, 302);
    assert.equal(astroCalls, 1);

    // When logged-out navigation is disabled, gated anonymous route falls back to Astro
    loggedOutEnabled = false;
    fastPath.clearPublicAccessCache();
    const blocked = await httpFetch(frontendPort, '/api/proxy/tracking/browse?media_type=movie');
    assert.equal(blocked.status, 302);
    assert.equal(astroCalls, 2);
  } finally {
    fastPath.close();
    await Promise.all([closeServer(frontend), closeServer(backend)]);
  }
});

test('redirects, uploads, sharing/image CDN header, mkv remap, and malformed tokens match Astro proxy', async (t) => {
  t.mock.method(console, 'error', () => {});
  let upstreamMode = 'ok';
  const backend = http.createServer((req, res) => {
    if (upstreamMode === 'redir-ok') {
      res.writeHead(302, {
        Location: 'https://image.tmdb.org/t/p/w500/p.jpg',
        'Cache-Control': 'public, max-age=86400',
      });
      res.end();
      return;
    }
    if (upstreamMode === 'redir-evil') {
      res.writeHead(302, { Location: 'https://evil.example/a.jpg' });
      res.end();
      return;
    }
    if (upstreamMode === 'mkv') {
      res.writeHead(206, { 'Content-Type': 'video/x-matroska', 'Content-Range': 'bytes 0-2/3' });
      res.end('abc');
      return;
    }
    if (req.url.startsWith('/sharing/image')) {
      res.writeHead(200, { 'Content-Type': 'image/jpeg', 'Cache-Control': 'no-store' });
      res.end(Buffer.from([0xff, 0xd8, 0xff]));
      return;
    }
    res.writeHead(204);
    res.end();
  });
  const backendPort = await listen(backend);
  const fastPath = createApiProxyFastPath({ backendPort });
  const frontend = http.createServer((req, res) => {
    void fastPath.handle(req, res, (_r, w) => {
      w.writeHead(500);
      w.end('unexpected astro');
    });
  });
  const frontendPort = await listen(frontend);

  try {
    // Malformed token query -> 400
    const badTok = await httpFetch(frontendPort, '/api/proxy/sharing/test?token=bad%0Aheader');
    assert.equal(badTok.status, 400);

    // Allowed redirect
    upstreamMode = 'redir-ok';
    const rOk = await httpFetch(frontendPort, '/api/proxy/sharing/poster');
    assert.equal(rOk.status, 302);
    assert.equal(rOk.headers.location, 'https://image.tmdb.org/t/p/w500/p.jpg');
    assert.equal(rOk.headers['cache-control'], 'public, max-age=86400');

    // Disallowed redirect -> 502
    upstreamMode = 'redir-evil';
    const rBad = await httpFetch(frontendPort, '/api/proxy/sharing/poster');
    assert.equal(rBad.status, 502);

    // MKV content-type remapped to video/webm
    upstreamMode = 'mkv';
    const mkv = await httpFetch(frontendPort, '/api/proxy/media/stream/1', {
      headers: { Range: 'bytes=0-2' },
    });
    assert.equal(mkv.status, 206);
    assert.equal(mkv.headers['content-type'], 'video/webm');
    assert.equal(mkv.text(), 'abc');

    // sharing/image anonymous title JPEG opts into Cloudflare-CDN-Cache-Control
    upstreamMode = 'ok';
    const imgOk = await httpFetch(frontendPort, '/api/proxy/sharing/image?path=%2Ftitle%2F457');
    assert.equal(imgOk.status, 200);
    assert.equal(imgOk.headers['cloudflare-cdn-cache-control'], 'public, s-maxage=86400');

    const imgWithCookie = await httpFetch(frontendPort, '/api/proxy/sharing/image?path=%2Ftitle%2F457', {
      headers: { Cookie: 'theme=dark' },
    });
    assert.equal(imgWithCookie.status, 200);
    assert.equal(imgWithCookie.headers['cloudflare-cdn-cache-control'], undefined);

    // Oversized avatar upload rejected with 413 before hitting backend
    const bigAvatar = await httpFetch(frontendPort, '/api/proxy/profile/me/avatar', {
      method: 'POST',
      headers: {
        Host: '127.0.0.1',
        Origin: 'http://127.0.0.1',
        Cookie: 'token=ok',
        'Content-Length': String(4 * 1024 * 1024),
      },
      body: Buffer.alloc(4 * 1024 * 1024),
    });
    assert.equal(bigAvatar.status, 413);
  } finally {
    fastPath.close();
    await Promise.all([closeServer(frontend), closeServer(backend)]);
  }
});

test('fast-path composes cleanly under ssrMicroCache CaptureResponse', async () => {
  let hits = 0;
  const backend = http.createServer((req, res) => {
    if (req.url === '/profile/public-access-status') {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ enable_logged_out_navigation: true }));
      return;
    }
    hits += 1;
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ hits, items: [1, 2, 3] }));
  });
  const backendPort = await listen(backend);

  const fastPath = createApiProxyFastPath({ backendPort });
  const microCache = createSsrMicroCache({ enabled: true });
  const handler = (req, res) => fastPath.handle(req, res, (_r, w) => { w.writeHead(500); w.end(); });
  const frontend = http.createServer((req, res) => {
    const rawUrl = req.url || '/';
    const q = rawUrl.indexOf('?');
    const rawPath = q === -1 ? rawUrl : rawUrl.slice(0, q);
    void microCache.handle(req, res, handler, rawPath, rawUrl);
  });
  const frontendPort = await listen(frontend);

  try {
    const first = await httpFetch(frontendPort, '/api/proxy/tracking/browse/sections?media_type=movie');
    const second = await httpFetch(frontendPort, '/api/proxy/tracking/browse/sections?media_type=movie');
    assert.equal(first.status, 200);
    assert.equal(first.headers['x-anylist-ssr-cache'], 'MISS');
    assert.equal(second.status, 200);
    assert.equal(second.headers['x-anylist-ssr-cache'], 'HIT');
    assert.equal(hits, 1);
    assert.deepEqual(JSON.parse(second.text()), { hits: 1, items: [1, 2, 3] });
    assert.equal(isAnonymousGatedApiRoute('GET', '/api/proxy/tracking/browse/sections'), true);
  } finally {
    fastPath.close();
    await Promise.all([closeServer(frontend), closeServer(backend)]);
  }
});

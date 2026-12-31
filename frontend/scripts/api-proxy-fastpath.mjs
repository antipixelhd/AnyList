import http from 'node:http';

const ALLOWED_METHODS = new Set(['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE']);

const ALLOWED_REDIRECT_HOSTS = new Set([
  'image.tmdb.org',
  'artworks.thetvdb.com',
  'images.igdb.com',
  'cdn2.steamgriddb.com',
  'images.metahub.space',
]);

const SECURITY_HEADERS = Object.freeze({
  'X-Frame-Options': 'DENY',
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'strict-origin-when-cross-origin',
  'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
  'Content-Security-Policy-Report-Only':
    "script-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; report-uri /api/csp-report; report-to csp",
});

const PUBLIC_API_PREFIXES = [
  '/api/proxy/sharing/',
  '/api/proxy/webhooks/',
  '/api/proxy/auth/has-users',
  '/api/proxy/auth/bootstrap-restore',
  '/api/proxy/auth/device/code',
  '/api/proxy/auth/device/token',
  '/api/proxy/media/stream/',
  '/api/proxy/radarr-compat/',
  '/api/proxy/sonarr-compat/',
];

const ANON_GATED_API_ANY_METHOD_RE =
  /^\/api\/proxy\/(?:tracking\/(?:catalog(?:\/(?:movie|series)\/[1-9][0-9]*\/preview)?|browse(?:\/facets|\/tags|\/sections)?|people\/[^/]+|title\/\d+(?:\/(?:background|artwork-preview))?|profile\/[^/]+\/(?:(?:movie|series|all)(?:\/(?:list|index|rows))?|stats\/(?:overview|summary))|(?:studios|staff)\/(?:catalogue|tmdb)(?:%3[Aa]|:)\d+|contributors\/(?:actor|staff|person|studio)\/(?:catalogue|tmdb)(?:%3[Aa]|:)\d+)|profile\/(?:avatar|background)\/\d+|media\/(?:trending\/(?:movies|shows|trailers)|airing-today\/collected|on-air-today|now-playing|upcoming|top-rated-(?:movies|shows)|on-air-this-week|hidden-gems|streaming))\/?$/;

const ANON_GATED_API_GET_RE =
  /^\/api\/proxy\/tracking\/(?:people\/[^/]+\/social|profile\/[^/]+\/series\/[1-9]\d*\/seasons|title\/[1-9]\d*\/episode-images|contributors\/(?:person|actor|staff)\/(?:catalogue|tmdb)(?:%3[Aa]|:)[1-9][0-9]*\/images|contributors\/person\/(?:catalogue|tmdb)(?:%3[Aa]|:)[1-9][0-9]*\/(?:availability|series\/[1-9][0-9]*\/episode-credits)|contributors\/studio\/(?:catalogue|tmdb)(?:%3[Aa]|:)[1-9][0-9]*(?:\/availability)?)\/?$/;

const ANON_GATED_API_GET_HEAD_RE =
  /^\/api\/proxy\/(?:catalogue\/entities\/[1-9][0-9]*\/(?:public-)?details|tracking\/games\/(?:search|browse(?:\/(?:facets|sections))?|works\/[1-9][0-9]*\/(?:info|children|ratings|offers|achievements)|users\/[^/]+\/(?:list|favorites|index|rows))|tracking\/people\/[^/]+\/header)\/?$/;

const ANON_GATED_API_POST_RE =
  /^\/api\/proxy\/tracking\/(?:catalog\/(?:movie|series)|games\/resolve)\/[1-9][0-9]*\/?$/;

const FORWARD_REQUEST_HEADERS = [
  'content-type',
  'range',
  'if-none-match',
  'if-modified-since',
  'accept',
  'x-api-key',
];

const FORWARD_RESPONSE_HEADERS = [
  ['content-range', 'Content-Range'],
  ['accept-ranges', 'Accept-Ranges'],
  ['content-length', 'Content-Length'],
  ['content-disposition', 'Content-Disposition'],
  ['cache-control', 'Cache-Control'],
  ['etag', 'ETag'],
  ['last-modified', 'Last-Modified'],
  ['retry-after', 'Retry-After'],
  ['vary', 'Vary'],
  ['x-accel-buffering', 'X-Accel-Buffering'],
];

const INVALID_HEADER_VALUE_RE = /[\r\n\0]/;

export function sessionCookieName(name = 'token', slot = process.env.PREVIEW_SLOT) {
  if (!slot) return name;
  if (!/^(beta|development-[1-9][0-9]*)$/.test(slot)) {
    throw new Error('Invalid PREVIEW_SLOT');
  }
  return `anylist_${slot.replaceAll('-', '_')}_${name}`;
}

export function extractCookie(cookieHeader, targetName) {
  if (!cookieHeader || !targetName) return undefined;
  for (const part of String(cookieHeader).split(';')) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const eq = trimmed.indexOf('=');
    if (eq <= 0) continue;
    if (trimmed.slice(0, eq).trim() !== targetName) continue;
    let raw = trimmed.slice(eq + 1).trim();
    if (raw.length >= 2 && raw.startsWith('"') && raw.endsWith('"')) {
      raw = raw.slice(1, -1);
    }
    try {
      return decodeURIComponent(raw);
    } catch {
      return raw;
    }
  }
  return undefined;
}

export function requiresSameOrigin(method, pathname, hasSession, hasBearerAuth) {
  if (method === 'GET' || method === 'HEAD' || method === 'OPTIONS') return false;
  if (!hasBearerAuth && ANON_GATED_API_POST_RE.test(pathname)) return true;
  return !pathname.startsWith('/api/proxy/') || (hasSession && !hasBearerAuth);
}

export function isSameOrigin(headers, serverUrl, additionalPublicUrls = []) {
  const origin = headers?.origin;
  if (!origin || typeof origin !== 'string') return false;
  try {
    const host = headers.host;
    const proto = String(headers['x-forwarded-proto'] || '').split(',')[0].trim() || 'http';
    const expected = new URL(`${proto}://${host || 'localhost'}`);
    const configuredUrls = [serverUrl, ...additionalPublicUrls]
      .filter(Boolean)
      .map((candidate) => new URL(candidate));
    const fwdHost = headers['x-forwarded-host'];
    const configured =
      configuredUrls.find((candidate) => candidate.host === host) ||
      configuredUrls.find((candidate) => candidate.host === fwdHost);
    if (configured) return origin === configured.origin;
    return origin === expected.origin;
  } catch {
    return false;
  }
}

export function isPublicApiPrefix(pathname) {
  return PUBLIC_API_PREFIXES.some((prefix) => pathname.startsWith(prefix));
}

export function isAnonymousGatedApiRoute(method, pathname) {
  if (ANON_GATED_API_ANY_METHOD_RE.test(pathname)) return true;
  if (method === 'GET' && ANON_GATED_API_GET_RE.test(pathname)) return true;
  if ((method === 'GET' || method === 'HEAD') && ANON_GATED_API_GET_HEAD_RE.test(pathname)) return true;
  if (method === 'POST' && ANON_GATED_API_POST_RE.test(pathname)) return true;
  return false;
}

function applySecurityHeaders(response) {
  for (const [header, value] of Object.entries(SECURITY_HEADERS)) {
    response.setHeader(header, value);
  }
}

function writeStatus(response, statusCode, body, contentType) {
  if (response.writableEnded || response.destroyed) return;
  response.statusCode = statusCode;
  applySecurityHeaders(response);
  if (contentType) response.setHeader('Content-Type', contentType);
  if (body !== undefined && body !== null) {
    const buf = Buffer.isBuffer(body) ? body : Buffer.from(String(body), 'utf8');
    response.setHeader('Content-Length', String(buf.byteLength));
    response.end(buf);
  } else {
    response.end();
  }
}

function readLimitedBody(request, maxBytes) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    let settled = false;

    const finish = (err, value) => {
      if (settled) return;
      settled = true;
      cleanup();
      if (err) reject(err);
      else resolve(value);
    };

    const onData = (chunk) => {
      const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
      size += buf.byteLength;
      if (size > maxBytes) {
        request.pause();
        finish(null, { tooLarge: true });
        return;
      }
      chunks.push(buf);
    };
    const onEnd = () => {
      finish(null, { tooLarge: false, body: chunks.length === 1 ? chunks[0] : Buffer.concat(chunks) });
    };
    const onError = (err) => finish(err);
    const onAborted = () => finish(Object.assign(new Error('Request aborted'), { aborted: true }));

    const cleanup = () => {
      request.off('data', onData);
      request.off('end', onEnd);
      request.off('error', onError);
      request.off('aborted', onAborted);
    };

    request.on('data', onData);
    request.on('end', onEnd);
    request.on('error', onError);
    request.on('aborted', onAborted);
  });
}

export function createApiProxyFastPath({
  enabled = true,
  backendHost = '127.0.0.1',
  backendPort = Number(process.env.BACKEND_PORT || 7331),
  previewSlot = process.env.PREVIEW_SLOT,
  serverUrl = process.env.SERVER_URL,
  additionalPublicOrigins = (process.env.ADDITIONAL_PUBLIC_ORIGINS || '')
    .split(',')
    .map((v) => v.trim())
    .filter(Boolean),
  publicAccessTtlMs = 15_000,
  now = () => Date.now(),
} = {}) {
  const tokenCookie = sessionCookieName('token', previewSlot);
  const agent = new http.Agent({
    keepAlive: true,
    keepAliveMsecs: 60_000,
    maxSockets: 256,
    maxFreeSockets: 64,
    scheduling: 'lifo',
  });

  let publicAccessCache = null; // { value: boolean, expiresAt: number }
  let publicAccessInflight = null;

  const stats = {
    fastPathed: 0,
    fallbacks: 0,
    errors: 0,
    redirects: 0,
  };

  function fetchPublicAccessEnabled() {
    const ts = now();
    if (publicAccessCache && ts < publicAccessCache.expiresAt) {
      return Promise.resolve(publicAccessCache.value);
    }
    if (publicAccessInflight) return publicAccessInflight;

    publicAccessInflight = new Promise((resolve) => {
      const req = http.request(
        {
          hostname: backendHost,
          port: backendPort,
          path: '/profile/public-access-status',
          method: 'GET',
          agent,
          timeout: 3000,
        },
        (res) => {
          const chunks = [];
          res.on('data', (c) => chunks.push(c));
          res.on('end', () => {
            let allowed = false;
            if (res.statusCode === 200) {
              try {
                const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8'));
                allowed = Boolean(parsed?.enable_logged_out_navigation);
              } catch {
                allowed = false;
              }
            }
            publicAccessCache = { value: allowed, expiresAt: now() + publicAccessTtlMs };
            resolve(allowed);
          });
          res.on('error', () => resolve(false));
        },
      );
      req.on('timeout', () => {
        req.destroy();
        resolve(false);
      });
      req.on('error', () => resolve(false));
      req.end();
    }).finally(() => {
      publicAccessInflight = null;
    });

    return publicAccessInflight;
  }

  async function forwardToBackend(request, response, { method, proxyPath, rawSearch, searchParams, token }) {
    const forwardHeaders = {};
    const authHeader = request.headers.authorization;
    if (authHeader) {
      if (INVALID_HEADER_VALUE_RE.test(String(authHeader))) {
        writeStatus(response, 400);
        return;
      }
      forwardHeaders.authorization = String(authHeader);
    } else {
      const tokenQuery = searchParams.get('token');
      if (tokenQuery) {
        if (INVALID_HEADER_VALUE_RE.test(tokenQuery)) {
          writeStatus(response, 400);
          return;
        }
        forwardHeaders.authorization = `Bearer ${tokenQuery}`;
      } else if (token) {
        if (INVALID_HEADER_VALUE_RE.test(token)) {
          writeStatus(response, 400);
          return;
        }
        forwardHeaders.authorization = `Bearer ${token}`;
      }
    }

    for (const h of FORWARD_REQUEST_HEADERS) {
      const v = request.headers[h];
      if (v !== undefined) forwardHeaders[h] = v;
    }

    const hasBody = method !== 'GET' && method !== 'HEAD';
    const profileUpload = method === 'POST' && /^profile\/me\/(avatar|background)$/.test(proxyPath);
    const backloggdUpload = method === 'POST' && proxyPath === 'tracking/games/import/backloggd/preview';
    const creditWait =
      method === 'GET' &&
      /^tracking\/games\/works\/[1-9]\d*\/credits$/.test(proxyPath) &&
      searchParams.has('revision');
    const browseWindow =
      method === 'GET' && proxyPath === 'tracking/browse' && searchParams.has('window_target');
    const forwardCancellation = creditWait || backloggdUpload || browseWindow;

    let bufferedBody = null;
    if (profileUpload || backloggdUpload) {
      const megabytes = backloggdUpload ? 5 : proxyPath.endsWith('/avatar') ? 3 : 6;
      const max = megabytes * 1024 * 1024 + (profileUpload ? 65536 : 0);
      const tooLarge = () =>
        writeStatus(
          response,
          413,
          JSON.stringify({ detail: `Maximum upload size is ${megabytes} MB.` }),
          'application/json',
        );
      if (Number(request.headers['content-length'] || 0) > max) {
        tooLarge();
        return;
      }
      try {
        const result = await readLimitedBody(request, max);
        if (result.tooLarge) {
          tooLarge();
          return;
        }
        bufferedBody = result.body;
        forwardHeaders['content-length'] = String(bufferedBody.byteLength);
      } catch (err) {
        if (forwardCancellation && err?.aborted) {
          writeStatus(response, 499);
          return;
        }
        writeStatus(response, 400);
        return;
      }
    } else if (hasBody) {
      if (request.headers['content-length'] !== undefined) {
        forwardHeaders['content-length'] = request.headers['content-length'];
      }
      if (request.headers['transfer-encoding'] !== undefined) {
        forwardHeaders['transfer-encoding'] = request.headers['transfer-encoding'];
      }
    }

    const backendPath = `/${proxyPath}${rawSearch}`;

    await new Promise((resolve) => {
      let settled = false;
      let clientAborted = false;
      const done = () => {
        if (settled) return;
        settled = true;
        cleanupCancel();
        resolve();
      };

      const upstreamReq = http.request(
        {
          hostname: backendHost,
          port: backendPort,
          path: backendPath,
          method,
          headers: forwardHeaders,
          agent,
        },
        (upstreamRes) => {
          const status = upstreamRes.statusCode || 502;
          const headers = upstreamRes.headers;

          if (status >= 300 && status < 400 && headers.location) {
            upstreamRes.resume();
            let allowed = false;
            try {
              const target = new URL(String(headers.location));
              allowed =
                target.protocol === 'https:' &&
                !target.username &&
                !target.password &&
                ALLOWED_REDIRECT_HOSTS.has(target.hostname);
            } catch {
              allowed = false;
            }
            if (!allowed) {
              stats.errors += 1;
              console.error('Proxy refused to forward an unexpected redirect');
              writeStatus(response, 502);
              done();
              return;
            }
            stats.redirects += 1;
            if (!response.writableEnded && !response.destroyed) {
              response.statusCode = status;
              applySecurityHeaders(response);
              response.setHeader('Location', headers.location);
              if (headers['cache-control']) {
                response.setHeader('Cache-Control', headers['cache-control']);
              }
              response.end();
            }
            done();
            return;
          }

          if (response.writableEnded || response.destroyed) {
            upstreamRes.resume();
            done();
            return;
          }

          response.statusCode = status;
          applySecurityHeaders(response);

          const resCt = headers['content-type'];
          if (resCt) {
            const cleanCt = String(resCt).toLowerCase().trim();
            if (cleanCt === 'video/x-matroska' || cleanCt === 'video/mkv') {
              response.setHeader('Content-Type', 'video/webm');
            } else {
              response.setHeader('Content-Type', resCt);
            }
          }

          for (const [src, dst] of FORWARD_RESPONSE_HEADERS) {
            const v = headers[src];
            if (v !== undefined) response.setHeader(dst, v);
          }

          if (
            proxyPath === 'sharing/image' &&
            method === 'GET' &&
            status === 200 &&
            resCt === 'image/jpeg' &&
            headers['set-cookie'] === undefined &&
            request.headers.cookie === undefined &&
            request.headers.authorization === undefined &&
            forwardHeaders.authorization === undefined &&
            forwardHeaders['x-api-key'] === undefined &&
            searchParams.getAll('path').length === 1 &&
            searchParams.getAll('v').length <= 1 &&
            [...searchParams.keys()].every((key) => key === 'path' || key === 'v') &&
            /^\/(?:title|games)\/[1-9]\d{0,9}\/?$/.test(searchParams.get('path') ?? '')
          ) {
            response.setHeader('Cloudflare-CDN-Cache-Control', 'public, s-maxage=86400');
          }

          if (method === 'HEAD' || status === 204 || status === 304) {
            upstreamRes.resume();
            response.end();
            done();
            return;
          }

          const onData = (chunk) => {
            if (response.writableEnded || response.destroyed) {
              upstreamRes.destroy();
              return;
            }
            const ok = response.write(chunk);
            if (ok === false && typeof response.once === 'function') {
              upstreamRes.pause();
              response.once('drain', () => {
                if (!upstreamRes.destroyed) upstreamRes.resume();
              });
            }
          };
          const onEnd = () => {
            if (!response.writableEnded && !response.destroyed) {
              response.end();
            }
            done();
          };
          const onErr = () => {
            if (!response.writableEnded && !response.destroyed) {
              if (!response.headersSent) {
                writeStatus(response, 502);
              } else {
                response.end();
              }
            }
            done();
          };
          upstreamRes.on('data', onData);
          upstreamRes.on('end', onEnd);
          upstreamRes.on('error', onErr);
        },
      );

      const onClientClose = () => {
        if (response.writableFinished || settled) return;
        clientAborted = true;
        upstreamReq.destroy();
        if (!response.headersSent && !response.writableEnded) {
          writeStatus(response, 499);
        }
        done();
      };

      const cleanupCancel = () => {
        if (forwardCancellation && typeof request.off === 'function') {
          request.off('aborted', onClientClose);
          request.off('close', onClientClose);
        }
      };

      if (forwardCancellation && typeof request.on === 'function') {
        request.on('aborted', onClientClose);
        request.on('close', onClientClose);
      }

      upstreamReq.on('error', (err) => {
        if (forwardCancellation && clientAborted) {
          if (!response.headersSent && !response.writableEnded) {
            writeStatus(response, 499);
          }
          done();
          return;
        }
        stats.errors += 1;
        console.error(`Proxy request to /${proxyPath} failed (${err instanceof Error ? err.name : 'unknown error'})`);
        if (!response.headersSent && !response.writableEnded) {
          writeStatus(response, 502);
        }
        done();
      });

      if (bufferedBody !== null) {
        upstreamReq.end(bufferedBody);
      } else if (hasBody) {
        request.pipe(upstreamReq);
      } else {
        upstreamReq.end();
      }
    });
  }

  async function handle(request, response, astroFallback) {
    if (!enabled) {
      stats.fallbacks += 1;
      return astroFallback(request, response);
    }

    const rawUrl = request.url || '/';
    const qIndex = rawUrl.indexOf('?');
    const rawPath = qIndex === -1 ? rawUrl : rawUrl.slice(0, qIndex);
    const rawSearch = qIndex === -1 ? '' : rawUrl.slice(qIndex);
    const method = (request.method || 'GET').toUpperCase();

    if (
      !rawPath.startsWith('/api/proxy/') ||
      !ALLOWED_METHODS.has(method) ||
      rawPath.includes('..') ||
      rawPath.includes('\\') ||
      rawPath.includes('\0') ||
      /%2e/i.test(rawPath)
    ) {
      stats.fallbacks += 1;
      return astroFallback(request, response);
    }

    const proxyPath = rawPath.slice('/api/proxy/'.length);
    if (!proxyPath) {
      stats.fallbacks += 1;
      return astroFallback(request, response);
    }

    let searchParams;
    try {
      searchParams = new URL(rawUrl, 'http://localhost').searchParams;
    } catch {
      writeStatus(response, 400);
      return;
    }

    const token = extractCookie(request.headers.cookie, tokenCookie);
    const hasApiKey =
      request.headers['x-api-key'] !== undefined || searchParams.has('api_key');
    const hasProxyBearer = /^Bearer\s+\S+$/i.test(String(request.headers.authorization || ''));

    if (requiresSameOrigin(method, rawPath, Boolean(token), hasProxyBearer)) {
      if (!isSameOrigin(request.headers, serverUrl, additionalPublicOrigins)) {
        writeStatus(response, 403, 'Cross-site form submissions are forbidden', 'text/plain; charset=utf-8');
        return;
      }
    }

    const directlyAllowed =
      Boolean(token) || hasApiKey || hasProxyBearer || isPublicApiPrefix(rawPath);

    if (!directlyAllowed) {
      if (!isAnonymousGatedApiRoute(method, rawPath)) {
        stats.fallbacks += 1;
        return astroFallback(request, response);
      }
      const allowed = await fetchPublicAccessEnabled();
      if (!allowed) {
        stats.fallbacks += 1;
        return astroFallback(request, response);
      }
    }

    stats.fastPathed += 1;
    return forwardToBackend(request, response, {
      method,
      proxyPath,
      rawSearch,
      searchParams,
      token,
    });
  }

  return {
    handle,
    close() {
      agent.destroy();
    },
    clearPublicAccessCache() {
      publicAccessCache = null;
    },
    stats() {
      return { ...stats };
    },
  };
}

import { createHash } from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import zlib from 'node:zlib';
import { createApiProxyFastPath } from './api-proxy-fastpath.mjs';
import { createSsrMicroCache } from './ssr-microcache.mjs';

process.env.ASTRO_NODE_AUTOSTART = 'disabled';
const { handler } = await import('../dist/server/entry.mjs');
const host = process.env.HOST || '127.0.0.1';
const port = Number(process.env.PORT || 7330);
const allowEdgeCdn = !process.env.PREVIEW_SLOT;
const slotHeader = process.env.ANYLIST_SLOT || '';
const versionHeader = process.env.APP_VERSION || '';
const ssrCacheEnabled = !/^(?:0|false|off|no)$/i.test(process.env.ANYLIST_SSR_CACHE_ENABLED ?? '1');
const apiProxyFastPathEnabled = !/^(?:0|false|off|no)$/i.test(process.env.ANYLIST_API_PROXY_FASTPATH ?? '1');
const apiProxyFastPath = createApiProxyFastPath({
  enabled: apiProxyFastPathEnabled,
  backendPort: Number(process.env.BACKEND_PORT || 7331),
});
const requestHandler = (req, res) => apiProxyFastPath.handle(req, res, handler);
const ssrMicroCache = createSsrMicroCache({
  enabled: ssrCacheEnabled,
  ttlMs: Number(process.env.ANYLIST_SSR_CACHE_TTL_MS || 30_000),
  swrMs: Number(process.env.ANYLIST_SSR_CACHE_SWR_MS || 60_000),
  maxBytes: Number(process.env.ANYLIST_SSR_CACHE_MAX_BYTES || 32 * 1024 * 1024),
  maxEntries: Number(process.env.ANYLIST_SSR_CACHE_MAX_ENTRIES || 512),
  allowEdgeCdn,
});

const MIME_TYPES = new Map([
  ['.js', 'text/javascript; charset=utf-8'],
  ['.mjs', 'text/javascript; charset=utf-8'],
  ['.css', 'text/css; charset=utf-8'],
  ['.html', 'text/html; charset=utf-8'],
  ['.json', 'application/json; charset=utf-8'],
  ['.webmanifest', 'application/manifest+json; charset=utf-8'],
  ['.svg', 'image/svg+xml'],
  ['.png', 'image/png'],
  ['.jpg', 'image/jpeg'],
  ['.jpeg', 'image/jpeg'],
  ['.webp', 'image/webp'],
  ['.avif', 'image/avif'],
  ['.ico', 'image/x-icon'],
  ['.woff2', 'font/woff2'],
  ['.woff', 'font/woff'],
  ['.ttf', 'font/ttf'],
  ['.txt', 'text/plain; charset=utf-8'],
  ['.xml', 'application/xml; charset=utf-8'],
  ['.map', 'application/json; charset=utf-8'],
]);

function cacheHeadersFor(pathname) {
  const scope = allowEdgeCdn ? 'public' : 'private';
  if (pathname.startsWith('/_astro/')) {
    return {
      cacheControl: `${scope}, max-age=31536000, immutable`,
      cdnCacheControl: allowEdgeCdn ? 'public, max-age=31536000, immutable' : '',
    };
  }
  if (/^\/(fonts|font)\//.test(pathname) || /\/(favicon|apple-touch-icon|icon-)/.test(pathname)) {
    return {
      cacheControl: allowEdgeCdn ? 'public, max-age=604800, s-maxage=2592000' : 'private, max-age=604800',
      cdnCacheControl: allowEdgeCdn ? 'public, max-age=2592000' : '',
    };
  }
  if (pathname.endsWith('.webmanifest')) {
    return {
      cacheControl: allowEdgeCdn ? 'public, max-age=3600, s-maxage=86400' : 'private, max-age=3600',
      cdnCacheControl: allowEdgeCdn ? 'public, max-age=86400' : '',
    };
  }
  if (pathname === '/sw.js') {
    return {
      cacheControl: `${scope}, max-age=0, must-revalidate`,
      cdnCacheControl: allowEdgeCdn ? 'no-store' : '',
    };
  }
  return {
    cacheControl: `${scope}, max-age=3600`,
    cdnCacheControl: '',
  };
}

const COMPRESSIBLE_EXTS = new Set([
  '.js', '.mjs', '.css', '.html', '.json', '.webmanifest', '.svg', '.txt', '.xml',
]);
const MIN_COMPRESS_BYTES = 1024;

// Pre-index dist/client in RAM once at startup (including pre-compressed .br
// and .gz variants for text assets) so static assets are served in O(1)
// without per-request fs.stat or runtime compression CPU.
const clientDir = fileURLToPath(new URL('../dist/client', import.meta.url));
const staticAssets = new Map();
function indexStaticAssets(dir, prefix = '') {
  if (!fs.existsSync(dir)) return;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    const urlPath = `${prefix}/${entry.name}`;
    if (entry.isDirectory()) {
      indexStaticAssets(full, urlPath);
    } else if (entry.isFile()) {
      const buf = fs.readFileSync(full);
      const ext = path.extname(entry.name).toLowerCase();
      const baseHash = createHash('sha1').update(buf).digest('base64url').slice(0, 16);
      const etag = `"${baseHash}"`;
      const { cacheControl, cdnCacheControl } = cacheHeadersFor(urlPath);
      let brBuf = null;
      let gzBuf = null;
      if (COMPRESSIBLE_EXTS.has(ext) && buf.byteLength >= MIN_COMPRESS_BYTES) {
        const br = zlib.brotliCompressSync(buf, {
          params: {
            [zlib.constants.BROTLI_PARAM_QUALITY]: 6,
            [zlib.constants.BROTLI_PARAM_MODE]: zlib.constants.BROTLI_MODE_TEXT,
          },
        });
        if (br.byteLength < buf.byteLength) brBuf = br;
        const gz = zlib.gzipSync(buf, { level: 6 });
        if (gz.byteLength < buf.byteLength) gzBuf = gz;
      }
      staticAssets.set(urlPath, {
        buf,
        length: String(buf.byteLength),
        brBuf,
        brLength: brBuf ? String(brBuf.byteLength) : null,
        brEtag: brBuf ? `"${baseHash}-br"` : null,
        gzBuf,
        gzLength: gzBuf ? String(gzBuf.byteLength) : null,
        gzEtag: gzBuf ? `"${baseHash}-gz"` : null,
        compressible: Boolean(brBuf || gzBuf),
        contentType: MIME_TYPES.get(ext) || 'application/octet-stream',
        etag,
        cacheControl,
        cdnCacheControl,
      });
    }
  }
}
indexStaticAssets(clientDir);

function pickStaticVariant(asset, acceptEncoding) {
  const ae = String(acceptEncoding || '').toLowerCase();
  if (asset.brBuf && /\bbr\b/.test(ae)) {
    return { buf: asset.brBuf, length: asset.brLength, etag: asset.brEtag, encoding: 'br' };
  }
  if (asset.gzBuf && /\bgzip\b/.test(ae)) {
    return { buf: asset.gzBuf, length: asset.gzLength, etag: asset.gzEtag, encoding: 'gzip' };
  }
  return { buf: asset.buf, length: asset.length, etag: asset.etag, encoding: null };
}

const server = http.createServer((request, response) => {
  if (slotHeader) {
    response.setHeader('X-AnyList-Slot', slotHeader);
    if (versionHeader) response.setHeader('X-AnyList-Version', versionHeader);
  }
  // Compression is handled by the edge proxy. Keeping it out of this Node
  // process avoids a second gzip pass and leaves CPU for SSR work.
  const rawUrl = request.url || '/';
  const qIndex = rawUrl.indexOf('?');
  const rawPath = qIndex === -1 ? rawUrl : rawUrl.slice(0, qIndex);
  const method = request.method || 'GET';

  if (method === 'GET' || method === 'HEAD') {
    let asset = staticAssets.get(rawPath);
    if (!asset && rawPath.includes('%')) {
      try {
        asset = staticAssets.get(decodeURIComponent(rawPath));
      } catch {
        // Malformed URI sequence; let Astro handle it.
      }
    }
    if (asset) {
      const variant = pickStaticVariant(asset, request.headers['accept-encoding']);
      response.setHeader('Cache-Control', asset.cacheControl);
      if (asset.cdnCacheControl) response.setHeader('Cloudflare-CDN-Cache-Control', asset.cdnCacheControl);
      if (asset.compressible) response.setHeader('Vary', 'Accept-Encoding');
      response.setHeader('ETag', variant.etag);
      response.setHeader('X-Content-Type-Options', 'nosniff');
      const inm = request.headers['if-none-match'];
      if (inm && (inm === variant.etag || inm === `W/${variant.etag}` || inm.includes(variant.etag))) {
        response.statusCode = 304;
        response.end();
        return;
      }
      response.statusCode = 200;
      response.setHeader('Content-Type', asset.contentType);
      if (variant.encoding) response.setHeader('Content-Encoding', variant.encoding);
      response.setHeader('Content-Length', variant.length);
      response.end(method === 'HEAD' ? undefined : variant.buf);
      return;
    }
  }

  void ssrMicroCache.handle(request, response, requestHandler, rawPath, rawUrl);
});
server.keepAliveTimeout = 65_000;
server.headersTimeout = 66_000;

let shuttingDown = false;
const shutdown = (signal) => {
  if (shuttingDown) return;
  shuttingDown = true;
  console.log(`AnyList frontend received ${signal}, shutting down`);
  apiProxyFastPath.close();
  server.close(() => process.exit(0));
  server.closeIdleConnections?.();
  setTimeout(() => process.exit(0), 2000).unref();
};
process.once('SIGTERM', () => shutdown('SIGTERM'));
process.once('SIGINT', () => shutdown('SIGINT'));
server.listen(port, host, () => console.log(`AnyList frontend listening on ${host}:${port} (${staticAssets.size} static assets indexed in RAM, ssr_microcache=${ssrCacheEnabled ? 'on' : 'off'}, api_proxy_fastpath=${apiProxyFastPathEnabled ? 'on' : 'off'})`));

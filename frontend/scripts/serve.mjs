import http from 'node:http';
import { URL } from 'node:url';

process.env.ASTRO_NODE_AUTOSTART = 'disabled';
const {handler} = await import('../dist/server/entry.mjs');
const host = process.env.HOST || '127.0.0.1';
const port = Number(process.env.PORT || 7330);
const allowEdgeCdn = !process.env.PREVIEW_SLOT;

const server = http.createServer((request, response) => {
  if (process.env.ANYLIST_SLOT) {
    response.setHeader('X-AnyList-Slot', process.env.ANYLIST_SLOT);
    if (process.env.APP_VERSION) response.setHeader('X-AnyList-Version', process.env.APP_VERSION);
  }
  // Compression is handled by the edge proxy. Keeping it out of this Node
  // process avoids a second gzip pass and leaves CPU for SSR work.
  const pathname = new URL(request.url || '/', `http://${request.headers.host || 'localhost'}`).pathname;
  if (pathname.startsWith('/_astro/')) {
    response.setHeader('Cache-Control', 'public, max-age=31536000, immutable');
    if (allowEdgeCdn) response.setHeader('Cloudflare-CDN-Cache-Control', 'public, max-age=31536000, immutable');
  } else if (/^\/(fonts|font)\//.test(pathname) || /\/(favicon|apple-touch-icon|icon-)/.test(pathname)) {
    response.setHeader('Cache-Control', 'public, max-age=604800, s-maxage=2592000');
    if (allowEdgeCdn) response.setHeader('Cloudflare-CDN-Cache-Control', 'public, max-age=2592000');
  } else if (pathname.endsWith('.webmanifest')) {
    response.setHeader('Cache-Control', 'public, max-age=3600, s-maxage=86400');
    if (allowEdgeCdn) response.setHeader('Cloudflare-CDN-Cache-Control', 'public, max-age=86400');
  } else if (pathname === '/sw.js') {
    response.setHeader('Cache-Control', 'public, max-age=0, must-revalidate');
    if (allowEdgeCdn) response.setHeader('Cloudflare-CDN-Cache-Control', 'no-store');
  }
  handler(request, response);
});
let shuttingDown = false;
const shutdown = (signal) => {
  if (shuttingDown) return;
  shuttingDown = true;
  console.log(`AnyList frontend received ${signal}, shutting down`);
  server.close(() => process.exit(0));
  server.closeIdleConnections?.();
  setTimeout(() => process.exit(0), 2000).unref();
};
process.once('SIGTERM', () => shutdown('SIGTERM'));
process.once('SIGINT', () => shutdown('SIGINT'));
server.listen(port, host, () => console.log(`AnyList frontend listening on ${host}:${port}`));

// AnyList service worker
// Strategy:
//   - Static assets (JS/CSS/fonts/icons): CacheFirst, since hashed assets are immutable
//   - TMDB / Proxy images (posters, backdrops, rating posters): bypass service worker (native HTTP cache)
//   - /api/proxy/*: NetworkOnly — library data must always be fresh
//   - Navigation (HTML pages): NetworkFirst, offline fallback if all fail

const SHELL_CACHE  = 'media-tracker-shell-v5';

// ── Install ───────────────────────────────────────────────────────────────────
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then(c => c.add('/offline.html'))
  );
  self.skipWaiting();
});

// ── Activate — prune old caches & enable navigation preload ──────────────────
self.addEventListener('activate', (event) => {
  const keep = [SHELL_CACHE];
  event.waitUntil(
    Promise.all([
      caches.keys().then(keys =>
        Promise.all(keys.filter(k => !keep.includes(k)).map(k => caches.delete(k)))
      ),
      self.registration.navigationPreload ? self.registration.navigationPreload.enable().catch(() => {}) : Promise.resolve(),
    ]).then(() => self.clients.claim())
  );
});

// ── Fetch ─────────────────────────────────────────────────────────────────────
self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);

  // Content scripts can cause extension-origin requests to appear in the
  // controlled page's fetch stream. Service worker Cache APIs only accept
  // HTTP(S) requests, so leave other schemes entirely to the browser.
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return;

  // Only handle GET — leave POST/PATCH/DELETE to the network
  if (request.method !== 'GET') return;

  // Vite development modules carry optimizer version hashes. Never cache
  // them across a rebuild or serve a stale module as an offline fallback.
  if (url.pathname.startsWith('/node_modules/.vite/') || url.pathname.startsWith('/@vite/') || url.pathname.startsWith('/@id/') || url.pathname.startsWith('/src/')) return;

  // The worker script itself must revalidate so a deployment can activate a
  // new cache strategy. It is intentionally excluded from the static cache.
  if (url.pathname === '/sw.js') return;

  // Poster/backdrop images (incl. the RPDB rating-poster proxy) use native
  // HTTP caching, not the app-shell cache.
  if ((request.destination === 'image' && url.origin !== self.location.origin) || url.hostname === 'image.tmdb.org' || url.hostname === 'artworks.thetvdb.com' || url.pathname.startsWith('/api/proxy/media/image/') || url.pathname.startsWith('/api/proxy/media/rating-poster/')) {
    return; // fall through to browser default (native network/disk cache)
  }

  // API calls: always network, never cache
  if (url.pathname.startsWith('/api/')) {
    return; // fall through to browser default (network)
  }

  // Web manifest: serve from cache first without blocking SPA swaps on a network round-trip.
  if (url.pathname.endsWith('.webmanifest')) {
    event.respondWith(cacheFirstStatic(request, SHELL_CACHE, event));
    return;
  }

  // Hashed build assets are served with immutable 1-year HTTP caching. Let
  // the browser's native HTTP/memory cache handle them directly without
  // service worker IPC overhead or duplicate Cache Storage writes.
  if (url.pathname.startsWith('/_astro/')) {
    return;
  }

  // Static fonts and icons: cache-first in the shell cache.
  if (isStaticAsset(url.pathname)) {
    event.respondWith(cacheFirstStatic(request, SHELL_CACHE, event));
    return;
  }

  // Navigation (HTML pages): network-first with navigation preload, offline fallback
  if (request.mode === 'navigate') {
    event.respondWith(networkFirstWithOffline(event));
    return;
  }
});

// ── Completion rating notifications ──────────────────────────────────────────
self.addEventListener('push', (event) => {
  let payload = {};
  try { payload = event.data?.json() ?? {}; } catch { payload = { body: event.data?.text() }; }
  const title = payload.title || 'AnyList';
  event.waitUntil(self.registration.showNotification(title, {
    body: payload.body || `${title} completed. Rate now!`,
    icon: payload.icon || '/web-app-manifest-192x192.png',
    badge: payload.badge || '/favicon-96x96.png',
    image: payload.image || undefined,
    tag: payload.tag || 'media-tracker-rating',
    renotify: true,
    data: { url: payload.url || '/recent-events' },
    actions: [{ action: 'rate', title: 'Rate now' }],
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  let target = `${self.location.origin}/recent-events`;
  try {
    const candidate = new URL(event.notification.data?.url || '/recent-events', self.location.origin);
    if (candidate.origin === self.location.origin) target = candidate.href;
  } catch {
    // Keep the safe same-origin fallback for malformed notification data.
  }
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of windows) {
      if ('navigate' in client) await client.navigate(target);
      return client.focus();
    }
    return self.clients.openWindow(target);
  })());
});

// ── Strategies ────────────────────────────────────────────────────────────────

async function cacheFirstStatic(request, cacheName, event) {
  const cached = await caches.match(request);
  if (cached) return cached;
  try {
    const response = await fetch(request);
    if (response.ok) {
      // Do not make cache storage part of the response critical path.
      event.waitUntil(eventCachePut(request, response.clone(), cacheName));
    }
    return response;
  } catch {
    return Response.error();
  }
}

function eventCachePut(request, response, cacheName) {
  return caches.open(cacheName).then(cache => cache.put(request, response)).catch(() => {});
}

async function networkFirstWithOffline(event) {
  try {
    const preloaded = await event.preloadResponse;
    if (preloaded) return preloaded;
    const response = await fetch(event.request);
    return response;
  } catch {
    const cached = await caches.match(event.request);
    if (cached) return cached;
    return caches.match('/offline.html');
  }
}

function isStaticAsset(pathname) {
  return /\.(js|css|woff2?|ico|png|svg|webp|jpg|jpeg|webmanifest)$/.test(pathname);
}

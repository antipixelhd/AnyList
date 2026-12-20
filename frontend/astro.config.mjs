// @ts-check
import { defineConfig } from 'astro/config';

import tailwindcss from '@tailwindcss/vite';

import node from '@astrojs/node';
import { randomUUID } from 'node:crypto';

// Shared by all documents produced by this build or development server.
const frontendBuild = randomUUID();

const previewHostname = process.env.PREVIEW_HOSTNAME;
const cloudHostname = process.env.CLOUD_PREVIEW_HOSTNAME;
if (cloudHostname && !/^[a-z0-9][a-z0-9.-]*$/i.test(cloudHostname)) {
  throw new Error('CLOUD_PREVIEW_HOSTNAME must be a hostname without scheme or port');
}
if (previewHostname && !/^[a-z0-9][a-z0-9.-]*$/i.test(previewHostname)) {
  throw new Error('PREVIEW_HOSTNAME must be a hostname without scheme or port');
}
const allowedHosts = ['abstract-dev.bellamylab.com', 'scrob-dev.bellamylab.com',
  ...(cloudHostname ? [cloudHostname] : []),
  ...(previewHostname ? [previewHostname] : [])];
const previewUrl = previewHostname ? new URL(process.env.SERVER_URL || '') : undefined;

/** @param {string} id */
const sourceId = (id) => id.replaceAll('\\', '/');
/** @param {string} id @param {RegExp} pattern */
const sourceFile = (id, pattern) => pattern.test(sourceId(id));
/** @param {string} id */
const isTrackingEditorSource = (id) => sourceFile(id, /\/src\/(?:lib\/tracking-editor-runtime|lib\/(?:calendar-date-input|series-editor|scoreStepper|game-editor|game-category-store|season-editor-artwork)|components\/(?:CalendarDateInput|SeriesEditorPanel|NumberStepper|EditorSelect))\b/);
/** @param {string} id */
const isQuickSearchSource = (id) => sourceFile(id, /\/src\/lib\/(?:quick-search(?!-bootstrap)|quick-search-data|quick-search-layout|quick-search-shortcut|game-discovery)\b/);
/** @param {string} id */
const isBrowseSource = (id) => sourceFile(id, /\/src\/lib\/(?:browse|browse-[^/]+|search-fallback|viewer-membership)\b/);
/** @param {string} id */
const isGameBrowseSource = (id) => sourceFile(id, /\/src\/lib\/(?:game-browse|game-browse-[^/]+|game-list[^/]*)\b/);
/** @param {string} id */
const isDetailSource = (id) => sourceFile(id, /\/src\/lib\/(?:media-detail|detail-[^/]+|media-detail-[^/]+)\b/);
/** @param {string} id */
const isProfileSource = (id) => sourceFile(id, /\/src\/lib\/(?:profile|virtual-profile-list|screen-list[^/]*|list-cover-preview|list-.*)\b/);
/** @param {string} id */
const isStatsSource = (id) => sourceFile(id, /\/src\/lib\/(?:stats|chart|statistics)[^/]*\b/) || sourceId(id).includes('/node_modules/chart.js/');
/** @param {string} id */
const isConnectionsSource = (id) => sourceFile(id, /\/src\/lib\/(?:streaming-remap-search|netflix|connection)[^/]*\b/);
const shellComponentPattern = /\/src\/components\/(?:AppBar|NavigationRuntime|QuickRating|QuickSearch|TrackingEditor|GameCategoryRuntime|PwaRuntime|MotionRuntime|StyledSelectRuntime|ProfileThemeRuntime|ToastRuntime|DateTimeRuntime|ActivityRuntime|BrowseRegionRuntime|MobileNavigation)\.astro/;
const shellLibraryPattern = /\/src\/lib\/(?:action-failure|activity-rating|appbar-appearance|browse-navigation|browse-tabs|contributor-banner|contributor-panel|date-time(?:-dom)?|detail-loading|detail-resolution|dialog-back|dropdown-position|editor-store|entry-confirmation|frontend-build|game-banner-visit|game-category-store|game-intent|game-public-routes|handled-failures|instant-page-transitions|list-categories|loading-reveal|media-domains|mobile-navigation|mutation-fetch|navigation-games-access|notification-store|page-scroll-position|password-toggle|predictive-loading|press-feedback|profile-panel|profile-session-cache|responsive-artwork|return-view-cache|roving-options|state-feedback|store-country|streaming-region|toasts|tracker|ui-motion|viewer-media-preferences|viewer-notifications|viewer-profile-preferences)\b/;
/** @param {string} id */
const isShellSource = (id) => shellComponentPattern.test(sourceId(id)) || shellLibraryPattern.test(sourceId(id));

/** @param {string} id @returns {string | undefined} */
const chunkForId = (id) => {
  const normalized = sourceId(id);
  if (isTrackingEditorSource(normalized)) return 'tracking-editor-runtime';
  if (isQuickSearchSource(normalized)) return 'quick-search-runtime';
  if (isGameBrowseSource(normalized)) return 'game-browse-runtime';
  if (isBrowseSource(normalized)) return 'browse-runtime';
  if (isDetailSource(normalized)) return 'media-detail-runtime';
  if (isProfileSource(normalized)) return 'profile-runtime';
  if (isStatsSource(normalized)) return 'stats-runtime';
  if (isConnectionsSource(normalized)) return 'connections-runtime';
  if (isShellSource(normalized)) return 'shell-runtime';
  return undefined;
};

// Astro uses separate named environments. The browser-only policy is applied
// to `client`, leaving the SSR and Astro environments on their defaults.
// https://astro.build/config
export default defineConfig({
  output: 'server',
  compressHTML: true,
  devToolbar: {enabled: false},
  // NavigationRuntime owns bounded, viewer-scoped prediction and demand reuse.
  prefetch: {prefetchAll: false},

  security: {
    // middleware.ts checks browser writes while preserving external API clients.
    checkOrigin: false,
  },

  server: {
    port: 7330,
    allowedHosts,
  },

  vite: {
    define: { 'import.meta.env.ANYLIST_FRONTEND_BUILD': JSON.stringify(frontendBuild) },
    plugins: [tailwindcss()],
    // Astro uses the named client environment for browser scripts.
    environments: {
      client: {
        build: {
          rolldownOptions: {
            output: {manualChunks: chunkForId},
          },
        },
      },
    },
    // Astro routes and islands are loaded on demand. Bundle their client
    // dependencies at startup so visiting a new page does not invalidate
    // optimized URLs already referenced by an open page.
    optimizeDeps: {
      include: ['qrcode', 'chart.js/auto'],
    },
    server: {
      allowedHosts,
      ...(process.env.ANYLIST_CLOUD_RUNTIME === '1' ? { strictPort: true } : {}),
      // Serve binds the same port on the Tailscale interface. Vite otherwise
      // probes the wildcard address and silently moves to another port.
      ...(previewHostname ? { host: '127.0.0.1', strictPort: true } : {}),
      ...(previewHostname ? { hmr: { protocol: 'wss', host: previewHostname,
        clientPort: Number(previewUrl?.port || 443) } } : {}),
    }
  },

  adapter: node({
    mode: 'standalone'
  })
});

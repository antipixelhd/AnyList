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
const shellComponentPattern = /\/src\/components\/(?:AppBar|NavigationRuntime|QuickRating|QuickSearch|TrackingEditor|GameCategoryRuntime|PwaRuntime|MotionRuntime|StyledSelectRuntime|ProfileThemeRuntime|ToastRuntime|DateTimeRuntime|ActivityRuntime|BrowseRegionRuntime|MobileNavigation)\.astro/;
const shellLibraryPattern = /\/src\/lib\/(?:action-failure|activity-rating|appbar-appearance|browse-cache|browse-navigation|browse-tabs|contributor-banner|contributor-panel|date-region|date-time(?:-dom)?|decoded-artwork|detail-artwork|detail-loading|detail-resolution|dialog-back|dropdown-arrow-motion|dropdown-position|editor-store|entry-confirmation|frontend-build|game-banner-visit|game-category-store|game-discovery|game-hero-choice|game-intent|game-public-routes|handled-failures|instant-page-transitions|list-categories|loading-reveal|media-domains|mobile-navigation|mutation-fetch|navigation-games-access|notification-store|page-scroll-position|password-toggle|predictive-loading|press-feedback|profile-image-sync|profile-panel|profile-session-cache|quick-search-bootstrap|responsive-artwork|return-view-cache|roving-options|scroll-motion|state-feedback|statistics-refresh-request|store-country|streaming-region|title-discovery|toast-store|toasts|tracker|tracking-editor-bootstrap|tracking-statuses|ui-motion|viewer-media-preferences|viewer-notifications|viewer-profile-preferences|visible-refresh)\b/;
/** @param {string} id */
const isShellSource = (id) => shellComponentPattern.test(sourceId(id)) || shellLibraryPattern.test(sourceId(id));

// Isolate the shared layout shell and Chart.js into explicit chunks while
// letting Rolldown automatically code-split route entries and dynamic imports
// without cross-route coupling.
const clientCodeSplitting = {
  groups: [
    { name: 'shell-runtime', test: isShellSource, priority: 100 },
    { name: 'chartjs', test: /node_modules[\\/]chart\.js/, priority: 50 },
  ],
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
            output: {codeSplitting: clientCodeSplitting},
          },
        },
      },
    },
    // Astro routes and islands are loaded on demand. Bundle their client
    // dependencies at startup so visiting a new page does not invalidate
    // optimized URLs already referenced by an open page.
    optimizeDeps: {
      include: ['qrcode', 'chart.js'],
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
    mode: 'middleware'
  })
});

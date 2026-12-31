/// <reference path="../.astro/types.d.ts" />
/// <reference types="astro/client" />

declare namespace App {
  interface Locals {
    profilePanel?: boolean;
    hasIconSprite?: boolean;
    user: import('./lib/api').UserProfile | null;
    token: string | undefined;
    settings?: import('./lib/api').PageDisplaySettings;
    hasRpdbKey?: boolean;
    pageContext?: import('./lib/api').PageContext;
    notifications?: Promise<import('./lib/notification-store').NotificationSnapshot|null>;
    mediaPreferences?: Promise<import('./lib/media-domains').MediaDomains>;
    profilePreferences?: Promise<import('./lib/api').UserPreferences|null>;
    streamingLibraryAvailability?: Promise<boolean>;
    publicAccessStatus?: Promise<{ enable_logged_out_navigation: boolean }>;
  }
}

interface Window {
  __applyResponsiveArtwork?: typeof import('./lib/responsive-artwork').applyResponsiveArtwork;
  showConfirm: (title: string, body: string) => Promise<boolean>;
  __HAS_RPDB__: boolean;
  ratingPosterUrl: typeof import('./lib/posters').ratingPosterUrl;
}

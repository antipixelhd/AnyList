import { sessionCookieName } from "./lib/session-cookies";
import { displayPreferenceCookies } from "./lib/display-preferences";
import { defineMiddleware } from "astro:middleware";
import { api } from "./lib/api";
import { isSameOrigin, requiresSameOrigin } from "./lib/request-security";
import { isAuthRejectedError, transientUnavailableResponse } from "./lib/transient-unavailable";
import { crawlerShareResponse, shareLoginPath } from "./lib/share-preview";
import { legalConfig } from './lib/legal';
import { publicLegalPage } from './lib/legal-routes';
import {anonymousGameDiscoveryRoute,approvedGamesPage,publicGameDetailsPage} from './lib/game-public-routes';
import {viewerMediaPreferences} from './lib/viewer-media-preferences';
import {viewerProfilePreferences} from './lib/viewer-profile-preferences';
import {viewerNotifications} from './lib/viewer-notifications';
import {needsPageContext,resolveViewerContext} from './lib/viewer-context';
import {profilePanelRequest,profilePanelHeader,profilePagePath} from './lib/profile-panel-request';
import {DEVICE_COUNTRY_COOKIE} from './lib/store-country';
import {streamingCountry} from './lib/streaming-region';

const PUBLIC_ROUTES = ["/login", "/register", "/logout", "/oidc-callback", "/oidc-start", "/link", "/site.webmanifest", "/favicon-96x96.png", "/apple-touch-icon.png", "/sw.js", "/offline.html"];
// /api/proxy/auth/device/code and /device/token are the RFC 8628 endpoints a
// third-party client hits with no Scrob session at all (#331) — the backend
// leaves them unauthenticated by design, so the cookie gate must let them
// through. Approve/pending/grants are NOT listed: those require a real login.
const PUBLIC_PREFIXES = ["/api/proxy/sharing/", "/auth/activate/", "/forgot-password", "/reset-password/", "/confirm-email-change/", "/api/proxy/webhooks/", "/api/proxy/auth/has-users", "/api/proxy/auth/bootstrap-restore", "/api/proxy/auth/device/code", "/api/proxy/auth/device/token", "/api/proxy/media/stream/", "/api/proxy/radarr-compat/", "/api/proxy/sonarr-compat/"];
// Matches /profile/{id} (someone else's public profile page) but not the bare
// /profile page (the logged-in user's own profile management), which must stay gated.
const PUBLIC_PROFILE_PAGE_RE = /^(?:\/profile\/\d+|\/user\/[^/]+(?:\/(?:movies|series|list|social|stats))?|\/title\/\d+|\/actors\/(?:catalogue|tmdb)(?:%3[Aa]|:)\d+|\/browse|\/home|\/api\/proxy\/tracking\/(?:catalog(?:\/(?:movie|series)\/[1-9][0-9]*\/preview)?|browse(?:\/facets|\/tags|\/sections)?|people\/[^/]+|title\/\d+(?:\/(?:background|artwork-preview))?|profile\/[^/]+\/(?:(?:movie|series|all)(?:\/(?:list|index|rows))?|stats\/(?:overview|summary))))\/?$/;
// Old numeric Stats bookmarks redirect to the username-based profile Stats
// route after the same public-profile permission check as /profile/{id}.
const PUBLIC_LEGACY_STATS_PAGE_RE = /^\/stats\/\d+\/?$/;
const PUBLIC_CONTRIBUTOR_BROWSE_RE = /^\/browse\/(?:staff|studios)\/?$/;
// The profile page's <img> tag hits this proxy path directly. It has no file
// extension, so it doesn't fall under isStaticAsset below like TMDB poster
// URLs do, and needs the same admin-gated anonymous allowance as the page itself.
const PUBLIC_AVATAR_PROXY_RE = /^\/api\/proxy\/profile\/(?:avatar|background)\/\d+$/;
const PUBLIC_PROFILE_SOCIAL_RE = /^\/api\/proxy\/tracking\/people\/[^/]+\/social\/?$/;
const PUBLIC_PROFILE_SEASONS_RE = /^\/api\/proxy\/tracking\/profile\/[^/]+\/series\/[1-9]\d*\/seasons\/?$/;
const PUBLIC_TITLE_SEASONS_RE = /^\/(?:title\/[1-9]\d*\/seasons|api\/proxy\/tracking\/title\/[1-9]\d*\/episode-images)\/?$/;
// Matches /list/{id} (someone else's public/friends-only list page). The list
// itself still enforces its own privacy_level server-side; this only decides
// whether a logged-out visitor gets past the gate at all.
const PUBLIC_LIST_PAGE_RE = /^\/list\/\d+\/?$/;
// The profile page's "See All" links for Top Rated Movies/Shows and Recently
// Watched Movies/Shows - same privacy model as PUBLIC_PROFILE_PAGE_RE above
// (the endpoint re-checks privacy itself).
const PUBLIC_TOP_RATED_PAGE_RE = /^\/top-rated-(?:movies|shows)\/\d+\/?$/;
const PUBLIC_RECENTLY_WATCHED_PAGE_RE = /^\/recently-watched-(?:movies|shows)\/\d+\/?$/;
// The read-only browse pages, allowed anonymously only when the admin has
// enabled logged-out navigation (Admin Settings) and a global TMDB key is set.
const PUBLIC_EXPLORE_PAGE_RE = /^\/(?:(?:movies|shows|search|lists|airing-today|discover|discover-title)?|trending\/(?:movies|shows))\/?$/;
const PUBLIC_CATALOG_IMPORT_RE = /^\/api\/proxy\/tracking\/catalog\/(?:movie|series)\/[1-9][0-9]*\/?$/;
const PUBLIC_PERSON_IMAGES_RE = /^\/api\/proxy\/tracking\/contributors\/(?:person|actor|staff)\/(?:catalogue|tmdb)(?:%3[Aa]|:)[1-9][0-9]*\/images\/?$/;
const PUBLIC_PERSON_CREDIT_DETAILS_RE = /^\/api\/proxy\/tracking\/contributors\/person\/(?:catalogue|tmdb)(?:%3[Aa]|:)[1-9][0-9]*\/(?:availability|series\/[1-9][0-9]*\/episode-credits)\/?$/;
const PUBLIC_STUDIO_DETAILS_RE = /^\/api\/proxy\/tracking\/contributors\/studio\/(?:catalogue|tmdb)(?:%3[Aa]|:)[1-9][0-9]*(?:\/availability)?\/?$/;
const PUBLIC_GAME_DETAIL_RE = /^\/(?:games\/[1-9][0-9]*|api\/proxy\/catalogue\/entities\/[1-9][0-9]*\/(?:public-)?details)\/?$/;
const PUBLIC_GAME_LIST_RE = /^\/(?:user\/[^/]+\/(?:games|favorites)|api\/proxy\/tracking\/games\/users\/[^/]+\/(?:list|favorites|index|rows)|api\/proxy\/tracking\/people\/[^/]+\/header)\/?$/;
// Movie/episode and show/season/episode detail pages (TMDB- and TVDB-numbered
// variants), gated the same way as PUBLIC_EXPLORE_PAGE_RE above.
const PUBLIC_MEDIA_DETAIL_PAGE_RE =
  /^\/(?:media\/(?:movie|episode)\/\d+|show\/(?:tvdb\/)?\d+(?:\/season\/\d+(?:\/\d+)?)?|person\/(?:\d+|(?:catalogue|tmdb)(?:%3[Aa]|:)\d+)|network\/\d+|studio\/(?:\d+|(?:catalogue|tmdb)(?:%3[Aa]|:)\d+)|api\/proxy\/tracking\/(?:(?:studios|staff)|contributors\/(?:actor|staff|person|studio))\/(?:catalogue|tmdb)(?:%3[Aa]|:)\d+)\/?$/;
// The detail pages' "More like this" row and the person page's credits
// pagination are loaded client-side from these partials - same admin+
// global-key gate as the pages above, otherwise an anonymous fetch() here
// gets redirected to /login and its HTML gets injected into the page
// (fetch() follows redirects, so it looks like a normal 200 response).
const PUBLIC_RECOMMENDATIONS_PARTIAL_RE = /^\/partials\/recommendations\/?$/;
const PUBLIC_PERSON_CREDITS_PARTIAL_RE = /^\/partials\/person-credits\/?$/;
// The homepage's and /discover's data rows are loaded client-side straight
// from the backend proxy (not a same-origin partial), so the proxy path
// itself needs the same allowance - otherwise the fetch() gets redirected to
// /login and the section silently disappears (JSON.parse on the login page's
// HTML throws, caught by each row's own error handling).
const PUBLIC_MEDIA_ROWS_PROXY_RE =
  /^\/api\/proxy\/media\/(trending\/(movies|shows|trailers)|airing-today\/collected|on-air-today|now-playing|upcoming|top-rated-(movies|shows)|on-air-this-week|hidden-gems|streaming)\/?$/;
// API docs reveal the full endpoint surface and exact app version - admin-only,
// never public, regardless of the isStaticAsset check below (which would
// otherwise treat /openapi.json as a public static file just from its extension).
const ADMIN_ONLY_ROUTES = ["/docs", "/redoc", "/openapi.json"];

// Security headers added to every response.
// Stage one observes inline scripts and DOM sinks without blocking existing UI.
// Do not request script samples: inline scripts may contain private page data.
const SECURITY_HEADERS: Record<string, string> = {
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
  "Content-Security-Policy-Report-Only": "script-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; report-uri /api/csp-report; report-to csp",
};

export const onRequest = defineMiddleware(async (context, next) => {
  const token = context.cookies.get(sessionCookieName("token"))?.value;
  const { pathname } = context.url;
  if (pathname === '/api/csp-report') return next();
  context.locals.profilePanel = profilePanelRequest(context.request);

  if (context.request.method === 'GET' || context.request.method === 'HEAD') {
    const preview = await crawlerShareResponse(context.url, context.request.headers.get('User-Agent') || '', process.env.SERVER_URL || context.url.origin);
    if (preview) {
      for (const [header, value] of Object.entries(SECURITY_HEADERS)) preview.headers.set(header, value);
      return preview;
    }
  }

  // Fixture-only design previews are available on every host and stay isolated
  // from sessions and backend data.
  if (pathname === '/dev' || pathname.startsWith('/dev/')) {
    const response = await next();
    response.headers.set('Cache-Control', 'no-store');
    for (const [header, value] of Object.entries(SECURITY_HEADERS)) response.headers.set(header, value);
    return response;
  }

  if (publicLegalPage(pathname) && !(await legalConfig()).enabled) {
    return new Response('Not found', {status:404, headers:{...SECURITY_HEADERS, 'Cache-Control':'no-store'}});
  }

  // Requests to the backend proxy carrying a Scrob API key (header or query
  // param) skip the cookie/JWT gate below — the proxy forwards the key as-is
  // (see api/proxy/[...path].ts) and the backend's own per-endpoint auth
  // dependency decides whether that key is accepted for the route.
  const hasApiKey =
    pathname.startsWith("/api/proxy/") &&
    (context.request.headers.get("X-Api-Key") !== null || context.url.searchParams.has("api_key"));
  // External device clients send a scoped Bearer token without a browser
  // cookie. Let the backend validate its scope for each proxied operation.
  const hasProxyBearer = pathname.startsWith("/api/proxy/") &&
    /^Bearer\s+\S+$/i.test(context.request.headers.get("Authorization") || "");

  // The proxy prefers the cookie over an API key, so a query key cannot exempt
  // a cookie-authenticated write. Explicit Bearer headers override the cookie.
  if (requiresSameOrigin(context.request.method, pathname, !!token, hasProxyBearer) &&
      !isSameOrigin(context.request, context.url, process.env.SERVER_URL,
        (process.env.ADDITIONAL_PUBLIC_ORIGINS || '').split(',').map(value => value.trim()).filter(Boolean))) {
    return new Response('Cross-site form submissions are forbidden', { status: 403, headers: SECURITY_HEADERS });
  }

  // API endpoints validate the forwarded session and their own permissions.
  // A separate /auth/me preflight adds a round trip to every request without
  // strengthening that check. Keep cookie-write CSRF protection above this.
  // These private fragments validate their own session and load their data with it.
  if ((token && (pathname.startsWith('/api/proxy/') || (context.request.method === 'GET' && /^\/(?:(?:title|games)\/[1-9]\d*\/social|partials\/(?:recommendations|person-credits))\/?$/.test(pathname)))) || /^\/partials\/home-sidebar\/?$/.test(pathname) ||
      (context.request.method === 'GET' && /^\/title\/[1-9]\d*\/seasons\/?$/.test(pathname))) {
    context.locals.token = token;
    const response = await next();
    for (const [header, value] of Object.entries(SECURITY_HEADERS)) response.headers.set(header, value);
    return response;
  }

  // Skip auth for static assets and public routes
  const isStaticAsset = /\.(js|css|woff2?|ico|png|svg|webp|jpg|jpeg|webmanifest|json|xml)$/.test(pathname) || /^\/fonts\/[a-z-]+-OFL\.txt$/.test(pathname);
  const isAdminOnlyRoute = ADMIN_ONLY_ROUTES.includes(pathname);
  const isPublicRoute =
    !isAdminOnlyRoute &&
    (hasApiKey || hasProxyBearer || isStaticAsset || publicLegalPage(pathname) || PUBLIC_ROUTES.includes(pathname) || PUBLIC_PREFIXES.some(p => pathname.startsWith(p)));

  // Anonymous access to any of these read-only pages is allowed only when the
  // admin has enabled logged-out navigation (Admin Settings).
  // Profile/list pages still enforce their own privacy
  // (public/private) server side - this only decides whether a
  // logged-out visitor gets past the gate at all. Fails closed (redirects to
  // login) if the check errors.
  const isAllowedAnonymousPublicPage = async () => {
    const isGatedPage =
      PUBLIC_PROFILE_PAGE_RE.test(pathname) ||
      PUBLIC_CONTRIBUTOR_BROWSE_RE.test(pathname) ||
      PUBLIC_LEGACY_STATS_PAGE_RE.test(pathname) ||
      PUBLIC_AVATAR_PROXY_RE.test(pathname) ||
      (context.request.method === 'GET' && (PUBLIC_PROFILE_SOCIAL_RE.test(pathname)||PUBLIC_PROFILE_SEASONS_RE.test(pathname)||PUBLIC_TITLE_SEASONS_RE.test(pathname))) ||
      PUBLIC_LIST_PAGE_RE.test(pathname) ||
      PUBLIC_TOP_RATED_PAGE_RE.test(pathname) ||
      PUBLIC_RECENTLY_WATCHED_PAGE_RE.test(pathname) ||
      PUBLIC_EXPLORE_PAGE_RE.test(pathname) ||
      anonymousGameDiscoveryRoute(context.request.method,pathname) ||
      (context.request.method === 'POST' && PUBLIC_CATALOG_IMPORT_RE.test(pathname)) ||
      PUBLIC_MEDIA_DETAIL_PAGE_RE.test(pathname) ||
      (context.request.method === 'GET' && (PUBLIC_PERSON_IMAGES_RE.test(pathname) || PUBLIC_PERSON_CREDIT_DETAILS_RE.test(pathname) || PUBLIC_STUDIO_DETAILS_RE.test(pathname))) ||
      (['GET','HEAD'].includes(context.request.method) && (PUBLIC_GAME_DETAIL_RE.test(pathname)||PUBLIC_GAME_LIST_RE.test(pathname))) ||
      PUBLIC_RECOMMENDATIONS_PARTIAL_RE.test(pathname) ||
      PUBLIC_PERSON_CREDITS_PARTIAL_RE.test(pathname) ||
      PUBLIC_MEDIA_ROWS_PROXY_RE.test(pathname);
    if (!isGatedPage) return false;
    try {
      context.locals.publicAccessStatus ??= api.profile.publicAccessStatus().catch(() => ({ enable_logged_out_navigation: false }));
      const status = await context.locals.publicAccessStatus;
      return status.enable_logged_out_navigation;
    } catch {
      return false;
    }
  };

  if (token) {
    try {
      // Verify token and get user info
      const {user,pageContext} = await resolveViewerContext(api.auth, token, {
        pathname, url: context.url, isStaticAsset, profilePanel: context.locals.profilePanel,
        completeContributor: context.request.headers.get('X-Contributor-Panel') === '1' || context.url.searchParams.has('complete_contributor'),
        reload: /(?:^|,)\s*(?:no-cache|max-age=0)(?:\s*,|\s*$)/i.test(context.request.headers.get('Cache-Control') || ''),
        deviceCountry: streamingCountry(context.cookies.get(DEVICE_COUNTRY_COOKIE)?.value),
      });
      context.locals.pageContext = pageContext;
      context.locals.user = user;
      context.locals.token = token;

      // If logged in and trying to access login/register, redirect to home
      if (pathname === "/login" || pathname === "/register") {
        return context.redirect("/", 302);
      }

      // API docs are admin-only, even for logged-in non-admin users
      if (isAdminOnlyRoute && !user.is_admin) {
        return context.redirect("/", 302);
      }
    } catch (e) {
      // Only clear the session on a genuine auth rejection (bad/expired
      // token). Any other failure here - the backend restarting, a network
      // blip, a timeout - is transient and unrelated to whether this token
      // is valid. Return 503 with Retry-After instead of redirecting a
      // signed-in user to a degraded /login page.
      const isAuthRejected = isAuthRejectedError(e);
      if (isAuthRejected) {
        context.cookies.delete(sessionCookieName("token"), { path: "/" });
        if (!isPublicRoute && !(await isAllowedAnonymousPublicPage())) {
          return context.redirect(shareLoginPath(pathname, context.url.search), 302);
        }
      } else if (!isPublicRoute) {
        return transientUnavailableResponse(context.request, pathname, SECURITY_HEADERS);
      }
    }
  } else {
    // No token, redirect to login if not a public route
    if (!isPublicRoute && !(await isAllowedAnonymousPublicPage())) {
      return context.redirect(shareLoginPath(pathname, context.url.search), 302);
    }
  }

  if (approvedGamesPage(context.url) && !publicGameDetailsPage(pathname) && context.locals.user?.can_access_games!==true) {
    return context.rewrite('/games-access');
  }

  // Resolve the viewer's settings once per page (reused by the layout and the
  // pages that need them, e.g. the RPDB rating-poster toggle - #377). One
  // failed lookup just leaves the normal artwork and session intact.
  if (context.locals.user && token && needsPageContext(pathname,isStaticAsset)) {
    // Start independent page reads together; layouts/components reuse these
    // request-local promises after the settings needed by middleware arrive.
    void viewerMediaPreferences(context.locals);
    void viewerProfilePreferences(context.locals);
    if (!context.locals.profilePanel) void viewerNotifications(context.locals);
    context.locals.settings = context.locals.pageContext?.settings ?? await api.auth.getSettings(token).catch(() => undefined);
    context.locals.hasRpdbKey = !!context.locals.settings?.has_rpdb_key;
    for (const [name, value] of displayPreferenceCookies(context.locals.settings)) {
      context.cookies.set(name, value, {
        path: "/", sameSite: "lax", maxAge: 31536000,
        secure: context.url.protocol === "https:",
      });
    }
  }

  const response = await next();
  if (response.headers.get('Content-Type')?.includes('text/html')) {
    response.headers.set('Reporting-Endpoints', `csp="${context.url.origin}/api/csp-report"`);
    if (context.locals.pageContext) {
      response.headers.set('Cache-Control', 'private, no-store');
      response.headers.append('Vary', 'Cookie');
    }
  }
  if(profilePagePath.test(pathname)){
    response.headers.append('Vary',profilePanelHeader);
    response.headers.set('Cache-Control','private, no-store');
  }
  for (const [header, value] of Object.entries(SECURITY_HEADERS)) {
    response.headers.set(header, value);
  }
  return response;
});

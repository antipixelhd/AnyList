import {createHash} from 'node:crypto';
import {gameStatsQuery} from './game-statistics-data.ts';
import {statisticsSection} from './unified-statistics-data.ts';
import {profilePanelKey} from './profile-panel.ts';
import {localMediaId} from './media-detail-data.ts';
import {metadataKey} from './catalogue-key.ts';
import {initialContributorParams} from './contributor-page-data.ts';
import type {PageContext, ViewerContextResponse} from './api';

type ViewerAuth = Pick<typeof import('./api').api.auth, 'me' | 'pageContext' | 'statisticsPageContext'> &
  Partial<Pick<typeof import('./api').api.auth, 'detailPageContext' | 'contributorPageContext' | 'profileOverviewPageContext'>>;
type PageRequest = {pathname: string; url?: URL; isStaticAsset: boolean; profilePanel?: boolean; reload?: boolean; deviceCountry?: string; completeContributor?: boolean};
const AUTH_REDIRECTS = new Set(['/login', '/register', '/logout']);
const CONTEXT_TTL_MS = 60_000;
const MAX_CONTEXTS = 512;
type ReusableContext = Pick<PageContext, 'profile' | 'preferences' | 'settings'> & {
  revision: string;
  userId: number;
  loadedAt: number;
};
type ContextSlot = {cached?: ReusableContext; expiry?: ReturnType<typeof setTimeout>; pending: number};
const viewerContexts = new Map<string, ContextSlot>();

function forgetContext(key: string, slot = viewerContexts.get(key)) {
  if (!slot || viewerContexts.get(key) !== slot) return;
  clearTimeout(slot.expiry);
  viewerContexts.delete(key);
}

export function needsPageContext(pathname: string, isStaticAsset: boolean) {
  return !isStaticAsset && !pathname.startsWith('/api/') && !AUTH_REDIRECTS.has(pathname);
}

/** Keep private preferences and profile on the server for comparison on the next authenticated read. */
export async function resolveViewerContext(auth: ViewerAuth, token: string, request: PageRequest) {
  if (!needsPageContext(request.pathname, request.isStaticAsset) && request.pathname !== '/logout') {
    return {user: await auth.me(token), pageContext: undefined};
  }
  const key = createHash('sha256').update(token).digest('hex');
  if (request.pathname === '/logout') {
    forgetContext(key);
    return {user: await auth.me(token), pageContext: undefined};
  }
  const startedAt = Date.now();
  const previous = viewerContexts.get(key)?.cached;
  if (request.reload || previous && startedAt - previous.loadedAt >= CONTEXT_TTL_MS) forgetContext(key);
  const slot = viewerContexts.get(key) ?? {pending: 0};
  viewerContexts.set(key, slot);
  if (viewerContexts.size > MAX_CONTEXTS) {
    const oldest = viewerContexts.keys().next().value;
    if (oldest !== undefined) forgetContext(oldest);
  }
  slot.pending += 1;
  try {
    return await readViewerContext(auth, token, request, key, slot, startedAt);
  } finally {
    slot.pending -= 1;
    if (!slot.pending && !slot.cached) forgetContext(key, slot);
  }
}

async function readViewerContext(
  auth: ViewerAuth, token: string, request: PageRequest, key: string, slot: ContextSlot, startedAt: number,
) {
  const cached = slot.cached;

  const recover = (error: unknown) => {
    if (error instanceof Error && /^API 401\b/.test(error.message)) {
      forgetContext(key);
      throw error;
    }
    return undefined;
  };
  const restore = (context: ViewerContextResponse, freshnessTime = Date.now()): PageContext | undefined => {
    const {profile, preferences, settings, viewer_revision: revision, ...live} = context;
    if (profile && preferences && settings) {
      const remaining = CONTEXT_TTL_MS - (Date.now() - startedAt);
      if (revision && remaining > 0 && viewerContexts.get(key) === slot &&
          (!slot.cached || slot.cached.loadedAt <= startedAt)) {
        clearTimeout(slot.expiry);
        slot.cached = {profile, preferences, settings, revision, userId: live.user.id, loadedAt: startedAt};
        slot.expiry = setTimeout(() => forgetContext(key, slot), remaining);
        slot.expiry.unref?.();
      }
      return context as PageContext;
    }
    if (profile === null && preferences === null && settings === null &&
        cached && revision === cached.revision && cached.userId === live.user.id &&
        freshnessTime - cached.loadedAt < CONTEXT_TTL_MS) {
      return {...live, profile: cached.profile, preferences: cached.preferences, settings: cached.settings};
    }
    return undefined;
  };
  const route=request.url&&profilePanelKey(request.url);
  const libraryAvailability=route
    ? (!request.profilePanel||route.key==='library' ? route.username : undefined)
    : (/^\/title\/\d+\/?$/.test(request.pathname) ? true : undefined);
  const detail = /^\/(title|games)\/(\d+)\/?$/.exec(request.pathname);
  const detailId = localMediaId(detail?.[2]);
  if (detail && detailId && auth.detailPageContext) {
    const kind = detail[1] === 'title' ? 'title' : 'game';
    const response = await auth.detailPageContext(token, kind, detailId, cached?.revision,
      kind === 'game' ? request.deviceCountry : undefined,
      kind === 'game' && request.url ? request.url.searchParams.get('tab') === 'requirements' : undefined).catch(recover);
    const context = response?.detail && restore(response);
    if (context) return {user:context.user, pageContext:context};
  }
  const contributor = /^\/(person|actors|studio)\/([^/]+)\/?$/.exec(request.pathname);
  const contributorKey = metadataKey(contributor?.[2]);
  if (contributor && contributorKey && request.url && auth.contributorPageContext) {
    const kind = contributor[1] === 'studio' ? 'studio' : 'person';
    const params = initialContributorParams(request.url.searchParams, true, contributor[1] === 'actors' ? 'actor' : kind);
    if (!request.completeContributor) params.set('defer_cold','true');
    const response = await auth.contributorPageContext(token, kind, contributorKey, params, cached?.revision).catch(recover);
    const context = response?.contributor && restore(response);
    if (context) return {user:context.user, pageContext:context};
  }
  if(route?.key==='overview'&&auth.profileOverviewPageContext){
    const response=await auth.profileOverviewPageContext(token,route.username,{
      include_notifications:!request.profilePanel,
      ...(libraryAvailability&&{include_library_availability:true}),
      viewer_revision:cached?.revision,
    }).catch(recover);
    // The API validated the revision for this request. Finish it even if the
    // reusable slot expired in flight, without retaining it for another visit.
    const context=response?.overview&&restore(response,startedAt);
    if(context)return {user:context.user,pageContext:context};
  }
  if(request.url&&(route?.key==='stats'||route?.key==='stats/games')){
    const search=request.url.searchParams;
    const games=route.key==='stats/games';
    const media=search.get('media');
    const {section,sort}=gameStatsQuery(search);
    const params=games?{domain:'game',section,sort}:
      {domain:'screen',media_type:media==='movie'||media==='series'?media:'all',section:statisticsSection('screen',search.get('section')||'overview')};
    const response=await auth.statisticsPageContext(token,route.username,{
      ...params,include_notifications:!request.profilePanel,
      ...(libraryAvailability&&{include_library_availability:true}),
      ...(cached&&{viewer_revision:cached.revision}),
    }).catch(recover);
    const context=response&&restore(response);
    if(context)return {user:context.user,pageContext:context};
  }
  const response = await auth.pageContext(token, !request.profilePanel, libraryAvailability, cached?.revision).catch(recover);
  let pageContext = response && restore(response);
  if (response && !pageContext && cached) {
    const full = await auth.pageContext(token, !request.profilePanel, libraryAvailability).catch(recover);
    if (full) pageContext = restore(full);
  }
  const user = pageContext?.user ?? await auth.me(token).catch(error => {recover(error); throw error;});
  return {user, pageContext};
}

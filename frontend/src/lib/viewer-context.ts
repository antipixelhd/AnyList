import {gameStatsQuery} from './game-statistics-data.ts';
import {profilePanelKey} from './profile-panel.ts';

type ViewerAuth = Pick<typeof import('./api').api.auth, 'me' | 'pageContext' | 'statisticsPageContext'>;
type PageRequest = {pathname: string; url?: URL; isStaticAsset: boolean; profilePanel?: boolean};
const AUTH_REDIRECTS = new Set(['/login', '/register', '/logout']);

export function needsPageContext(pathname: string, isStaticAsset: boolean) {
  return !isStaticAsset && !pathname.startsWith('/api/') && !AUTH_REDIRECTS.has(pathname);
}

/** Resolve fresh viewer data once for this SSR request, with the legacy fallback. */
export async function resolveViewerContext(auth: ViewerAuth, token: string, request: PageRequest) {
  const route=request.url&&profilePanelKey(request.url);
  const libraryAvailability=route
    ? (!request.profilePanel||route.key==='library' ? route.username : undefined)
    : (/^\/title\/\d+\/?$/.test(request.pathname) ? true : undefined);
  if(request.url&&(route?.key==='stats'||route?.key==='stats/games')){
    const search=request.url.searchParams;
    const games=route.key==='stats/games';
    const media=search.get('media');
    const {section,sort}=gameStatsQuery(search);
    const params=games?{domain:'game',section,sort}:
      {domain:'screen',media_type:media==='movie'||media==='series'?media:'all'};
    const context=await auth.statisticsPageContext(token,route.username,{
      ...params,include_notifications:!request.profilePanel,
      ...(libraryAvailability&&{include_library_availability:true}),
    }).catch(error=>{
      if(error instanceof Error&&/^API 401\b/.test(error.message))throw error;
      return undefined;
    });
    if(context)return {user:context.user,pageContext:context};
  }
  const pageContext = needsPageContext(request.pathname, request.isStaticAsset)
    ? await auth.pageContext(token, !request.profilePanel, libraryAvailability).catch(() => undefined) : undefined;
  const user = pageContext?.user ?? await auth.me(token);
  return {user, pageContext};
}

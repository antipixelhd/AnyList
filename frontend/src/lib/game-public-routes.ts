/** Routing reachability only. Backend approval is checked independently. */
export function anonymousGameDiscoveryRoute(method:string,path:string){
  if(method==='GET'||method==='HEAD')return /^\/(?:browse\/games|discover-game|api\/proxy\/tracking\/games\/(?:search|browse(?:\/facets)?|works\/[1-9][0-9]*\/(?:info|children|ratings|offers|achievements)))\/?$/.test(path);
  return method==='POST'&&/^\/api\/proxy\/tracking\/games\/resolve\/[1-9][0-9]*\/?$/.test(path);
}

export const publicGameDetailsPage=(path:string)=>/^\/games\/[1-9][0-9]*\/?$/.test(path);

/** Restricted routes require fresh authorization before navigation reuse. */
export function approvedGamesPage(url:URL){
  return /^\/(?:games(?:\/|$)|user\/[^/]+\/games\/?$)/.test(url.pathname)
    || /^\/(?:actors|person|studio)\//.test(url.pathname)&&(
      url.searchParams.get('media_type')==='game'||url.searchParams.get('domain')==='game');
}

/** Bounded snapshots may be reused after the applicable access checks. */
export const personPagePath=(path:string)=>/^\/(?:actors|person)\/(?:catalogue|tmdb)(?::|%3A)[1-9]\d*\/?$/i.test(path);

export function reusableGamesPage(url:URL){
  return /^\/(?:browse\/games|user\/[^/]+\/(?:games|stats\/games))\/?$/.test(url.pathname)
    || !url.search&&/^\/games\/[1-9]\d*\/?$/.test(url.pathname)
    || personPagePath(url.pathname)&&approvedGamesPage(url);
}

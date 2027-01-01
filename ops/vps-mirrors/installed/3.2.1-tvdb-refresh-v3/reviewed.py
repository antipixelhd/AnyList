# Owner-reviewed groupings. Keys are original series IDs, never episode equivalences.
GROUPS={
 428752:dict(primary=217361,forward=217361,imdb='tt29769049',seasons={0:(2036531,1),1:(2036532,12),2:(2187169,13),3:(2208344,4)},
    sources={217361:('tt29769049',None,{339132:(0,None),322136:(1,1)}),
             291753:('tt37050013',428752,{456991:(1,2)})}),
 253182:dict(primary=130728,forward=55326,imdb='tt4563516',seasons={0:(550683,12),1:(477372,13),2:(515710,12)},
    sources={55326:('tt13550618',None,{57165:(1,0)}),
             130728:('tt4563516',253182,{205022:(1,1),205025:(2,2)})})}
ROOTS={native:n for n,g in GROUPS.items() for native in g['sources']}

def same_group(n,ids):
    g=GROUPS[n]
    expected={('tvdb.series',str(n))}|{('tmdb.series',str(v)) for v in g['sources']}|{('imdb.title',v[0]) for v in g['sources'].values()}
    return set(ids)==expected

def source_scope(n,raw):
    g=GROUPS[n]
    native=raw.get('id')
    if native not in g['sources']:return None
    imdb,tvdb,parts=g['sources'][native]
    ext=raw.get('external_ids') or {}
    if ext.get('imdb_id')!=imdb or 'tvdb_id' not in ext or ext['tvdb_id']!=tvdb:return None
    if raw.get('imdb_id') and raw['imdb_id']!=imdb:return None
    rows=raw.get('seasons') or []
    if len(rows)!=len(parts) or {r['id']:r['season_number'] for r in rows}!={k:p[0] for k,p in parts.items()}:return None
    return dict(tvdb_series=n,tmdb_series=native,episode_matches_verified=False,
        seasons=[dict(tmdb_season=key,tvdb_season=g['seasons'][target][0],number=target)
                 for key,(_,target) in parts.items() if target is not None],
        unassigned=[key for key,(_,target) in parts.items() if target is None])

def official_order(n,raw):
    g=GROUPS[n]
    if raw.get('id')!=n:return None
    links=raw.get('remoteIds') or []
    for source,expected in [('IMDB',g['imdb']),('TheMovieDB.com',str(g['forward']))]:
        if {str(r.get('id')) for r in links if r.get('sourceName')==source}!={expected}:return None
    seasons=[r for r in raw.get('seasons') or [] if (r.get('type') or {}).get('id')==1]
    if len(seasons)!=len(g['seasons']) or any(r.get('seriesId')!=n for r in seasons):return None
    if {r['number']:r['id'] for r in seasons}!={num:pair[0] for num,pair in g['seasons'].items()}:return None
    eps=raw.get('episodes') or []
    if any(e.get('seriesId')!=n or type(e.get('id'))!=int or e['id']<=0 for e in eps):return None
    if len({e['id'] for e in eps})!=len(eps):return None
    positions={(s,i) for s,(_,total) in g['seasons'].items() for i in range(1,total+1)}
    if len(eps)!=len(positions) or {(e.get('seasonNumber'),e.get('number')) for e in eps}!=positions:return None
    return dict(tvdb_series=n,primary_tmdb=g['primary'],episode_matches_verified=False,
        seasons=[dict(number=num,tvdb_season=sid,episodes=count) for num,(sid,count) in g['seasons'].items()])

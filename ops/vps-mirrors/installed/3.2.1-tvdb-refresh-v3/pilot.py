from worker import *
with (PREVIOUS/'worker.lock').open('a') as lock,closing(sqlite3.connect(WORK,timeout=15)) as db:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    jobs=db.execute("""SELECT w.kind,w.native,w.revision,w.flags,a.observed FROM work w JOIN tvdb_assessment a USING(kind,native,revision)
        JOIN tvdb_result r USING(kind,native,revision) WHERE w.provider='tvdb' AND w.kind='series' AND w.native IN (428752,253182)
        AND a.decision='stale' AND r.state='ambiguous' AND (w.flags & 4)=0""").fetchall()
    print('eligible',len(jobs))
    # Bound pilot replies remain private until verification and publication.
    with closing(sqlite3.connect('pilot.sqlite3')) as dest:
        install(dest)
        if not dest.execute('select 1 from tvdb_delivery').fetchone():print(fetch(dest,jobs))
        for n,b in dest.execute('select native,body from tvdb_delivery'):
            p=json.loads(zlib.decompress(b))
            print(n,[(r.get('sourceName'),r.get('id')) for r in p.get('remoteIds') or [] if r.get('sourceName') in ('IMDB','TheMovieDB.com')])
            print([(s['number'],s['id']) for s in p['seasons'] if s['type']['id']==1])
            eps=p.get('episodes') or []
            print('episodes',len(eps),Counter(r['seasonNumber'] for r in eps),list(eps[0]) if eps else [])

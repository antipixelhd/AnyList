from refresh import *
with closing(sqlite3.connect(WORK.as_uri()+'?mode=ro',uri=True)) as db:
    db.execute('ATTACH DATABASE ? AS src',(STAGE.as_uri()+'?mode=ro',))
    expected={(k,n):(float(stamp),digest) for k,n,stamp,digest in db.execute("""SELECT o.kind,o.native,v.observed,v.digest FROM outcome o
        CROSS JOIN src.verified_projection v USING(kind,native) WHERE o.code IN ('renewed','updated','replay','admitted')""")}
    print('fresh receipt count',len(expected))
    if not expected:raise ValueError('no receipts')
    cmd=['sudo','-n','systemd-run','--collect','--wait','--quiet','--pipe','-p','User=anylist-beta',
         '-p','EnvironmentFile=/etc/anylist-preview/beta.env','-p','WorkingDirectory='+APP+'/checkout/backend',
         '-p','Nice=15','-p','RuntimeMaxSec=160',APP+'/.venv/bin/python','-B','-c',(SCREEN/'projected.py').read_text()]
    result=subprocess.run(cmd,input=json.dumps(dict(ids=list(expected),allow=sorted(FIELDS))),text=True,stdout=subprocess.PIPE,check=True)
    found={(k,int(n)):(float(t),h) for k,n,t,h in map(str.split,result.stdout.splitlines())}
    print('verified',sum(expected[k]==found.get(k) for k in expected))
    assert expected==found
    print('outcomes',db.execute('select code,count(*) from outcome group by code').fetchall())
    print('stale',db.execute("""SELECT count(*) FROM work w CROSS JOIN src.verified_projection v USING(kind,native)
        WHERE w.provider='tmdb' AND w.flags=2 AND v.observed<w.last+86400""").fetchone()[0])

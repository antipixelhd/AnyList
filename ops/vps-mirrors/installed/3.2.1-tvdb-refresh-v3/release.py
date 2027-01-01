from worker import *
from reviewed import *
with (PREVIOUS/'worker.lock').open('a') as lock,closing(sqlite3.connect(WORK,timeout=15)) as db:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    db.execute("ATTACH 'file:pilot.sqlite3?mode=ro' as pilot")
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('select count(*) from main.tvdb_delivery').fetchone()[0]:raise ValueError('drain first')
        rows=db.execute("""SELECT p.native,p.body,p.digest FROM pilot.tvdb_delivery p JOIN main.work w USING(kind,native,revision,flags)
            JOIN main.tvdb_assessment a USING(kind,native,revision) JOIN main.tvdb_result r USING(kind,native,revision)
            WHERE w.provider='tvdb' AND w.kind='series' AND (w.flags & 4)=0 AND a.observed=p.prior AND r.state='ambiguous'
            AND p.stamp/1000>w.last""").fetchall()
        if {n for n,_,_ in rows}!=set(GROUPS):raise ValueError('stale assessment')
        for n,b,d in rows:
            data=zlib.decompress(b)
            if hashlib.sha256(data).hexdigest()!=d or not official_order(n,json.loads(data)):raise ValueError('invalid')
        print('staged',db.execute("insert into main.tvdb_delivery select * from pilot.tvdb_delivery where kind='series' and native in (253182,428752)").rowcount)

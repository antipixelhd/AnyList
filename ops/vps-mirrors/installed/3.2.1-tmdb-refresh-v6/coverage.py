from refresh import *
from update import PATH
with closing(sqlite3.connect(PATH.as_uri()+'?mode=ro',uri=True)) as db:
 print(db.execute("select s.day,s.kind,s.total,count(p.id),s.phase from sweep s left join pending p using(day,kind) group by 1,2").fetchall())
 print('missed',db.execute('select count(*) from missed').fetchone())
with closing(sqlite3.connect('file:../3.2.1-tmdb-votes-v1/scan.sqlite3?mode=ro',uri=True)) as db:
 print(db.execute("select s.kind,s.lo,s.total,count(h.native),s.state from scan s left join hit h using(day,kind,lo) group by 1,2").fetchall())
 print('vote outbox',db.execute("select count(*) from signal_outbox").fetchone())
with closing(sqlite3.connect(WORK.as_uri()+'?mode=ro',uri=True)) as db:
 print('tvdb',db.execute("select state,count(*) from tvdb_result group by 1").fetchall())
 print('tvdb pending',db.execute("select count(*) from tvdb_delivery").fetchone())
 print('integrity',db.execute("pragma quick_check").fetchone())
with closing(sqlite3.connect(STAGE.as_uri()+'?mode=ro',uri=True)) as db:
 print('detail expiration',db.execute("select count(*),min(expires-unixepoch()),sum(expires<=unixepoch()+14*86400) from detail indexed by detail_retention").fetchone())
print('sizes',STAGE.stat().st_size,WORK.stat().st_size)

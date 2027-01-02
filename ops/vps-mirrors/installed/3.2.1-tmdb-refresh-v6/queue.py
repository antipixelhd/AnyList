from refresh import *
with closing(sqlite3.connect(WORK.as_uri()+'?mode=ro',uri=True)) as db:
 db.execute('attach ? as src',(STAGE.as_uri()+'?mode=ro',))
 print('signals',db.execute("""select w.flags,coalesce(o.code,'pending'),count(*) from work w join src.verified_projection v using(kind,native)
  left join outcome o using(kind,native,revision) where w.provider='tmdb' group by 1,2""").fetchall())
 print('current deliveries', db.execute('select count(*) from delivery').fetchone()[0])

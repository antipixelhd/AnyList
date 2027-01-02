"""Reevaluate only changed or newly inventoried TMDB keys; keep withholding candidate absences."""
import json,sqlite3
from pathlib import Path
from contextlib import closing
from datetime import date
HISTORY=Path('/var/lib/anylist-mirror/worker-status/tmdb-full-state.sqlite3')
def attach(db,base):
    with closing(sqlite3.connect((base/'outbox.sqlite3').as_uri()+'?mode=ro',uri=True)) as src:
        day=src.execute('SELECT max(export_day) FROM receipt').fetchone()[0]
    if not day:return False
    root=base/date.fromisoformat(day).isoformat()
    if json.loads((root/'manifest.json').read_text())['export_date']!=day:return False
    db.execute('ATTACH DATABASE ? AS inv',((root/'inventory.sqlite3').as_uri()+'?mode=ro',))
    db.execute('ATTACH DATABASE ? AS hist',(HISTORY.as_uri()+'?mode=ro',))
    return True
def candidates(db,limit):
    return db.execute("""SELECT w.kind,w.native,w.revision,'new' FROM work w
        JOIN inv.inventory i ON i.media_type=CASE w.kind WHEN 'series' THEN 'tv_series' ELSE 'movie' END AND i.native=w.native
        LEFT JOIN outcome o ON o.kind=w.kind AND o.native=w.native
        LEFT JOIN hist.vote_qualified q ON q.kind=w.kind AND q.native=w.native
        WHERE w.provider='tmdb' AND w.flags IN (1,2,3) AND coalesce(i.adult,0)=0 AND coalesce(i.video,0)=0
          AND (o.revision IS NULL OR o.revision!=w.revision OR o.stamp<unixepoch()-86400 AND o.code IN ('partial','not_found'))
          AND NOT EXISTS(SELECT 1 FROM hist.skipped s WHERE s.kind=w.kind AND s.native=w.native AND s.reason='conflict')
          AND NOT EXISTS(SELECT 1 FROM src.detail d WHERE d.kind=w.kind AND d.native=w.native)
          AND NOT EXISTS(SELECT 1 FROM delivery q WHERE q.kind=w.kind AND q.native=w.native)
        ORDER BY EXISTS(SELECT 1 FROM signal v WHERE v.stream='votes' AND v.kind=w.kind AND v.native=w.native AND v.revision=w.revision) DESC,
            (q.native IS NOT NULL) DESC,coalesce(i.popularity,0)>=1 DESC,w.first,coalesce(i.popularity,0) DESC,w.native LIMIT ?""",(limit,)).fetchall()
def qualify(raw,kind):
    if raw.get('adult') is True or kind=='movie' and raw.get('video') is True:return 'excluded'
    if raw.get('adult') is not False or kind=='movie' and raw.get('video') is not False:return 'partial'
    pop,votes=raw.get('popularity'),raw.get('vote_count')
    if type(pop) in (float,int) and pop>=1 or type(votes)==int and votes>=250:return 'qualified'
    if type(pop) not in (float,int) or type(votes)!=int or votes<0 or pop<0:return 'partial'
    return 'outside'

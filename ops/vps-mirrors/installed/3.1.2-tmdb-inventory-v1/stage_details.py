"""Stage recent authorized TMDB observations and durable effective-change work."""
import calendar
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

ROOT=Path(__file__).resolve().parent
KINDS={'movie':'title','series':'name'}
FIELDS=frozenset(('id','title','name','original_title','original_name','overview','adult','genres',
    'release_date','first_air_date','last_air_date','last_episode_to_air','next_episode_to_air','seasons','status',
    'runtime','episode_run_time','production_countries','origin_country','original_language','spoken_languages',
    'external_ids','poster_path','backdrop_path','vote_average','vote_count','popularity',
    'release_dates','content_ratings','credits','keywords','production_companies','networks',
    'belongs_to_collection','recommendations','alternative_titles','translations'))


def expiry(stamp):
    offset=stamp.month-1+6
    year=stamp.year+offset//12
    month=offset%12+1
    last=calendar.monthrange(year,month)[1]
    return stamp.replace(year=year,month=month,day=min(stamp.day,last))


def open_stage(path):
    db=sqlite3.connect(path)
    db.executescript('''PRAGMA synchronous=FULL;
    PRAGMA secure_delete=ON;
    CREATE TABLE IF NOT EXISTS detail (
        kind TEXT NOT NULL, native INTEGER NOT NULL, observed INTEGER NOT NULL, expires INTEGER NOT NULL,
        digest TEXT NOT NULL, facts TEXT NOT NULL, PRIMARY KEY(kind,native)
    );
    CREATE TABLE IF NOT EXISTS pending_detail (
        kind TEXT NOT NULL, native INTEGER NOT NULL, observed INTEGER NOT NULL,
        action TEXT NOT NULL, PRIMARY KEY(kind,native)
    );''')
    return db


def ingest(db, rows, at, *, remove_before=None):
    if at.utcoffset() is None:
        raise ValueError('Missing observation timezone')
    now=int(at.timestamp())
    trim=int(remove_before.timestamp()) if remove_before is not None else now
    if trim<now or trim>now+86400:
        raise ValueError('Invalid retention cleanup margin')
    stats=Counter()
    with db:
        db.execute('BEGIN IMMEDIATE')
        expired=db.execute('SELECT kind,native,observed FROM detail WHERE expires<=?',(trim,)).fetchall()
        db.executemany("INSERT INTO pending_detail VALUES (?,?,?,'expire') ON CONFLICT(kind,native) DO UPDATE "
                       "SET observed=excluded.observed,action='expire'",expired)
        db.execute('DELETE FROM detail WHERE expires<=?',(trim,))
        stats['expired']=len(expired)
        for kind,native,source_stamp,payload in rows:
            stamp=datetime.fromisoformat(source_stamp)
            if (kind not in KINDS or type(native) is not int or native<=0 or stamp.utcoffset() is None or stamp>at
                    or not isinstance(payload,dict) or payload.get('id')!=native
                    or not isinstance(payload.get(KINDS[kind]),str)):
                raise ValueError('Invalid typed TMDB observation')
            observed=int(stamp.timestamp())
            deadline=int(expiry(stamp).timestamp())
            if deadline<=trim:
                stats['stale_input']+=1
                continue
            facts=json.dumps({key:value for key,value in payload.items() if key in FIELDS},
                             ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
            fingerprint=hashlib.sha256(facts.encode()).hexdigest()
            current=db.execute('SELECT observed,digest FROM detail WHERE kind=? AND native=?',(kind,native)).fetchone()
            if current and observed<current[0]:
                stats['stale_input']+=1
                continue
            if current and observed==current[0]:
                if current[1]!=fingerprint:
                    raise ValueError('Conflicting facts at the same source observation')
                stats['replayed']+=1
                continue
            db.execute('INSERT INTO detail VALUES (?,?,?,?,?,?) ON CONFLICT(kind,native) DO UPDATE SET '
                       'observed=excluded.observed,expires=excluded.expires,digest=excluded.digest,facts=excluded.facts',
                       (kind,native,observed,deadline,fingerprint,facts))
            if current is None or current[1]!=fingerprint:
                db.execute("INSERT INTO pending_detail VALUES (?,?,?,'upsert') ON CONFLICT(kind,native) DO UPDATE "
                           "SET observed=excluded.observed,action='upsert'",(kind,native,observed))
                stats['effective_changes']+=1
            else:
                stats['renewed']+=1
    return stats


def run():
    now=datetime.now(timezone.utc)
    with closing(open_stage(ROOT/'authorized-details.sqlite3')) as db:
        if sys.argv[1:]==['--expire-only']:
            stats=ingest(db,(),now,remove_before=now+timedelta(days=1))
        elif not sys.argv[1:]:
            stats=ingest(db,(json.loads(line) for line in sys.stdin),now)
        else:
            raise ValueError('Unknown TMDB detail stage action')
        print(json.dumps(dict(outcomes=stats,staged=dict(db.execute('SELECT kind,count(*) FROM detail GROUP BY kind')),
             pending=db.execute('SELECT count(*) FROM pending_detail').fetchone()[0],
             sqlite_bytes=(ROOT/'authorized-details.sqlite3').stat().st_size),sort_keys=True),flush=True)


if __name__=='__main__':
    run()

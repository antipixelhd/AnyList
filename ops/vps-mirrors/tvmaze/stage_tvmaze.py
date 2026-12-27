import argparse
import collections
import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import date, datetime
from pathlib import Path

LICENSE = 'https://creativecommons.org/licenses/by-sa/4.0/'
FIELDS = ('id','show_id','name','season','number','type','airdate','airstamp','runtime','url')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS checkpoint(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), scope TEXT NOT NULL, observed_at INTEGER NOT NULL,
    evidence_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episode(
    native INTEGER PRIMARY KEY, show_id INTEGER NOT NULL, facts TEXT NOT NULL,
    first_absent_at INTEGER, retired INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pending(
    native INTEGER PRIMARY KEY, show_id INTEGER NOT NULL, operation TEXT NOT NULL,
    observation INTEGER NOT NULL, previous TEXT, facts TEXT
);
CREATE TABLE IF NOT EXISTS pending_dependency(
    native INTEGER NOT NULL REFERENCES pending(native) ON DELETE CASCADE,
    show_id INTEGER NOT NULL, PRIMARY KEY(native,show_id)
);
CREATE TABLE IF NOT EXISTS published_episode(
    native INTEGER PRIMARY KEY, show_id INTEGER NOT NULL, facts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS published_episode_show ON published_episode(show_id);
CREATE TABLE IF NOT EXISTS show_revision(
    show_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL
);
'''


def encode(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def positive(value):
    return type(value) is int and value>0


def stamp(value):
    parsed=datetime.fromisoformat(value)
    if parsed.utcoffset() is None:raise ValueError('Observation time needs an offset')
    return int(parsed.timestamp())


def normalize(source,show_id):
    values={name:source[name] for name in FIELDS}
    if not positive(values['id']) or values['show_id']!=show_id or not isinstance(values['name'],str) or not values['name'].strip():
        raise ValueError('Invalid source episode identity')
    if type(values['season']) is not int or values['season']<0:
        raise ValueError('Invalid source season number')
    if values['number'] is not None and not positive(values['number']):
        raise ValueError('Invalid source episode number')
    if values['runtime'] is not None and not positive(values['runtime']):
        raise ValueError('Invalid source runtime')
    if values['airdate']:
        values['airdate']=date.fromisoformat(values['airdate']).isoformat()
    else:
        values['airdate']=None
    if values['airstamp']:
        stamp(values['airstamp'])
    if not isinstance(values['type'],str) or not isinstance(values['url'],str) or not re.match(
        rf'^https://www\.tvmaze\.com/episodes/{values["id"]}(?:/|$)', values['url']
    ):
        raise ValueError('Invalid source type or link')
    return values


def validate(observation, selected):
    if observation['attribution']['license_url']!=LICENSE:
        raise ValueError('Missing source license')
    observed=stamp(observation['observed_at'])
    successful={path for path,status in observation['requests'] if status==200}
    source_ids=[source['show_id'] for source in observation['sources']]
    if len(source_ids)!=len(selected) or set(source_ids)!=set(selected):
        raise ValueError('Observation does not cover the verified cohort')
    episodes={}
    for source in observation['sources']:
        show_id=source['show_id']
        if f'/shows/{show_id}/episodes?specials=1' not in successful:
            raise ValueError('Missing complete show-list receipt')
        if not source['episode_rows']:
            raise ValueError('Empty episode list requires source reconciliation')
        for raw in source['episode_rows']:
            row=normalize(raw,show_id)
            if row['id'] in episodes:
                raise ValueError('Episode identity repeated across the observation')
            episodes[row['id']]=row
    return observed,episodes


def stage(db_path,observation,selected, *, independent=False, inspected=None):
    selected=tuple(sorted(selected))
    if not selected or len(selected)>6 or not all(map(positive,selected)) or len(set(selected))!=len(selected):
        raise ValueError('Invalid verified cohort')
    inspected=selected if inspected is None else tuple(inspected)
    if not inspected or len(set(inspected))!=len(inspected) or not set(inspected)<=set(selected):
        raise ValueError('Invalid subset')
    if independent and set(inspected)!=set(selected):
        raise ValueError('Confirmation requires complete reconciliation')
    observed,facts=validate(observation,inspected)
    scope=encode(selected)
    digest=hashlib.sha256(encode(observation).encode()).hexdigest()
    changes=collections.Counter()
    with sqlite3.connect(db_path) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA foreign_keys=ON')
        db.executescript(SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        saved=db.execute('SELECT scope,observed_at,evidence_hash FROM checkpoint WHERE singleton=1').fetchone()
        if not saved and set(inspected)!=set(selected):
            raise ValueError('Missing baseline')
        if saved and saved[0]!=scope:
            raise ValueError('Cohort changed; use a reconciled baseline')
        if saved and observed<=saved[1]:
            if observed==saved[1] and digest!=saved[2]:
                raise ValueError('Same observation time has conflicting evidence')
            return {'seen':len(facts),'changes':{},'skipped':True}
        previous={native:(show,body,absent,retired) for native,show,body,absent,retired in db.execute('SELECT * FROM episode')}
        def pending(native,show,operation,before,after):
            db.execute('''INSERT INTO pending VALUES (?,?,?,?,?,?)
                ON CONFLICT(native) DO UPDATE SET show_id=excluded.show_id, operation=excluded.operation,
                  observation=excluded.observation, facts=excluded.facts''',
                (native,show,operation,observed,before,after))
            affected={show}
            if before is not None:affected.add(json.loads(before)['show_id'])
            db.executemany('INSERT OR IGNORE INTO pending_dependency VALUES (?,?)',
               [(native,parent) for parent in sorted(affected)])
            changes[operation]+=1
        for native,row in facts.items():
            body=encode(row)
            old=previous.get(native)
            if not old or old[1]!=body or old[3] or old[2] is not None:
                db.execute('''INSERT INTO episode(native,show_id,facts) VALUES (?,?,?)
                    ON CONFLICT(native) DO UPDATE SET show_id=excluded.show_id,facts=excluded.facts,
                      first_absent_at=NULL,retired=0''',(native,row['show_id'],body))
            if not old or old[3]:
                pending(native,row['show_id'],'upsert',None,body)
            elif old[1]!=body:
                pending(native,row['show_id'],'upsert',old[1],body)
        for native in previous.keys()-facts.keys():
            show,body,absent,retired=previous[native]
            if retired or show not in inspected:continue
            if absent is None:
                db.execute('UPDATE episode SET first_absent_at=? WHERE native=?',(observed,native))
                changes['suspected_absence']+=1
            elif independent and observed-absent>=3600:
                db.execute('UPDATE episode SET retired=1 WHERE native=?',(native,))
                pending(native,show,'withdraw',body,None)
        db.execute('''INSERT INTO checkpoint VALUES (1,?,?,?)
            ON CONFLICT(singleton) DO UPDATE SET observed_at=excluded.observed_at,evidence_hash=excluded.evidence_hash''',
            (scope,observed,digest))
    return {'seen':len(facts),'changes':dict(changes),'skipped':False}


def drain(db_path, limit=100):
    if type(limit) is not int or not 1<=limit<=100:
        raise ValueError('Publication batch size must be between 1 and 100')
    with sqlite3.connect(db_path) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=FULL')
        db.executescript(SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        batch=db.execute('SELECT native,show_id,operation,facts FROM pending ORDER BY observation,native LIMIT ?',(limit,)).fetchall()
        dirty=set()
        for native,show_id,operation,body in batch:
            prior=db.execute('SELECT show_id,facts FROM published_episode WHERE native=?',(native,)).fetchone()
            if operation=='withdraw':
                if prior is not None:
                    db.execute('DELETE FROM published_episode WHERE native=?',(native,))
            elif prior!=(show_id,body):
                db.execute('''INSERT INTO published_episode VALUES (?,?,?)
                     ON CONFLICT(native) DO UPDATE SET show_id=excluded.show_id,facts=excluded.facts''',
                     (native,show_id,body))
            if prior != (None if operation=='withdraw' else (show_id,body)):
                dirty.update(show for show, in db.execute('SELECT show_id FROM pending_dependency WHERE native=?',(native,)))
                if prior is not None:dirty.add(prior[0])
            db.execute('DELETE FROM pending WHERE native=?',(native,))
        db.executemany('''INSERT INTO show_revision VALUES (?,1)
             ON CONFLICT(show_id) DO UPDATE SET revision=show_revision.revision+1''',[(show,) for show in sorted(dirty)])
    return {'processed':len(batch),'affected_shows':len(dirty)}


def title(value):
    return ' '.join(re.findall(r'\w+',unicodedata.normalize('NFKC',value or '').casefold()))


def overlay(local_rows,source_rows):
    counts=collections.Counter(title(row['title']) for row in local_rows)
    by_title=collections.defaultdict(list)
    for row in source_rows:by_title[title(row['name'])].append(row)
    result=[]
    for canonical in local_rows:
        name=title(canonical['title'])
        candidates=by_title[name]
        if not name or counts[name]!=1 or len(candidates)!=1:continue
        upstream=candidates[0]
        same_position=(canonical['season'],canonical['number'])==(upstream['season'],upstream['number'])
        canonical_day,upstream_day=canonical['airdate'],upstream['airdate']
        if canonical_day and upstream_day and canonical_day!=upstream_day:continue
        if not same_position and not (canonical_day and canonical_day==upstream_day):continue
        fields={field:upstream[field] for field in ('airdate','runtime') if canonical[field] in (None,'') and upstream[field] not in (None,'')}
        if fields:result.append({'season':canonical['season'],'number':canonical['number'],'source_episode_id':upstream['id'],
           'source_url':upstream['url'],'license_url':LICENSE,'supplement':fields})
    return result


def main():
    parser=argparse.ArgumentParser(description='Replay the private TVmaze episode-list observation without upstream access')
    parser.add_argument('journal',type=Path)
    parser.add_argument('cohort',type=Path)
    parser.add_argument('observation',type=Path)
    parser.add_argument('--supplement',type=Path)
    parser.add_argument('--drain-test',action='store_true',help='Publish to the private replay projection in batches of 100')
    args=parser.parse_args()
    cohort=json.loads(args.cohort.read_bytes())
    observation=json.loads(args.observation.read_bytes())
    selected=[row['tvmaze_id'] for row in cohort]
    result=stage(args.journal,observation,selected)
    if args.drain_test or args.supplement:
        total=0
        while (batch:=drain(args.journal))['processed']:
            total+=batch['processed']
        result['private_projection_processed']=total
    if args.supplement:
        with sqlite3.connect(args.journal) as db:
            supplements=[entry for show in cohort for entry in overlay(show['episodes'],
                [json.loads(body) for body, in db.execute('SELECT facts FROM published_episode WHERE show_id=?',(show['tvmaze_id'],))])]
        with args.supplement.open('x') as out:
            out.write(encode(supplements)+'\n')
        result['supplement_rows']=len(supplements)
    print(encode(result))


if __name__=='__main__':
    main()

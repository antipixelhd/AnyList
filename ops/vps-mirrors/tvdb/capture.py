"""Private TheTVDB update journal and typed title inventory."""
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import fcntl
import json
from pathlib import Path
import sqlite3
import sys
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
BASE = 'https://api4.thetvdb.com/v4'
TITLE_KINDS = ('movies', 'series')
UPDATE_KINDS = (*TITLE_KINDS, 'seasons', 'episodes', 'artwork', 'companies', 'genres',
                'people', 'seriespeople', 'sourcetypes', 'translatedmovies',
                'translatedseries', 'translatedseasons', 'translatedepisodes')



BASE_FIELDS = frozenset('id name slug image year firstAired lastAired runtime genres originalCountry '
                        'originalLanguage status overview nameTranslations overviewTranslations '
                        'lastUpdated averageRuntime score aliases isAdult'.split())


def integer(value, minimum=1):
    return type(value) is int and value >= minimum


def setup(path):
    db = sqlite3.connect(path)
    db.executescript('''
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS cursor (
          lane TEXT PRIMARY KEY, anchor INTEGER NOT NULL, page INTEGER NOT NULL, done INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events (
          kind TEXT NOT NULL, id INTEGER NOT NULL, stamp INTEGER NOT NULL, action INTEGER NOT NULL,
          merge_kind TEXT NOT NULL, merge_id INTEGER NOT NULL, parent_id INTEGER NOT NULL,
          PRIMARY KEY(kind,id,stamp,action,merge_kind,merge_id,parent_id)
        );
        CREATE TABLE IF NOT EXISTS ids (
          kind TEXT NOT NULL, id INTEGER NOT NULL, PRIMARY KEY(kind,id)
        );
        CREATE TABLE IF NOT EXISTS feed (
          id INTEGER PRIMARY KEY CHECK(id=1), window_through INTEGER NOT NULL, committed_through INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS estimates (
          kind TEXT PRIMARY KEY, target INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS title_facts (
          kind TEXT NOT NULL, id INTEGER NOT NULL, facts TEXT NOT NULL, PRIMARY KEY(kind,id)
        );
    ''')
    return db


def open_cursors(db, anchor):
    with db:
        initial = db.execute("SELECT min(anchor) FROM cursor WHERE lane IN ('movies','series')").fetchone()[0]
        anchor = initial if initial is not None else anchor
        db.executemany('INSERT OR IGNORE INTO cursor VALUES (?,?,0,0)',
                       [(f'update:{kind}', anchor) for kind in UPDATE_KINDS] +
                       [(kind, anchor) for kind in TITLE_KINDS])



def rotate_feed(db, now):
    """Advance the watermark only after all four typed lanes finish."""
    with db:
        db.execute('BEGIN IMMEDIATE')
        anchor = db.execute("SELECT min(anchor) FROM cursor WHERE lane LIKE 'update:%'").fetchone()[0]
        if anchor is None:
            raise ValueError('Missing feed cursors')
        db.execute('INSERT OR IGNORE INTO feed VALUES(1,?,0)', (anchor + 240,))
        window, committed = db.execute('SELECT window_through,committed_through FROM feed').fetchone()
        remaining = db.execute("SELECT count(*) FROM cursor WHERE lane LIKE 'update:%' AND done=0").fetchone()[0]
        if remaining:
            return
        if committed < window:
            db.execute('UPDATE feed SET committed_through=? WHERE id=1', (window,))
            committed = window
        if now - committed < 600:
            return
        if now - committed >= 89 * 86400:
            raise ValueError('Feed window expired. A fresh inventory is required')
        db.execute("UPDATE cursor SET anchor=?,page=0,done=0 WHERE lane LIKE 'update:%'", (max(0, committed - 600),))
        db.execute('UPDATE feed SET window_through=? WHERE id=1', (now - 60,))


def save(db, lane, anchor, page, body):
    if not isinstance(body, dict) or body.get('status') != 'success' or not isinstance(body.get('data'), list):
        raise ValueError('Malformed source page')
    links = body.get('links')
    if not isinstance(links, dict) or 'next' not in links:
        raise ValueError('Missing source paging evidence')
    next_page = links['next']
    if next_page is not None:
        if not isinstance(next_page, str):
            raise ValueError('Malformed source continuation')
        parsed = urlsplit(next_page)
        if ((parsed.netloc and (parsed.scheme != 'https' or parsed.netloc != 'api4.thetvdb.com'))
                or parse_qs(parsed.query).get('page') != [str(page + 1)]):
            raise ValueError('Discontinuous source continuation')
        if not body['data']:
            raise ValueError('Source returned an empty nonterminal page')
    with db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT anchor,page,done FROM cursor WHERE lane=?', (lane,)).fetchone() != (anchor, page, 0):
            raise ValueError('Source cursor changed during request')
        for row in body['data']:
            if not isinstance(row, dict):
                raise ValueError('Malformed source item')
            if lane.startswith('update:'):
                kind = lane.removeprefix('update:')
                native, stamp, action = row.get('recordId'), row.get('timeStamp'), row.get('methodInt')
                merge_kind, merge_id = row.get('mergeToType') or '', row.get('mergeToId') or 0
                parent = row.get('seriesId') or 0
                if (not integer(native) or not integer(stamp, anchor) or not integer(action)
                        or action not in (1, 2, 3) or not isinstance(merge_kind, str)
                        or not integer(merge_id, 0) or not integer(parent, 0) or bool(merge_id) != bool(merge_kind)):
                    raise ValueError('Invalid source change')
                db.execute('INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?)',
                           (kind,native,stamp,action,merge_kind,merge_id,parent))
            else:
                native = row.get('id')
                if not integer(native):
                    raise ValueError('Invalid title identity')
                kind = lane.removeprefix('repair:')
                db.execute('INSERT OR IGNORE INTO ids VALUES (?,?)', (kind,native))
                facts = json.dumps({key: value for key, value in row.items() if key in BASE_FIELDS},
                                   ensure_ascii=False, sort_keys=True, separators=(',', ':'))
                db.execute('INSERT INTO title_facts VALUES (?,?,?) ON CONFLICT(kind,id) DO UPDATE SET facts=excluded.facts',
                           (kind, native, facts))
        target = links.get('total_items')
        if lane in UPDATE_KINDS[:2] and integer(target):
            db.execute('INSERT INTO estimates VALUES (?,?) ON CONFLICT(kind) DO UPDATE SET target=excluded.target',
                       (lane, target))
        db.execute('UPDATE cursor SET page=?,done=? WHERE lane=?', (page + 1, int(next_page is None), lane))


def admit_repairs(db):
    # The first controlled window stored only typed IDs. A paginated reread can
    # fill them using hundreds of requests fewer than individual record reads.
    # An ID absent from this reread remains unresolved.
    with db:
        for kind in TITLE_KINDS:
            prior = db.execute('SELECT anchor,done FROM cursor WHERE lane=?', (kind,)).fetchone()
            if prior is None or not prior[1]:
                continue
            missing = db.execute('SELECT 1 FROM ids AS i WHERE i.kind=? AND NOT EXISTS '
                                 '(SELECT 1 FROM title_facts AS f WHERE f.kind=i.kind AND f.id=i.id) LIMIT 1',
                                 (kind,)).fetchone()
            if missing:
                db.execute('INSERT OR IGNORE INTO cursor VALUES (?,?,0,0)', (f'repair:{kind}', prior[0]))


def select_lane(db):
    current = db.execute("SELECT lane,anchor,page FROM cursor WHERE done=0 "
                         "ORDER BY (lane LIKE 'update:%') DESC,page,lane LIMIT 1").fetchone()
    if current is None:
        admit_repairs(db)
        current = db.execute("SELECT lane,anchor,page FROM cursor WHERE done=0 ORDER BY page,lane LIMIT 1").fetchone()
    if current is not None and current[0].startswith('repair:'):
        kind = current[0].removeprefix('repair:')
        missing = db.execute('SELECT 1 FROM ids AS i WHERE i.kind=? AND NOT EXISTS '
                             '(SELECT 1 FROM title_facts AS f WHERE f.kind=i.kind AND f.id=i.id) LIMIT 1',
                             (kind,)).fetchone()
        if not missing:
            with db:
                db.execute('UPDATE cursor SET done=1 WHERE lane=?', (current[0],))
            return db.execute('SELECT lane,anchor,page FROM cursor WHERE done=0 ORDER BY page,lane LIMIT 1').fetchone()
    return current


def status(db, phase):
    dest = ROOT.parent / 'progress-web-v1/worker-status/tvdb.json'
    tmp = dest.with_suffix('.tmp')
    facts = dict(phase=phase, reason='tvdb_inventory', available=0,
                 staged=db.execute('SELECT count(*) FROM ids').fetchone()[0],
                 pending=db.execute('SELECT count(*) FROM events').fetchone()[0],
                 updated_at=datetime.now(timezone.utc).isoformat())
    facts['base_facts_staged'] = db.execute('SELECT count(*) FROM title_facts').fetchone()[0]
    lanes, target = db.execute('SELECT count(*),sum(target) FROM estimates').fetchone()
    if lanes == len(TITLE_KINDS) and target >= facts['staged']:
        facts['target'] = target
    tmp.write_text(json.dumps(facts))
    tmp.replace(dest)
    print(json.dumps(facts), flush=True)


def pull(db, duration):
    import httpx
    import os

    key = os.environ.get('TVDB_API_KEY')
    if not key:
        raise ValueError('Missing project key')
    deadline = time.monotonic() + duration
    opens = time.monotonic()
    starts = []
    cooldown = ROOT / 'retry-after'
    if cooldown.exists() and time.time() < float(cooldown.read_text()):
        raise ValueError('TheTVDB cooldown remains active')
    with httpx.Client(timeout=12, base_url=BASE, headers={'Accept': 'application/json'}) as client:
        def request(method, path, **kwargs):
            nonlocal opens
            time.sleep(max(0, opens - time.monotonic()))
            dispatched = time.monotonic()
            starts.append(dispatched)
            opens = dispatched + 1.05
            response = client.request(method, path, **kwargs)
            if response.status_code == 429:
                header = response.headers.get('Retry-After', '60')
                try:
                    wait = float(header) if header.isnumeric() else parsedate_to_datetime(header).timestamp() - time.time()
                except (TypeError, ValueError, OverflowError):
                    wait = 60
                cooldown.write_text(str(time.time() + max(60, wait)))
            if response.status_code != 200:
                print(f'TheTVDB {method} {path}: HTTP {response.status_code}', flush=True)
                raise ValueError('Source request denied or unavailable')
            return response.json()

        # The server project key must work without any subscriber credential.
        login = request('POST', '/login', json={'apikey': key})
        token = (login.get('data') or {}).get('token')
        if not isinstance(token, str) or not token:
            raise ValueError('Invalid project login')
        print('TheTVDB key-only login returned HTTP 200', flush=True)
        client.headers['Authorization'] = f'Bearer {token}'
        open_cursors(db, int(time.time()) - 300)
        heartbeat = 0
        phase = 'paused'
        while time.monotonic() < deadline:
            rotate_feed(db, int(time.time()))
            current = select_lane(db)
            if current is None:
                phase = 'staged'
                break
            lane, anchor, page_no = current
            if lane.startswith('update:'):
                result = request('GET','/updates',params=dict(since=anchor,type=lane.removeprefix('update:'),page=page_no))
            else:
                result = request('GET','/' + lane.removeprefix('repair:'),params=dict(page=page_no))
            save(db, lane, anchor, page_no, result)
            if time.monotonic() >= heartbeat:
                status(db, 'scanning')
                heartbeat = time.monotonic() + 15
        status(db, phase)
        print(json.dumps(dict(tvdb_http_starts=len(starts), min_gap_ms=round(1000 * min(
            (later-earlier for earlier,later in zip(starts, starts[1:])), default=0)),
            inventory_done=not bool(db.execute("SELECT count(*) FROM cursor WHERE lane IN ('movies','series') AND done=0").fetchone()[0]))),
            flush=True)


if __name__ == '__main__':
    duration = int(sys.argv[1]) if len(sys.argv) > 1 else 120
    if not 1 <= duration <= 3600:
        raise SystemExit('Invalid quiet window')
    with (ROOT / 'worker.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(setup(ROOT / 'capture.sqlite3')) as db:
            try:
                pull(db, duration)
            except Exception as error:
                status(db, 'failed')
                print('TheTVDB staging stopped:', type(error).__name__, str(error) if type(error) is ValueError else '', flush=True)
                raise SystemExit(1) from None

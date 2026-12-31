import argparse
import json
import sqlite3
import time
from pathlib import Path

SCHEMA = '''
CREATE TABLE IF NOT EXISTS capture (
  id INTEGER PRIMARY KEY CHECK(id=1),
  covered_through INTEGER NOT NULL,
  scope TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_show (
  show_id INTEGER PRIMARY KEY,
  source_stamp INTEGER NOT NULL
);
'''
OVERLAP = 3 * 3600
CACHE_DELAY = 3600
DAY = 86400


def positive(value):
    return type(value) is int and value > 0


def capture(path, updates, scope, request_started, *, source_now=None):
    if not isinstance(updates, dict) or not updates or any(
        not key.isascii() or not key.isdecimal() or str(int(key)) != key
        or not positive(int(key)) or not positive(stamp)
        for key, stamp in updates.items()
    ):
        raise ValueError('Malformed show updates')
    if not scope or not all(positive(show) for show in scope):
        raise ValueError('A verified pilot show scope is required')
    source_now = int(time.time()) if source_now is None else source_now
    if not positive(request_started) or not request_started <= source_now:
        raise ValueError('Invalid poll timestamp')
    covered_through = request_started - CACHE_DELAY
    selected = tuple(sorted(set(scope)))
    scope_key = json.dumps(selected)
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.executescript(SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        state = db.execute('SELECT covered_through, scope FROM capture WHERE id=1').fetchone()
        if state and state[1] != scope_key:
            raise ValueError('Pilot show scope changed; reconcile and open a new baseline')
        if state and covered_through <= state[0]:
            return 0
        if state and state[0] - OVERLAP < request_started - DAY:
            raise ValueError('Gap exceeds day feed; reconcile pilot shows before moving the cursor')
        first = state[0] - OVERLAP if state else request_started - DAY
        changes = []
        for show in selected:
            stamp = updates.get(str(show))
            if stamp is not None and first <= stamp <= covered_through:
                changes.append((show, stamp))
        before = db.total_changes
        db.executemany('''
            INSERT INTO pending_show VALUES (?, ?)
            ON CONFLICT(show_id) DO UPDATE SET source_stamp=excluded.source_stamp
            WHERE excluded.source_stamp > pending_show.source_stamp
        ''', changes)
        count = db.total_changes - before
        # The cursor and queued shows become visible together.
        db.execute('''
            INSERT INTO capture VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET covered_through=excluded.covered_through
        ''', (covered_through, scope_key))
        return count


def main():
    parser = argparse.ArgumentParser(description='Stage a validated TVmaze day-feed snapshot; offline only')
    parser.add_argument('journal', type=Path)
    parser.add_argument('snapshot', type=Path)
    parser.add_argument('--started', type=int, required=True)
    parser.add_argument('--show', type=int, action='append', required=True)
    args = parser.parse_args()
    with args.snapshot.open() as stream:
        updates = json.load(stream)
    print(json.dumps({'pending_changed': capture(args.journal, updates, args.show, args.started)}))


if __name__ == '__main__':
    main()

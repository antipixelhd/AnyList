import hashlib
import json
import sqlite3
from datetime import date
from pathlib import Path

MAX_PENDING=250_000
OPERATIONS=('added','candidate_absence','policy_flags_changed')
TYPES=('movie','tv_series')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS receipt (
    export_day TEXT PRIMARY KEY, prior_day TEXT NOT NULL, sha256 TEXT NOT NULL, records INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pending (
    export_day TEXT NOT NULL, media_type TEXT NOT NULL, native INTEGER NOT NULL, operation TEXT NOT NULL,
    PRIMARY KEY(export_day,media_type,native)
) WITHOUT ROWID;
'''


def file_hash(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def enqueue(path, delta_root):
    manifest=json.loads((delta_root/'manifest.json').read_text())
    prior,current=(date.fromisoformat(manifest[part]).isoformat() for part in ('prior','current'))
    if current<=prior:
        raise ValueError('Inventory comparison must advance the date')
    digest=manifest['sha256']
    payload=delta_root/'membership.sqlite3'
    if file_hash(payload)!=digest:
        raise ValueError('Inventory delta checksum mismatch')
    with sqlite3.connect(path,uri=True) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.executescript(SCHEMA)
        db.execute('ATTACH DATABASE ? AS delta',(payload.as_uri()+'?mode=ro',))
        db.execute('BEGIN IMMEDIATE')
        if (receipt:=db.execute('SELECT prior_day,sha256 FROM receipt WHERE export_day=?',(current,)).fetchone()) is not None:
            if receipt!=(prior,digest):
                raise ValueError('Inventory date already queued with different evidence')
            return 0
        checkpoint=db.execute('SELECT max(export_day) FROM receipt').fetchone()[0]
        if checkpoint is not None and prior!=checkpoint:
            raise ValueError('Inventory checkpoint gap requires replay')
        rows={}
        for operation,kind,count in db.execute('SELECT operation,media_type,count(*) FROM delta.changes GROUP BY 1,2'):
            if operation not in OPERATIONS or kind not in TYPES:
                raise ValueError('Unexpected inventory delta scope')
            rows.setdefault(operation,{})[kind]=count
        if rows!=manifest['changes']:
            raise ValueError('Inventory delta row counts do not match')
        total=sum(count for group in rows.values() for count in group.values())
        queued=db.execute('SELECT count(*) FROM pending').fetchone()[0]
        if queued+total>MAX_PENDING:
            raise ValueError('Inventory outbox capacity reached')
        invalid=db.execute("SELECT 1 FROM delta.changes WHERE typeof(native)<>'integer' OR native<=0 LIMIT 1").fetchone()
        if invalid:
            raise ValueError('Invalid typed inventory identity')
        db.execute('INSERT INTO pending SELECT ?,media_type,native,operation FROM delta.changes',(current,))
        db.execute('INSERT INTO receipt VALUES (?,?,?,?)',(current,prior,digest,total))
        return total


def pending_count(path):
    if not path.exists():
        return 0
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as db:
        return db.execute('SELECT count(*) FROM pending').fetchone()[0]


def enqueue_retained(root):
    path=root/'outbox.sqlite3'
    dirs=sorted(folder for folder in root.iterdir() if folder.is_dir()
        and folder.name.startswith('delta-') and (folder/'membership.sqlite3').is_file()
        and (folder/'manifest.json').is_file())
    return sum(enqueue(path, folder) for folder in dirs)

"""Authenticated, durable source-key receipts. No provider HTTP or publication."""
import hmac, asyncio, staging, re
import json
from pathlib import Path
import sqlite3
import time
from contextlib import closing
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response
from starlette.routing import Route

TYPES = frozenset('games covers artworks screenshots alternative_names game_localizations game_types game_statuses release_dates date_formats platforms platform_families genres themes age_ratings external_games external_game_sources websites involved_companies companies characters collections franchises'.split())
ACTIONS = frozenset(('create','update','delete'))
LIMIT = 1024*1024
BASE = Path('/var/lib/anylist-igdb-inbox')


def initialize(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript('''
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=FULL;
        CREATE TABLE IF NOT EXISTS work(
            endpoint TEXT, native INTEGER, revision INTEGER NOT NULL,
            first_at INTEGER NOT NULL, latest_at INTEGER NOT NULL,
            operations INTEGER NOT NULL, receipts INTEGER NOT NULL,
            PRIMARY KEY(endpoint,native));
        CREATE INDEX IF NOT EXISTS age ON work(first_at);
        CREATE TABLE IF NOT EXISTS hints(
            endpoint TEXT, native INTEGER, game INTEGER, PRIMARY KEY(endpoint,native,game),
            FOREIGN KEY(endpoint,native) REFERENCES work(endpoint,native) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS clock (seq INTEGER PRIMARY KEY CHECK(seq=1), revision INTEGER NOT NULL);
        INSERT OR IGNORE INTO clock VALUES(1,0);
        ''')


def accept(path,endpoint,operation,native,hints,row):
    with closing(sqlite3.connect(path,timeout=2)) as db, db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        now=time.time_ns()//1000000
        revision=db.execute('UPDATE clock SET revision=revision+1 RETURNING revision').fetchone()[0]
        db.execute('''INSERT INTO work VALUES(?,?,?,?,?,?,1) ON CONFLICT(endpoint,native) DO UPDATE SET
            revision=excluded.revision,latest_at=excluded.latest_at,
            operations=work.operations|excluded.operations,receipts=work.receipts+1''',
            (endpoint,native,revision,now,now,{'create':1,'update':2,'delete':4}[operation]))
        db.executemany('INSERT OR IGNORE INTO hints VALUES(?,?,?)',[(endpoint,native,g) for g in hints])
        staging.record(db,endpoint,operation,native,revision,now,row)
    return revision


def finish(path,key,revision):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('PRAGMA foreign_keys=ON')
        return db.execute('DELETE FROM work WHERE endpoint=? AND native=? AND revision=?',(*key,revision)).rowcount


def positive(value):
    return type(value) is int and 0<value<2**63


def build(path,secret):
    if len(secret)<32:
        raise ValueError('secret not configured')
    initialize(path)
    with closing(sqlite3.connect(path)) as db:
        staging.prepare(db)
    wake=asyncio.Event()
    async def receive(request):
        headers=request.headers
        if (len(headers.getlist('x-secret'))!=1 or not hmac.compare_digest(
                headers['x-secret'].encode('latin1'),secret) or headers.get('user-agent')!='IGDB-Webhook-Bot'):
            return Response(status_code=401)
        endpoint=request.path_params['endpoint']
        operation=request.path_params['operation']
        reported=re.sub(r'[_ -]','',headers.get('x-endpoint','').lower())
        expected=endpoint.replace('_','')
        if (endpoint not in TYPES or operation not in ACTIONS or
                reported not in (expected,expected.removesuffix('s'),expected[:-3]+'y' if expected.endswith('ies') else expected) or headers.get('x-operation','').lower()!=operation):
            print('rejected header',endpoint if endpoint in TYPES else 'invalid',reported[:40] if reported.isalpha() else 'other',flush=True)
            return Response(status_code=400)
        data=bytearray()
        async for part in request.stream():
            if len(data)+len(part)>LIMIT:
                return Response(status_code=413)
            data.extend(part)
        try:
            row=json.loads(data)
            native=row['id']
            if operation=='delete' and isinstance(native,str) and native.isascii() and native.isdecimal():
                native=int(native)
            if not positive(native):
                raise ValueError
        except (ValueError,TypeError,KeyError,RecursionError):
            print('invalid payload',endpoint,operation,flush=True)
            return Response(status_code=400)
        hints={row[k] for k in ('game','parent_game','version_parent') if positive(row.get(k))}
        if isinstance(row.get('games'),list):
            hints.update(g for g in row['games'][:256] if positive(g))
        try:
            await run_in_threadpool(accept,path,endpoint,operation,native,hints,row)
            wake.set()
        except ValueError:
            return Response(status_code=400)
        except sqlite3.Error:
            print('storage failure',flush=True)
            return Response(status_code=503)
        return Response(status_code=200)
    return Starlette(lifespan=staging.lifetime(path,wake),routes=[Route('/hooks/igdb/{endpoint}/{operation}',receive,methods=['POST'])])


def factory():
    return build(BASE/'receipts.db',(BASE/'secret').read_bytes().strip())

"""Build the local IGDB edition and store index, then publish unclaimed Steam bindings."""
import argparse
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from core.game_types import igdb_game_class, INDEPENDENT, mobile_only
from core.igdb_publication import Evidence

INDEX = Path('/run/anylist/igdb-links.sqlite3')
HOME = Path('/var/lib/anylist-igdb-inbox')
CAPTURE = Path('/var/lib/anylist-mirror/shared/igdb-capture.sqlite3')


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def build(out, capture, state, inbox):
    """Use one consistent receipt snapshot. Never infer a parent from a title."""
    out.executescript("""
        CREATE TABLE links(id INTEGER PRIMARY KEY, name TEXT NOT NULL, parent INTEGER);
        CREATE TABLE apps(id INTEGER PRIMARY KEY, app TEXT NOT NULL);
    """)
    evidence = Evidence(state, inbox)
    pending = {key for table in ('work', 'source_change')
               for key, in inbox.execute(f"SELECT native FROM {table} WHERE endpoint='games'")}
    verify = set()
    for key, reason in inbox.execute("SELECT native,reason FROM unresolved WHERE endpoint='games'"):
        # Admission is per deployment. A queue marker must not suppress a
        # verified standalone app after another deployment admits the work.
        if reason == 'new_game_hold':
            continue
        if reason in ('verify_membership', 'verify_cover'):
            verify.add(key)
        else:
            pending.add(key)
    changed = {key for key, in inbox.execute("SELECT native FROM observation WHERE endpoint='games'")}

    def add(native, raw, game):
        if native in pending:
            return
        current = game or raw
        kind = igdb_game_class(current)
        parent = current.get('version_parent')
        # An unrelated cover or membership review cannot invalidate an explicit
        # version parent independently confirmed by both sources.
        if native in verify and (not game or not raw or raw.get('version_parent') != parent
                                 or igdb_game_class(raw) != kind):
            return
        name = current.get('name')
        if not name or kind == 'unknown':
            return
        if kind not in INDEPENDENT:
            out.execute('INSERT INTO links VALUES(?,?,NULL)', (native, name))
        elif parent:
            if type(parent) is int and parent > 0 and parent != native and not mobile_only(current):
                out.execute('INSERT INTO links VALUES(?,?,?)', (native, name, parent))
        elif kind not in ('port', 'bundle'):
            apps = evidence.bindings(native, game, raw)
            if len(apps) == 1:
                out.execute('INSERT INTO apps VALUES(?,?)', (native, apps.pop()))

    for native, facts in capture.execute('SELECT id,facts FROM games'):
        if native in changed:
            changed.remove(native)
            row = inbox.execute("SELECT data FROM observation WHERE endpoint='games' AND native=? AND NOT blocked AND scope!='excluded'",
                                (native,)).fetchone()
            if row:
                add(native, json.loads(facts), json.loads(row[0]))
        else:
            add(native, json.loads(facts), {})
    for native in changed:
        row = inbox.execute("SELECT data FROM observation WHERE endpoint='games' AND native=? AND NOT blocked AND scope!='excluded'",
                            (native,)).fetchone()
        if row:
            add(native, {}, json.loads(row[0]))
    out.commit()


def generate():
    target = HOME / 'igdb-links.sqlite3'
    tmp = target.with_suffix('.tmp')
    tmp.unlink(missing_ok=True)
    with closing(readonly(CAPTURE)) as capture, closing(readonly(HOME / 'gallery-state.db')) as state, \
            closing(readonly(HOME / 'receipts.db')) as inbox, closing(sqlite3.connect(tmp)) as out:
        state.execute('BEGIN')
        inbox.execute('BEGIN')
        signature = state.execute("SELECT value FROM progress WHERE name='capture'").fetchone()
        if signature != (str(CAPTURE.stat().st_mtime_ns),):
            raise RuntimeError('Waiting for gallery index to match IGDB capture')
        build(out, capture, state, inbox)
        print('editions, excluded:', out.execute('SELECT count(parent),count(*)-count(parent) FROM links').fetchone())
    tmp.replace(target)


async def publish_apps(index, apply):
    from collections import Counter
    from db import AsyncSessionLocal
    from sqlalchemy import select
    from models.catalogue import CatalogueIdentity as I
    from scripts.publish_igdb_media import publish

    stats = Counter()
    with closing(readonly(index)) as source:
        cursor = source.execute('SELECT id,app FROM apps')
        while rows := cursor.fetchmany(512):
            async with AsyncSessionLocal() as db:
                owned = set(await db.scalars(select(I.external_id).where(
                    I.namespace == 'steam.app', I.external_id.in_([app for _, app in rows]))))
            missing = [(str(native), app) for native, app in rows if app not in owned]
            for start in range(0, len(missing), 64):
                async with AsyncSessionLocal() as db, db.begin():
                    stats.update(await publish(db, {k: ({}, {v}) for k, v in missing[start:start + 64]}, apply))
            await asyncio.sleep(.05)
    print(dict(stats))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build', action='store_true')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.build:
        generate()
    else:
        asyncio.run(publish_apps(INDEX, args.apply))

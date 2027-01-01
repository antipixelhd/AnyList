"""Beta mirror publisher. Run with python -m scripts.publish_igdb_media [--apply]."""

import argparse
import asyncio
import json
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.dialects.postgresql import insert

from core import catalogue
from core.game_edition_publication import edition_links, publish_editions
from core.game_edition_sources import local_bundle_links, publish_bundle_sources
from core.game_types import EDITION_FIELDS
from core.igdb_publication import Evidence, index_capture, publication
from db import AsyncSessionLocal
from models.catalogue import CatalogueEntity as E, CatalogueIdentity as I

HOME = Path("/var/lib/anylist-igdb-inbox")
CAPTURE = Path("/var/lib/anylist-mirror/shared/igdb-capture.sqlite3")
SIZE = 128


async def publish(db, rows, apply):
    stats = Counter()
    if not rows:
        return stats
    if apply:
        await db.execute(text("SET LOCAL lock_timeout='1500ms'"))
        await catalogue.write_lock(db)
    query = (
        select(E, I.external_id)
        .join(I, I.entity_id == E.id)
        .where(
            I.namespace == "igdb.game", I.external_id.in_(list(rows)), E.kind == "game"
        )
        .order_by(E.id)
    )
    if apply:
        query = query.with_for_update(of=E)
    works = (await db.execute(query)).all()
    existing = set(
        await db.scalars(
            select(I.entity_id).where(
                I.namespace == "steam.app",
                I.entity_id.in_([work.id for work, _ in works]),
            )
        )
    )
    apps = {app for _, candidates in rows.values() for app in candidates}
    owned = (
        dict(
            (
                await db.execute(
                    select(I.external_id, I.entity_id).where(
                        I.namespace == "steam.app", I.external_id.in_(apps)
                    )
                )
            ).all()
        )
        if apps
        else {}
    )
    bindings = []
    changes = []
    for work, native in works:
        old = work.attributes or {}
        if str(old.get("igdb_id") or native) != native:
            stats["alias"] += 1
            continue
        patch, apps = publication(work, *rows[native])
        if patch:
            stats["gallery_updates"] += 1
            changes.append(
                dict(
                    id=work.id,
                    patch=patch,
                    sources={"attributes." + k: "igdb" for k in patch},
                )
            )
        if work.id in existing or len(apps) > 1:
            if apps - owned.keys():
                stats["review"] += 1
            continue
        for app in apps:
            if app in owned:
                if owned[app] != work.id:
                    stats["conflict"] += 1
                continue
            owned[app] = work.id
            bindings.append(
                dict(
                    entity_id=work.id,
                    namespace="steam.app",
                    external_id=app,
                    source="igdb",
                    evidence={
                        "cross_reference": {
                            "namespace": "igdb.game",
                            "external_id": native,
                        }
                    },
                )
            )
    stats["bindings"] += len(bindings)
    if apply and changes:
        await db.execute(
            text("""UPDATE catalogue_entities AS e
            SET attributes=e.attributes || x.patch, field_sources=e.field_sources || x.sources,
                updated_at=timezone('utc',now())
            FROM jsonb_to_recordset(CAST(:data AS jsonb)) AS x(id integer, patch jsonb, sources jsonb)
            WHERE e.id=x.id"""),
            {"data": json.dumps(changes)},
        )
    if apply and bindings:
        await db.execute(
            insert(I)
            .values(bindings)
            .on_conflict_do_nothing(constraint="uq_catalogue_identity")
        )
    return stats


def cursor(state, key):
    row = state.execute("SELECT value FROM progress WHERE name=?", (key,)).fetchone()
    return int(row[0]) if row else 0


def save(state, key, value):
    with state:
        state.execute("INSERT OR REPLACE INTO progress VALUES(?,?)", (key, str(value)))


async def run(state, capture, inbox, args):
    async with AsyncSessionLocal() as db:
        if await db.scalar(text("select current_database()")) != "anylist_preview_beta":
            raise ValueError("Wrong database")
    if args.editions:
        if args.apply and "editions" in os.getenv("MIRROR_STREAMS", "").split(","):
            raise ValueError("Edition writes delegated to mirror importer")
        # Revisit existing independent works without advancing gallery/identity cursors.
        async with AsyncSessionLocal() as db:
            ids = list(await db.scalars(select(I.external_id).join(E, E.id == I.entity_id).where(
                I.namespace == 'igdb.game', E.kind == 'game',
                E.attributes['game_class'].astext.in_(tuple(EDITION_FIELDS.values())))))
        stats = Counter()
        for start in range(0, len(ids), SIZE):
            inbox.execute('BEGIN')
            try:
                links = edition_links(capture, inbox, map(int, ids[start:start + SIZE]), children_only=True)
            finally:
                inbox.rollback()
            async with AsyncSessionLocal() as db, db.begin():
                stats.update(await publish_editions(db, links, args.apply))
            await asyncio.sleep(.025)
        print(dict(stats), flush=True)
        return
    index_capture(state, capture, str(CAPTURE.stat().st_mtime_ns))
    if args.apply and {"gallery", "steam", "editions", "bundles"} <= set(os.getenv("MIRROR_STREAMS", "").split(",")):
        # Keep the capture binding index for the separate legacy link job.
        # Leave impact and identity cursors untouched while all writes are delegated.
        return
    if args.apply and not cursor(state, "started"):
        save(
            state,
            "epoch",
            inbox.execute("SELECT coalesce(max(epoch),0) FROM impact").fetchone()[0],
        )
        save(state, "started", 1)
    stats = Counter()
    deadline = time.monotonic() + args.seconds
    # Freeze dependency and parent evidence together. Re-open between short runs
    # so the WAL can checkpoint and subsequent webhook epochs remain eligible.
    inbox.execute("BEGIN")
    evidence = Evidence(state, inbox)

    async def batch(ids):
        inputs = {}
        delegated = os.getenv("MIRROR_STREAMS", "").split(",")
        for gid in ids:
            row = capture.execute(
                "SELECT facts FROM games WHERE id=?", (gid,)
            ).fetchone()
            attrs, apps = evidence.project(gid, json.loads(row[0]) if row else {})
            inputs[str(gid)] = ({} if "gallery" in delegated else attrs,
                                set() if "steam" in delegated else apps)
        links = {} if "editions" in delegated else edition_links(capture, inbox, ids)
        bundle_links = {} if "bundles" in delegated else local_bundle_links(capture, inbox, ids)
        for attempt in range(3):
            try:
                async with AsyncSessionLocal() as db, db.begin():
                    stats.update(await publish(db, inputs, args.apply))
                    stats.update(await publish_editions(db, links, args.apply))
                    stats.update(await publish_bundle_sources(db, bundle_links, args.apply))
                break
            except DBAPIError as exc:
                if (
                    attempt == 2
                    or getattr(getattr(exc, "orig", None), "sqlstate", None) != "55P03"
                ):
                    raise
                await asyncio.sleep(0.8 * (attempt + 1))
        stats["checked"] += len(inputs)

    if args.tracked:
        async with AsyncSessionLocal() as db:
            ids = list(
                await db.scalars(
                    text("""SELECT DISTINCT i.external_id::bigint
                FROM game_entries g JOIN catalogue_identities i ON i.entity_id=g.work_id
                WHERE i.namespace='igdb.game'""")
                )
            )
        for start in range(0, len(ids), SIZE):
            await batch(ids[start : start + SIZE])
        print(dict(stats), flush=True)
        return
    epoch, last = cursor(state, "epoch"), cursor(state, "last")
    events = inbox.execute(
        """SELECT epoch,game FROM impact WHERE (epoch,game)>(?,?)
        ORDER BY epoch,game LIMIT 2048""",
        (epoch, last),
    ).fetchall()
    for start in range(0, len(events), SIZE):
        group = events[start : start + SIZE]
        await batch([gid for _, gid in group])
        if args.apply:
            with state:
                state.executemany(
                    "INSERT OR REPLACE INTO progress VALUES(?,?)",
                    zip(("epoch", "last"), map(str, group[-1])),
                )
    # Identity creation is independent of webhook arrival, including imports which
    # attach an IGDB identity to a previously created catalogue entity.
    after = cursor(state, "identity")
    while time.monotonic() < deadline:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(I.id, I.external_id)
                    .where(I.namespace == "igdb.game", I.id > after)
                    .order_by(I.id)
                    .limit(SIZE)
                )
            ).all()
        if not rows:
            stats["caught_up"] = 1
            break
        await batch([int(native) for _, native in rows])
        after = rows[-1][0]
        if args.apply:
            save(state, "identity", after)
        await asyncio.sleep(0.025)
    print(dict(stats), "identity", after, flush=True)


def main():
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--tracked", action="store_true")
    parser.add_argument("--editions", action="store_true", help="Backfill edition links only")
    parser.add_argument("--seconds", default=25, type=int)
    args = parser.parse_args()
    with (
        (HOME / "gallery.lock").open("a") as lock,
        closing(sqlite3.connect(HOME / "gallery-state.db")) as state,
        closing(sqlite3.connect(CAPTURE.as_uri() + "?mode=ro", uri=True)) as capture,
        closing(
            sqlite3.connect((HOME / "receipts.db").as_uri() + "?mode=ro", uri=True)
        ) as inbox,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        asyncio.run(run(state, capture, inbox, args))


if __name__ == "__main__":
    main()

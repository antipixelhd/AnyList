"""One private impact ledger per destination. Shared evidence is always read-only."""
import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

INBOX = Path("/var/lib/anylist-igdb-inbox/receipts.db")
BETA = "anylist_preview_beta"


def attach(db, inbox):
    db.execute("ATTACH ? AS incoming", (inbox.as_uri() + "?mode=ro",))


def initialize(db, inbox, database, *, migrate=False):
    if migrate and database != BETA:
        raise ValueError("Only beta owns the legacy receipts")
    # Explicit initialization only. Never silently recreate state on a restart.
    attach(db, inbox)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE subscriber(database_name TEXT PRIMARY KEY,epoch INTEGER NOT NULL)")
        db.execute("INSERT INTO subscriber SELECT ?,epoch FROM incoming.generation", (database,))
        db.execute("CREATE TABLE impact_receipt(game INTEGER PRIMARY KEY,epoch INTEGER,obs_rev INTEGER,checked INTEGER)")
        db.execute("CREATE TABLE impact_hold(game INTEGER PRIMARY KEY,epoch INTEGER,reason TEXT,checked INTEGER)")
        db.execute("""CREATE TABLE impact_review_history(game INTEGER,epoch INTEGER,reason TEXT,
                    checked INTEGER,resolved INTEGER,PRIMARY KEY(game,epoch))""")
        if migrate:
            for table in ("impact_receipt", "impact_hold", "impact_review_history"):
                db.execute(f"INSERT INTO main.{table} SELECT * FROM incoming.{table}")


def verify(db, database):
    # A missing local table must never fall back to the same name in incoming.
    tables = {r[0] for r in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    if not {"subscriber", "impact_receipt", "impact_hold", "impact_review_history"} <= tables:
        raise ValueError("Incomplete subscriber ledger")
    row, = db.execute("SELECT database_name,epoch FROM main.subscriber")
    (epoch,), = db.execute("SELECT epoch FROM incoming.generation")
    if row[0] != database or epoch < row[1]:
        raise ValueError("Wrong deployment or restored source")
    return epoch


def index_covers(db):
    from edges import TYPES

    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("CREATE TEMP TABLE impact_covers(game INTEGER PRIMARY KEY,cover INTEGER)")
    # The baseline has at most one cover per game. Fail closed on ambiguity.
    with db:
        db.execute("INSERT INTO impact_covers SELECT g,k FROM rev.edge WHERE t=?", (TYPES.index("covers"),))


async def deliver(db, args):
    from db import AsyncSessionLocal, engine
    from edges import INDEX, MIRROR, signature
    from impact_publish import process_batch
    from sqlalchemy import text

    db.execute("ATTACH ? AS baseline", (MIRROR.as_uri() + "?mode=ro",))
    db.execute("ATTACH ? AS rev", (INDEX.as_uri() + "?mode=ro",))
    if db.execute("SELECT signature FROM rev.info").fetchone() != (signature(MIRROR),):
        raise ValueError("Baseline changed")
    try:
        async with engine.connect() as conn:
            if await conn.scalar(text("select current_database()")) != args.database:
                raise ValueError("Unexpected deployment database")
        index_covers(db)
        stats = await process_batch(AsyncSessionLocal, engine, db, limit=4096, pg_limit=768,
                                    write=args.apply, review=args.review)
        print(json.dumps(dict(stats)))
    finally:
        await engine.dispose()


def main():
    import fcntl

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--database", required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--initialize", choices=("empty", "beta"))
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--review", action="store_true")
    args = parser.parse_args()
    with args.ledger.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.initialize:
            if args.ledger.exists():
                raise ValueError("Subscriber already initialized")
            temp = args.ledger.with_suffix(".building")
            with closing(sqlite3.connect(temp.as_uri(), uri=True)) as db:
                initialize(db, INBOX, args.database, migrate=args.initialize == "beta")
                verify(db, args.database)
            temp.replace(args.ledger)
            return
        with closing(sqlite3.connect(args.ledger.as_uri() + "?mode=rw", uri=True)) as db:
            attach(db, INBOX)
            epoch = verify(db, args.database)
            if args.apply:
                with db:
                    db.execute("UPDATE main.subscriber SET epoch=?", (epoch,))
            asyncio.run(deliver(db, args))


if __name__ == "__main__":
    main()

"""Verify and compare by default. Applying also requires an explicit deployment subscription."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import time

from sqlalchemy import text

from core.mirror.contracts import STREAMS
from core.mirror.consumer import batch, project, SIZE
from core.mirror.feed import snapshot, sync
from db import AsyncSessionLocal


def install_index(feed, target):
    """Retain the Backloggd lookup contract without exposing the whole feed."""
    tmp = target.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    with closing(sqlite3.connect(tmp)) as db:
        db.execute("CREATE TABLE links(id INTEGER PRIMARY KEY,name TEXT NOT NULL,parent INTEGER)")
        db.executemany("INSERT INTO links VALUES (?,?,?)", feed.execute("SELECT id,name,parent FROM links"))
        db.commit()
    sync(tmp)
    tmp.replace(target)
    sync(target.parent)


async def run(stream, root, apply, seconds):
    scope = STREAMS[stream]
    stats = Counter()
    end = time.monotonic() + seconds
    if apply and stream not in os.getenv("MIRROR_STREAMS", "").split(","):
        raise ValueError("Missing mirror subscription")
    with snapshot(root / scope, scope) as (meta, feed):
        async with AsyncSessionLocal() as db, db.begin():
            if await db.scalar(text("SELECT current_database()")) != os.getenv("MIRROR_DATABASE"):
                raise ValueError("Unexpected deployment database")
        if not apply:
            cursor = feed.execute("SELECT key,seq,body FROM records ORDER BY seq")
            while rows := cursor.fetchmany(SIZE):
                async with AsyncSessionLocal() as db, db.begin():
                    await db.execute(text("SET TRANSACTION READ ONLY"))
                    stats.update(await project(db, stream, rows, False))
                await asyncio.sleep(.01)
            if sum(stats.values()) != meta["count"]:
                raise ValueError("Incomplete shadow comparison")
        else:
            while True:
                async with AsyncSessionLocal() as db, db.begin():
                    result, done = await batch(db, stream, meta, feed)
                stats.update(result)
                if done or time.monotonic() >= end:
                    break
                await asyncio.sleep(.025)
        print(json.dumps(dict(stream=stream, apply=apply, generation=meta["generation"],
              total=sum(stats.values()), stats=stats)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stream", choices=[*STREAMS, "index"])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--seconds", type=int, default=90)
    args = parser.parse_args()
    root = Path(os.environ["MIRROR_ROOT"])
    if args.stream == "index":
        with snapshot(root / "igdb.media", "igdb.media") as (meta, db):
            print("links", db.execute("SELECT count(*) FROM links").fetchone()[0])
            if args.apply:
                if "index" not in os.environ["MIRROR_STREAMS"].split(","):
                    raise ValueError("Index subscription disabled")
                install_index(db, Path(os.environ["MIRROR_INDEX"]))
    else:
        asyncio.run(run(args.stream, root, args.apply, args.seconds))

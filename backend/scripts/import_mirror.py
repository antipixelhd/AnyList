"""Verify and compare by default. Applying also requires an explicit deployment subscription."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
import json
import os
from pathlib import Path
import random
import sqlite3
import time

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from core.headroom import HeadroomMode, headroom_gate
from core.mirror.contracts import STREAMS
from core.mirror.consumer import batch, project, SIZE
from core.mirror.feed import atomic, snapshot, sync
from db import AsyncSessionLocal


def install_index(feed, target, meta):
    """Retain the Backloggd lookup contract without exposing the whole feed."""
    receipt = target.with_suffix(".json")
    if receipt.exists():
        previous = json.loads(receipt.read_text())
        if (previous["generation"] > meta["generation"] or previous["owner"] > meta["owner"]
                or (previous["generation"] == meta["generation"] and previous["sha256"] != meta["sha256"])):
            raise ValueError("Restored or forked link index")
    tmp = target.with_suffix(".building")
    tmp.unlink(missing_ok=True)
    with closing(sqlite3.connect(tmp)) as db:
        db.execute("CREATE TABLE links(id INTEGER PRIMARY KEY,name TEXT NOT NULL,parent INTEGER)")
        db.executemany("INSERT INTO links VALUES (?,?,?)", feed.execute("SELECT id,name,parent FROM links"))
        db.commit()
    sync(tmp)
    tmp.replace(target)
    sync(target.parent)
    atomic(receipt, {k: meta[k] for k in ("owner", "generation", "sha256")} | {"checked": int(time.time())})


async def apply_batch(stream, meta, feed):
    # Re-open the entire transaction so a wait never holds the catalogue lane.
    for attempt in range(8):
        try:
            async with AsyncSessionLocal() as db, db.begin():
                return await batch(db, stream, meta, feed)
        except DBAPIError as exc:
            code = getattr(exc.orig, "sqlstate", None)
            if code not in {"55P03", "40001", "40P01"} or attempt == 7:
                raise RuntimeError(f"Mirror transaction failed ({code or 'unknown'})") from None
            # Several timers may start together after a deploy. Spread their
            # retries without keeping a session or advisory lock open.
            delay = min(8, .5 * 2**attempt)
            await asyncio.sleep(random.uniform(delay / 2, delay))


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
                    stats.update(await project(db, stream, rows, False, feed))
                await asyncio.sleep(.01)
            if sum(stats.values()) != meta["count"]:
                raise ValueError("Incomplete shadow comparison")
        else:
            deferred_for_headroom = False
            while True:
                async with AsyncSessionLocal() as db:
                    await headroom_gate.sample_pg_active(db)
                mode = headroom_gate.snapshot().mode
                if mode == HeadroomMode.CONSTRAINED:
                    headroom_gate.note_deferred("mirror_imports")
                    # A short spike should not cost an entire timer interval.
                    # Wait outside the transaction and re-sample before writing.
                    if stream == "films" and time.monotonic() + 5 < end:
                        await asyncio.sleep(5)
                        continue
                    deferred_for_headroom = True
                    break
                result, done = await apply_batch(stream, meta, feed)
                stats.update(result)
                if done or time.monotonic() >= end:
                    break
                await asyncio.sleep(.15 if mode == HeadroomMode.MODERATE else .025)
        print(json.dumps(dict(stream=stream, apply=apply, generation=meta["generation"],
              total=sum(stats.values()), stats=stats,
              **({"deferred_for_headroom": True} if apply and deferred_for_headroom else {}))), flush=True)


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
                import fcntl
                path = Path(os.environ["MIRROR_INDEX"])
                with path.with_suffix(".lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    install_index(db, path, meta)
    else:
        asyncio.run(run(args.stream, root, args.apply, args.seconds))

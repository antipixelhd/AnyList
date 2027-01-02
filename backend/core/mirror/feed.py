"""Immutable, complete provider projections with a compacted change journal.

Every entry has its last change sequence. A consumer can start at zero or seek
past its own cursor even after missing generations. Only complete replacement
groups use compaction. Omission never constitutes a provider deletion.
"""
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

VERSION = 1
LIMIT = 1024**3
SCOPES = {"tmdb.films", "igdb.bundles", "igdb.admissions", "igdb.editions", "igdb.media", "tmdb.titles", "tvdb.titles"}
MAX_AGE = 3600


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def sync(path):
    if os.name == "nt" and path.is_dir():
        return  # Windows cannot open directories for fsync. VPS publishers use Linux.
    fd = os.open(path, os.O_RDWR if os.name == "nt" else os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, value):
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(value, sort_keys=True))
    sync(tmp)
    tmp.replace(path)
    sync(path.parent)


def manifest(root, scope, *, fresh=True):
    path = root / "current.json"
    if path.stat().st_size > 4096:
        raise ValueError("Oversize mirror manifest")
    meta = json.loads(path.read_bytes())
    if (scope not in SCOPES or meta["scope"] != scope or meta["contract"] != VERSION
            or not re.fullmatch("[0-9a-f]{64}", meta["sha256"])
            or any(type(meta[k]) is not int or meta[k] <= 0 for k in
                   ("owner", "generation", "published", "checked", "count", "high", "bytes"))
            or meta["bytes"] > LIMIT or meta["high"] < meta["count"]
            or meta["published"] > meta["checked"]
            or (fresh and not -60 <= time.time() - meta["checked"] < MAX_AGE)):
        raise ValueError("Invalid, incompatible or stale mirror manifest")
    return meta


def artifact(root, meta):
    return root / (meta["sha256"] + ".sqlite3")


@contextmanager
def snapshot(root, scope, *, fresh=True):
    meta = manifest(root, scope, fresh=fresh)
    path = artifact(root, meta)
    if path.is_symlink() or path.stat().st_size != meta["bytes"] or digest(path) != meta["sha256"]:
        raise ValueError("Mirror checksum mismatch")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        if db.execute("SELECT * FROM header").fetchall() != [tuple(meta[k] for k in
                ("contract", "scope", "owner", "generation", "high", "count", "published"))]:
            raise ValueError("Mirror header mismatch")
        if db.execute("SELECT count(*), max(seq) FROM records").fetchone() != (meta["count"], meta["high"]):
            raise ValueError("Incomplete mirror inventory")
        yield meta, db


def publish(root: Path, scope, owner, source, project, *, force=False):
    """Single-host writer fence. Build under the lock, recheck before visibility."""
    if scope not in SCOPES or owner <= 0:
        raise ValueError("Invalid publisher scope")
    root.mkdir(exist_ok=True, parents=True)
    with (root / ".lock").open("a") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = root / "current.json"
        previous = manifest(root, scope, fresh=False) if current.exists() else None
        if not previous and any(root.glob("*.sqlite3")):
            raise ValueError("Missing manifest for an existing feed")
        fence = root / "owner"
        if fence.exists() and owner < int(fence.read_text()):
            raise ValueError("Retired publisher")
        if previous and owner < previous["owner"]:
            raise ValueError("Retired generation")
        atomic(fence, owner)
        if previous:
            with snapshot(root, scope, fresh=False):
                pass
            if (not force and owner == previous["owner"] and previous["source"] == source
                    and time.time() - previous["published"] < 86400):
                atomic(current, {**previous, "checked": int(time.time())})
                return previous["count"]
        generation = 1 if not previous else previous["generation"] + 1
        high = previous["high"] if previous else 0
        tmp = root / ".building"
        tmp.unlink(missing_ok=True)
        with closing(sqlite3.connect(tmp)) as db:
            db.executescript("""
                PRAGMA journal_mode=OFF;
                PRAGMA max_page_count=262144;
                CREATE TABLE header(contract,scope,owner,generation,high,count,published);
                CREATE TABLE records(key TEXT PRIMARY KEY, seq INTEGER NOT NULL, body TEXT NOT NULL);
            """)
            if previous:
                db.execute("ATTACH DATABASE ? AS prior", (str(artifact(root, previous)),))
            def emit(key, body):
                nonlocal high
                encoded = json.dumps(body, separators=(",", ":"), sort_keys=True, allow_nan=False)
                if len(encoded) > 65536 or len(key) > 100:
                    raise ValueError("Oversize projection")
                old = db.execute("SELECT seq FROM prior.records WHERE key=? AND body=?",
                                 (key, encoded)).fetchone() if previous else None
                if not old:
                    high += 1
                db.execute("INSERT INTO records VALUES (?,?,?)", (key, old[0] if old else high, encoded))

            project(db, emit)
            live = db.execute("SELECT count(*) FROM records").fetchone()[0]
            if not live or (previous and live < previous["live"] * .9):
                raise ValueError("Unexpected coverage loss")
            if previous:
                # A missing projection cancels pending retries, never erases local data.
                for key, in db.execute("""SELECT key FROM prior.records p WHERE NOT EXISTS
                        (SELECT 1 FROM records r WHERE r.key=p.key)"""):
                    emit(key, {"op": "suspend"})
            db.execute("CREATE UNIQUE INDEX changes ON records(seq)")
            count = db.execute("SELECT count(*) FROM records").fetchone()[0]
            now = int(time.time())
            db.execute("INSERT INTO header VALUES (?,?,?,?,?,?,?)",
                       (VERSION, scope, owner, generation, high, count, now))
            db.commit()
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("Corrupt mirror build")
        if int(fence.read_text()) != owner or tmp.stat().st_size > LIMIT:
            raise ValueError("Stale or oversize publication")
        sync(tmp)
        meta = dict(contract=VERSION, scope=scope, owner=owner, generation=generation,
                    high=high, published=now, checked=now, source=source, count=count,
                    live=live, bytes=tmp.stat().st_size, sha256=digest(tmp))
        tmp.replace(artifact(root, meta))
        sync(root)
        atomic(current, meta)
        keep = {artifact(root, meta)}
        if previous:
            keep.add(artifact(root, previous))
        for path in root.glob("*.sqlite3"):
            if re.fullmatch("[a-f0-9]{64}", path.stem) and path not in keep:
                path.unlink()
        return count

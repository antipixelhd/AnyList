"""Queue surviving gap observations without forging webhook arrivals or deletions."""
import argparse
import json
import sqlite3
import time
from collections import Counter
from contextlib import closing

from gap_capture import END, FIELDS, LINKS, ROOT, START

LAST = 324194


def decide(db, endpoint, native, row):
    from projection import evaluate, value_ok

    if (row.get("id") != native or type(native) is not int or native <= 0
            or not isinstance(row.get("checksum"), str) or not row["checksum"]):
        raise ValueError("Invalid source identity")
    if endpoint not in LINKS and not START <= row["updated_at"] <= END:
        raise ValueError("Invalid gap clock")
    for table in ("work", "source_change"):
        if db.execute(f"SELECT 1 FROM {table} WHERE endpoint=? AND native=?", (endpoint, native)).fetchone():
            return "live_pending"
    obs = db.execute("SELECT data,stamp,checksum,blocked,revision FROM observation WHERE endpoint=? AND native=?",
                     (endpoint, native)).fetchone()
    if obs:
        if obs[3] or obs[4] > LAST:
            return "newer_or_blocked"
        if obs[2] == row["checksum"]:
            return "matched"
        if endpoint not in LINKS and obs[1] >= row["updated_at"]:
            return "clock_review"
    if endpoint == "games":
        import staging
        allowed = staging.GAME
        base = db.execute("SELECT facts FROM baseline.games WHERE id=?", (native,)).fetchone()
        old = json.loads(base[0]) if base else {}
        if not obs and old.get("checksum") == row["checksum"]:
            return "matched"
        if not obs and (old.get("updated_at") or 0) >= row["updated_at"]:
            return "clock_review"
    else:
        allowed = set((FIELDS | LINKS)[endpoint].split(","))
        old = {}
    if set(row) - {"id","updated_at","checksum"} - allowed:
        raise ValueError("Unexpected projection")
    if any(not value_ok(k, v) for k,v in row.items() if k not in ("id","updated_at","checksum")):
        return "invalid_field"
    prior = (json.loads(obs[0]), *obs[1:4]) if obs else None
    outcome = evaluate((endpoint,native), old, prior, [(2,{k:v for k,v in row.items() if k != "id"})])
    if outcome["reasons"] & {"ambiguous_order","out_of_order","partial_game","inconsistent_digest","incomplete_fields"}:
        return "review"
    return "queue"


def enqueue(db, endpoint, native, row):
    # Caller holds the short write lock across decision, revision and outbox.
    revision = db.execute("UPDATE clock SET revision=revision+1 WHERE seq=1 RETURNING revision").fetchone()[0]
    now = time.time_ns() // 1000000
    body = json.dumps({k:v for k,v in row.items() if k != "id"}, separators=(",", ":"), allow_nan=False)
    db.execute("INSERT INTO gap_recovery VALUES(?,?,?,?,?)", (endpoint,native,revision,now,row["checksum"]))
    db.execute("INSERT INTO evidence VALUES(?,?,?,2,?)", (endpoint,native,revision,body))
    db.execute("INSERT INTO source_change VALUES(?,?,?,?,?,2,1,?)", (endpoint,native,revision,now,now,body))


def replay(db, source, apply):
    import fcntl

    import local
    from edges import HOME

    stats = Counter()
    if apply:
        db.execute("""CREATE TABLE IF NOT EXISTS gap_recovery(endpoint TEXT,native INTEGER,revision INTEGER,
                      observed INTEGER,checksum TEXT,PRIMARY KEY(endpoint,native))""")
    for endpoint, in source.execute("SELECT endpoint FROM done ORDER BY endpoint='games',endpoint").fetchall():
        if endpoint not in {*FIELDS,*LINKS,"games"}:
            raise ValueError("Unsupported endpoint")
        rows = source.execute("SELECT native,body FROM facts WHERE endpoint=? ORDER BY native", (endpoint,))
        while batch := rows.fetchmany(32):
            queued = []
            for n, body in batch:
                row = json.loads(body)
                status = decide(db, endpoint, n, row)
                if apply and status == "queue":
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        status = decide(db, endpoint, n, row)
                        if status == "queue":
                            enqueue(db, endpoint, n, row)
                            queued.append(n)
                stats[status] += 1
            if queued:
                # The overlay timer uses the same lock. A crash leaves durable
                # work in its normal queue. Do not disturb live callbacks.
                with (HOME / "local.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    for n in queued:
                        item = db.execute("""SELECT s.endpoint,s.native,s.revision,s.operations,s.facts
                            FROM source_change s JOIN gap_recovery g USING(endpoint,native,revision)
                            WHERE s.endpoint=? AND s.native=?""", (endpoint,n)).fetchone()
                        if item:
                            local.process(db, item, Counter())
                            local.expand(db)
                time.sleep(.08)
        print(endpoint,dict(stats),flush=True)


def main():
    from edges import HOME, INDEX, MIRROR, signature
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    mode = "rw" if args.apply else "ro"
    with (closing(sqlite3.connect((HOME/"receipts.db").as_uri()+"?mode="+mode, uri=True,timeout=5)) as db,
          closing(sqlite3.connect((ROOT/"inventory.db").as_uri()+"?mode=ro", uri=True)) as source):
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("ATTACH ? AS baseline", (MIRROR.as_uri()+"?mode=ro",))
        db.execute("ATTACH ? AS rev", (INDEX.as_uri()+"?mode=ro",))
        if db.execute("SELECT signature FROM rev.info").fetchone() != (signature(MIRROR),):
            raise ValueError("Stale reverse index")
        if {r[0] for r in source.execute("SELECT endpoint FROM done")} != {*FIELDS,*LINKS,"games"}:
            raise ValueError("Incomplete gap inventory")
        replay(db,source,args.apply)


if __name__ == "__main__":
    main()

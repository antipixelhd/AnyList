"""Plan only new, explicitly linked unclocked dependencies on the mirror host."""
import json
import sqlite3
from contextlib import closing

from edges import HOME, INDEX, MIRROR, TYPES, signature
from gap_capture import LINKS, ROOT


def plan(db):
    if not db.execute("SELECT 1 FROM done WHERE endpoint='games'").fetchone():
        raise ValueError("Incomplete games inventory")
    if db.execute("SELECT signature FROM rev.info").fetchone() != (signature(MIRROR),):
        raise ValueError("Stale reverse index")
    with db:
        db.execute("BEGIN")
        db.execute("CREATE TABLE needed(endpoint TEXT,native INTEGER,game INTEGER, PRIMARY KEY(endpoint,native,game))")
        for raw, in db.execute("SELECT body FROM facts WHERE endpoint='games'"):
            row = json.loads(raw)
            for endpoint in LINKS:
                ids = [row.get("cover")] if endpoint == "covers" else row.get(endpoint, [])
                db.executemany("INSERT OR IGNORE INTO needed VALUES(?,?,?)",
                               [(endpoint,n,row["id"]) for n in ids if type(n) is int and n>0])
        for endpoint in LINKS:
            db.execute("""DELETE FROM needed WHERE endpoint=? AND (
                EXISTS(SELECT 1 FROM rev.edge WHERE t=? AND k=needed.native AND g=needed.game)
                OR EXISTS(SELECT 1 FROM inbox.observation o WHERE o.endpoint=needed.endpoint AND o.native=needed.native)
                OR EXISTS(SELECT 1 FROM inbox.observation o WHERE o.endpoint='games' AND o.native=needed.game
                          AND (o.blocked OR o.revision>324194)))""", (endpoint,TYPES.index(endpoint)))
        print(db.execute("SELECT endpoint,count(*) FROM needed GROUP BY endpoint").fetchall())


if __name__ == "__main__":
    with closing(sqlite3.connect((ROOT/"inventory.db").as_uri()+"?mode=rw",uri=True,timeout=10)) as db:
        db.execute("ATTACH ? AS rev", (INDEX.as_uri()+"?mode=ro",))
        db.execute("ATTACH ? AS inbox", ((HOME/"receipts.db").as_uri()+"?mode=ro",))
        plan(db)

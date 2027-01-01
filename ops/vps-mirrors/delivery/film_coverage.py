"""On-host cutover preflight. Compare provider keys without sending feed rows to either DB."""
import json
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

from compare_catalogues import PREVIEW, PUBLIC, rows
from core.mirror.feed import snapshot
from core.mirror.films import read_film

QUERY = """BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='5min';
SET LOCAL lock_timeout='2s';
SET LOCAL max_parallel_workers_per_gather=0;
COPY (SELECT namespace,external_id FROM catalogue_identities
      WHERE namespace IN ('tmdb.movie','tmdb.company','tmdb.person','imdb.title')) TO STDOUT WITH (FORMAT CSV);
ROLLBACK;
"""


def coverage(db, feed):
    result = Counter()
    db.execute("CREATE TABLE supplied(ns TEXT,native TEXT, PRIMARY KEY(ns,native)) WITHOUT ROWID")
    for key, encoded in feed.execute("SELECT key,body FROM records"):
        native = key.split(":")[1]
        body = json.loads(encoded)
        if body["op"] == "suspend":
            continue
        if db.execute("SELECT 1 FROM main_keys WHERE ns='tmdb.movie' AND native=?", (native,)).fetchone():
            result["already_present"] += 1
            continue
        raw = read_film(feed, native, body)
        imdb = raw["external_ids"].get("imdb_id")
        if imdb and db.execute("SELECT 1 FROM main_keys WHERE ns='imdb.title' AND native=?", (imdb,)).fetchone():
            result["occupied_imdb"] += 1
            continue
        result["unbound_movies"] += 1
        keys = [("tmdb.movie", native)]
        if imdb:
            keys.append(("imdb.title", imdb))
        keys.extend(("tmdb.company", str(c["id"])) for c in raw["production_companies"] if c.get("id"))
        for group in ("cast", "crew"):
            credits = raw["credits"][group]
            result[group] += len(credits)
            keys.extend(("tmdb.person", str(c["id"])) for c in credits if c.get("id"))
        db.executemany("INSERT OR IGNORE INTO supplied VALUES(?,?)", keys)
    for ns, missing, supplied in db.execute("""SELECT b.ns,count(*),count(s.native) FROM beta_keys b
        LEFT JOIN main_keys m USING(ns,native) LEFT JOIN supplied s USING(ns,native)
        WHERE m.native IS NULL GROUP BY b.ns"""):
        result[ns] = {"missing": missing, "candidate": supplied, "uncovered": missing - supplied}
    return result


def main():
    with (tempfile.TemporaryDirectory(prefix="anylist-movie-audit-") as directory,
          closing(sqlite3.connect(Path(directory) / "inventory.db")) as db,
          snapshot(Path("/var/lib/anylist-delivery/tmdb.films"), "tmdb.films") as (meta, feed)):
        db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-128000;")
        for table, command in (("main_keys", PUBLIC), ("beta_keys", PREVIEW)):
            db.execute(f"CREATE TABLE {table}(ns TEXT,native TEXT,PRIMARY KEY(ns,native)) WITHOUT ROWID")
            db.executemany(f"INSERT INTO {table} VALUES(?,?)", rows(command, QUERY))
            if not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValueError("Empty inventory")
        print(json.dumps({"generation": meta["generation"], "counts": coverage(db, feed)}))


if __name__ == "__main__":
    main()

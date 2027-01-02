"""On-host cutover preflight. Compare provider keys without sending feed rows to either DB."""
import csv
import json
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

from core import catalogue
from core.catalogue_normalize import normalize_tmdb
from core.mirror.feed import snapshot
from core.mirror.film_consumer import film_keys
from core.mirror.films import read_film


def coverage(db, feed):
    result = Counter()
    db.execute("CREATE TABLE supplied(ns TEXT,native TEXT, PRIMARY KEY(ns,native)) WITHOUT ROWID")
    for key, encoded in feed.execute("SELECT key,body FROM records ORDER BY seq"):
        native = key.split(":")[1]
        body = json.loads(encoded)
        if body["op"] == "suspend":
            continue
        if db.execute("SELECT 1 FROM main_keys WHERE ns='tmdb.movie' AND native=?", (native,)).fetchone():
            result["already_present"] += 1
            continue
        raw = read_film(feed, native, body)
        kinds = {}
        try:
            doc = normalize_tmdb(raw, "movie")
            reason = film_keys(doc, kinds)
            keys = [(ref["namespace"], catalogue.validate_identity(ref["namespace"], ref["external_id"], "movie"))
                    for ref in doc["work"]["identities"]]
        except catalogue.IdentityConflict:
            result["identity_review"] += 1
            continue
        if reason:
            result[reason] += 1
            continue
        imdb = dict(keys).get("imdb.title")
        owner = imdb and db.execute("SELECT kind FROM main_keys WHERE ns='imdb.title' AND native=?", (imdb,)).fetchone()
        if owner:
            result["occupied_imdb"] += 1
            result["occupied_imdb_" + (owner[0] if owner[0] in ("movie", "series") else "other")] += 1
            continue
        if imdb and db.execute("SELECT 1 FROM supplied WHERE ns='imdb.title' AND native=?", (imdb,)).fetchone():
            result["duplicate_imdb"] += 1
            continue
        if any(row and row != (kind, 0) for key, kind in kinds.items()
               for row in [db.execute("SELECT kind,alias FROM main_keys WHERE ns=? AND native=?", key).fetchone()]):
            result["contributor_review"] += 1
            continue
        result["eligible_graphs"] += 1
        keys.extend(kinds)
        result["normalized_credits"] += len(doc["credits"])
        db.executemany("INSERT OR IGNORE INTO supplied VALUES(?,?)", keys)
    for ns, missing, supplied in db.execute("""SELECT b.ns,count(*),count(s.native) FROM beta_keys b
        LEFT JOIN main_keys m USING(ns,native) LEFT JOIN supplied s USING(ns,native)
        WHERE m.native IS NULL GROUP BY b.ns"""):
        result[ns] = {"missing": missing, "candidate": supplied, "uncovered": missing - supplied}
    # Separate absent evidence from a present graph rejected by identity checks.
    for native, in db.execute("""SELECT b.native FROM beta_keys b LEFT JOIN main_keys m USING(ns,native)
            WHERE b.ns='tmdb.movie' AND m.native IS NULL"""):
        row = feed.execute("SELECT body FROM records WHERE key=?", ("tmdb.movie:" + native,)).fetchone()
        if not row:
            result["missing_movie_no_feed_record"] += 1
        elif json.loads(row[0])["op"] == "suspend":
            result["missing_movie_suspended"] += 1
    return result


def inventory(inputs, table):
    for row in inputs:
        if row == ["END", table]:
            return
        if len(row) != 4 or row[3] not in ("0", "1"):
            raise ValueError("Invalid inventory")
        yield row
    raise ValueError("Incomplete inventory")


def main():
    with (tempfile.TemporaryDirectory(prefix="anylist-movie-audit-") as directory,
          closing(sqlite3.connect(Path(directory) / "inventory.db")) as db,
          snapshot(Path("/var/lib/anylist-delivery/tmdb.films"), "tmdb.films") as (meta, feed)):
        db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-128000;")
        inputs = csv.reader(sys.stdin, strict=True)
        for table in ("main_keys", "beta_keys"):
            db.execute(f"CREATE TABLE {table}(ns TEXT,native TEXT,kind TEXT,alias INTEGER,"
                       "PRIMARY KEY(ns,native)) WITHOUT ROWID")
            db.executemany(f"INSERT INTO {table} VALUES(?,?,?,?)", inventory(inputs, table))
            if not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise ValueError("Empty inventory")
        if next(inputs, None) is not None:
            raise ValueError("Unexpected inventory")
        print(json.dumps({"generation": meta["generation"], "counts": coverage(db, feed)}))


if __name__ == "__main__":
    main()

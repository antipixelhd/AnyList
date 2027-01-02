"""On-host read-only audit. Never log identities or transport rows between deployments."""
import csv
import json
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

QUERY = """BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='12min';
SET LOCAL lock_timeout='2s';
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL work_mem='32MB';
COPY (SELECT i.namespace,i.external_id,i.entity_id,e.kind
      FROM catalogue_identities i JOIN catalogue_entities e ON e.id=i.entity_id)
TO STDOUT WITH (FORMAT CSV);
ROLLBACK;
"""
PREVIEW = ["runuser", "-u", "postgres", "--", "psql", "-Xq", "-v", "ON_ERROR_STOP=1",
           "-d", "anylist_preview_beta"]
PUBLIC = ["docker", "exec", "-i", "anylist-database-1", "sh", "-ec",
          'exec psql -Xq -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"']


def rows(command, query=QUERY):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as proc:
        proc.stdin.write(query)
        proc.stdin.close()
        try:
            yield from csv.reader(proc.stdout, strict=True)
        finally:
            proc.stdout.close()
        if proc.wait():
            raise RuntimeError("Read-only identity export failed")


def compare(db, preview, public):
    for table, inputs in (("beta", preview), ("main", public)):
        db.execute(f"""CREATE TABLE {table}(namespace TEXT, native TEXT, owner INTEGER, kind TEXT,
                   PRIMARY KEY(namespace,native)) WITHOUT ROWID""")
        db.executemany(f"INSERT INTO {table} VALUES (?,?,?,?)", inputs)
        if not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise ValueError("Empty inventory")
        db.commit()
    # Numeric ids are compared only for diagnosing the old writer. A different
    # id alone is expected and cannot establish a semantic identity conflict.
    counts = {}
    for left, right in (("beta", "main"), ("main", "beta")):
        summary = db.execute(f"""SELECT a.namespace,count(*),sum(b.owner IS NULL),
            sum(b.owner IS NOT NULL AND a.kind<>b.kind),
            sum(b.owner IS NOT NULL AND a.owner<>b.owner AND a.kind=b.kind)
            FROM {left} a LEFT JOIN {right} b USING(namespace,native) GROUP BY a.namespace""")
        counts[left] = {ns: {"total": n, "absent": missing, "wrong_kind": wrong, "different_id": diff}
                        for ns, n, missing, wrong, diff in summary}
    db.execute("""CREATE TABLE pairs AS SELECT DISTINCT a.owner AS beta,b.owner AS main
                  FROM beta a JOIN main b USING(namespace,native) WHERE a.kind=b.kind""")
    for col in ("beta", "main"):
        counts[col + "_split"] = db.execute(f"""SELECT count(*) FROM (
            SELECT {col} FROM pairs GROUP BY {col} HAVING count(*)>1)""").fetchone()[0]
    return counts


def main():
    # Keep every temporary key on the VPS and remove it even on partial COPY.
    with (tempfile.TemporaryDirectory(prefix="anylist-key-audit-") as directory,
          closing(sqlite3.connect(Path(directory) / "comparison.db")) as db):
        db.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-160000;")
        report = compare(db, rows(PREVIEW), rows(PUBLIC))
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()

"""Pipe read-only identity inventories directly to the unprivileged film audit."""
import csv
import sys

from compare_catalogues import PREVIEW, PUBLIC, rows

QUERY = """BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='5min';
SET LOCAL lock_timeout='2s';
SET LOCAL max_parallel_workers_per_gather=0;
COPY (SELECT i.namespace,i.external_id,e.kind,
             (e.canonical_person_id IS NOT NULL OR e.canonical_company_id IS NOT NULL)::int
      FROM catalogue_identities i JOIN catalogue_entities e ON e.id=i.entity_id
      WHERE i.namespace IN ('tmdb.movie','tmdb.company','tmdb.person','imdb.title')) TO STDOUT WITH (FORMAT CSV);
ROLLBACK;
"""


if __name__ == "__main__":
    if sys.stdout.isatty():
        raise SystemExit("Pipe to film_coverage.py")
    output = csv.writer(sys.stdout, lineterminator="\n")
    for name, command in (("main_keys", PUBLIC), ("beta_keys", PREVIEW)):
        output.writerows(rows(command, QUERY))
        output.writerow(["END", name])

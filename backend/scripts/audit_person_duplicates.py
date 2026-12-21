"""Read-only duplicate-person audit for a selected catalogue database.

The audit deliberately reports aggregate categories only.  It never mutates the
catalogue and does not print names, provider identifiers, or connection values.
"""
import asyncio
import os
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SQL = text("""
WITH roots AS (
  SELECT e.id, lower(regexp_replace(trim(e.name), '[^[:alnum:]]+', ' ', 'g')) AS name_key,
         bool_or(i.namespace = 'tmdb.person') AS has_tmdb,
         bool_or(i.namespace = 'imdb.person') AS has_imdb,
         bool_or(i.namespace = 'wikidata.item') AS has_wikidata,
         count(DISTINCT i.namespace) AS identity_namespaces
  FROM catalogue_entities e
  JOIN catalogue_contributor_search s ON s.entity_id = e.id AND s.kind = 'person'
  LEFT JOIN catalogue_identities i ON i.entity_id = e.id
  WHERE e.kind = 'person' AND e.canonical_person_id IS NULL AND s.work_count > 0
  GROUP BY e.id, e.name
), duplicate_names AS (
  SELECT name_key, count(*) AS roots,
         count(*) FILTER (WHERE has_tmdb AND has_imdb) AS bridged,
         count(*) FILTER (WHERE has_imdb AND NOT has_tmdb) AS imdb_only,
         count(*) FILTER (WHERE has_tmdb AND NOT has_imdb) AS tmdb_only,
         count(*) FILTER (WHERE NOT has_tmdb AND NOT has_imdb) AS providerless
  FROM roots GROUP BY name_key HAVING count(*) > 1
)
SELECT count(*) AS duplicate_name_groups,
       coalesce(sum(roots), 0) AS duplicate_roots,
       coalesce(sum(bridged), 0) AS groups_with_bridged_roots,
       coalesce(sum(imdb_only), 0) AS imdb_only_roots,
       coalesce(sum(tmdb_only), 0) AS tmdb_only_roots,
       coalesce(sum(providerless), 0) AS providerless_roots
FROM duplicate_names
""")


async def main() -> None:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("Set DATABASE_URL to the database being audited")
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            row = (await connection.execute(SQL)).mappings().one()
    finally:
        await engine.dispose()
    for key, value in row.items():
        print(f"{key}={value}")


if __name__ == "__main__":
    asyncio.run(main())

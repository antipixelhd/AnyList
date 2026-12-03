"""Compare wire formats and a prebuilt one-read snapshot on the disposable stress seed."""

import asyncio
import gzip
import json
import random
import sys
import time
from itertools import pairwise
from pathlib import Path

import asyncpg
from fixture import check_environment
from load import percentiles
from viewer_state_components import COMPACT, FAVORITES, json_bytes

PREPARE = f"""
    INSERT INTO viewer_state_probe (user_id, revision, payload)
    SELECT u.id, 1, jsonb_build_object(
        'index', coalesce(entries.items, '[]'::jsonb),
        'favorites', ARRAY({FAVORITES.replace('$1', 'u.id')} ORDER BY media_id),
        'following', ARRAY(SELECT following_id FROM follows WHERE follower_id = u.id ORDER BY following_id),
        'country', p.country,
        'library_available', EXISTS (
            SELECT 1 FROM media_server_connections c
            WHERE c.user_id = u.id AND c.type IN ('stremio', 'nuvio')
        )
    )
    FROM users u LEFT JOIN user_profiles p ON p.user_id = u.id
    LEFT JOIN LATERAL (
        SELECT jsonb_agg(jsonb_build_array(media_id, status, rating_mode, manual_score, season_scores, progress)
                         ORDER BY media_id) AS items
        FROM tracked_entries WHERE user_id = u.id
    ) entries ON true WHERE u.username LIKE 'stress-%'
"""
READ = """
    SELECT p.revision, p.payload FROM users u JOIN viewer_state_probe p ON p.user_id = u.id
    WHERE u.id = $1 AND u.session_version = $2
"""


def columnar(rows, dictionaries):
    columns = [list(values) for values in zip(*rows, strict=True)]
    deltas = columns[0]
    columns[0] = [deltas[0], *(right-left for left, right in pairwise(deltas))]
    dicts = {}
    for column in dictionaries:
        values = list(dict.fromkeys(json_bytes(value) for value in columns[column]))
        indexes = {value: index for index, value in enumerate(values)}
        dicts[str(column)] = [json.loads(value) for value in values]
        columns[column] = [indexes[json_bytes(value)] for value in columns[column]]
    for index, column in enumerate(columns):
        if all(value == column[0] for value in column):
            columns[index] = column[0]
    return {'size': len(rows), 'columns': columns, 'dicts': dicts}


def expand(encoded):
    columns = [column if isinstance(column, list) else [column]*encoded['size'] for column in encoded['columns']]
    ids = []
    for delta in columns[0]:
        ids.append(delta + (ids[-1] if ids else 0))
    columns[0] = ids
    for i, dictionary in encoded['dicts'].items():
        columns[int(i)] = [dictionary[value] for value in columns[int(i)]]
    return [list(values) for values in zip(*columns, strict=True)]


def compare_formats(rows, dictionaries, *, objects=None):
    packed = columnar(rows, dictionaries)
    assert expand(json.loads(json_bytes(packed))) == rows
    arms = {'tuples': rows, 'delta_columns': packed}
    if objects is not None:
        arms['object_index'] = objects
    return {
        name: {'raw': len(body), 'gzip': len(gzip.compress(body, compresslevel=6, mtime=0))}
        for name, value in arms.items() if (body := json_bytes(value))
    }


def varied_rows(compact, rich):
    """Stress the encoder with nonconstant scores, progress and write timestamps."""
    random_values = random.Random(2615)
    entries, index = [], []
    for row, wire in zip(compact, rich, strict=True):
        entry = row.copy()
        item = wire.copy()
        if random_values.random() < .6:
            entry[3] = random_values.randrange(1, 21)/2
        if random_values.random() < .3:
            entry[5] = random_values.randrange(1, 200)
        if random_values.random() < .15:
            entry[2] = 'average'
            entry[4] = {str(s): random_values.randrange(1, 21)/2 for s in range(1, random_values.randrange(2, 8))}
        item[3], item[4] = entry[3], entry[5]
        item[5] = item[5][:20] + f'{random_values.randrange(1000000):06}'
        item[9] = random_values.randrange(1, row[0]) if row[0] > 1 and random_values.random() < .04 else None
        entries.append(entry)
        index.append(item)
    return entries, index


async def run(output):
    check_environment()
    db = await asyncpg.connect(host='127.0.0.1', port=57639, user='anylist_stress', database='anylist_test_stress')
    try:
        # A normal logged disposable relation, including the primary-key index and TOAST.
        await db.execute("""CREATE TABLE viewer_state_probe (
            user_id integer PRIMARY KEY, revision bigint NOT NULL, payload jsonb NOT NULL
        )""")
        try:
            started = time.perf_counter()
            await db.execute(PREPARE)
            populate = time.perf_counter() - started
            await db.execute('ANALYZE viewer_state_probe')
            report = {'populate_seconds': populate, 'accounts': await db.fetchval('SELECT count(*) FROM viewer_state_probe'),
                      'relation_bytes': await db.fetchval("SELECT pg_total_relation_size('viewer_state_probe')"), 'samples': {}}
            for username in ('stress-0000', 'stress-0001'):
                user = await db.fetchrow('SELECT id, session_version FROM users WHERE username=$1', username)
                uid, version = user['id'], user['session_version']
                compact = {str(r['media_id']): {**dict(r), 'season_scores': json.loads(r['season_scores'])}
                           for r in await db.fetch(COMPACT + ' ORDER BY media_id', uid)}
                rows = [list(row.values()) for row in compact.values()]
                values = json.loads((await db.fetchrow(READ, uid, version))['payload'])
                assert rows == values['index']
                assert await db.fetchrow(READ, uid, version+1) is None
                # The current list wire format also needs public catalogue fields for local sorting.
                rich = await db.fetch("""
                    SELECT m.id, lower(m.title), e.status, e.manual_score, e.progress,
                        to_char(e.updated_at, 'YYYY-MM-DD"T"HH24:MI:SS.US'), left(m.release_date,4),
                        coalesce(m.tmdb_data->'genres','[]')::text,
                        e.favorite OR f.media_id IS NOT NULL, NULL::int, ranks.rank
                    FROM tracked_entries e JOIN media m ON m.id=e.media_id
                    LEFT JOIN media_favorites f ON f.user_id=e.user_id AND f.media_id=e.media_id
                    JOIN LATERAL (SELECT rank() OVER (ORDER BY lower(title), id) AS rank, id FROM media) ranks
                        ON ranks.id=m.id
                    WHERE e.user_id=$1 ORDER BY m.id
                """, uid)
                rich = [[*r[:7], json.loads(r[7]), *r[8:]] for r in rich]
                varied, varied_index = varied_rows(rows, rich)
                timings = []
                for _ in range(120):
                    started = time.perf_counter()
                    result = await db.fetchrow(READ, uid, version)
                    timings.append(time.perf_counter()-started)
                body = result['payload'].encode()
                report['samples'][username] = {
                    'entries': len(rows), 'compact': compare_formats(rows, (1, 2, 4), objects=compact),
                    'list_wire_fields': compare_formats(rich, (2, 6, 7)),
                    'varied_compact': compare_formats(varied, (1, 2, 4)),
                    'varied_list_wire_fields': compare_formats(varied_index, (2, 6, 7)),
                    'prepared_indexed_read': {'sql_calls': 1, 'p': percentiles(timings),
                                              'json_bytes_from_pg': len(body),
                                              'gzip_bytes': len(gzip.compress(body, compresslevel=6, mtime=0)),
                                              'stored_bytes': await db.fetchval(
                                                  'SELECT pg_column_size(payload) FROM viewer_state_probe WHERE user_id=$1', uid)},
                    'plan': json.loads(await db.fetchval('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) '+READ, uid, version))[0],
                }
            output.write_text(json.dumps(report, indent=2))
        finally:
            await db.execute('DROP TABLE viewer_state_probe')
    finally:
        await db.close()


if __name__ == '__main__':
    asyncio.run(run(Path(sys.argv[1])))

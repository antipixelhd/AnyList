"""Compare selectable private overlays with equivalent immutable fixture answers."""

import gzip
import json
import time
from pathlib import Path

from fixture import check_environment
from load import percentiles

FAVORITES = """
    SELECT media_id FROM media_favorites WHERE user_id = $1
    UNION SELECT media_id FROM tracked_entries WHERE user_id = $1 AND favorite
"""
FOLLOWED = "SELECT following_id FROM follows WHERE follower_id = $1"
AVAILABILITY = """
    SELECT EXISTS (SELECT 1 FROM media_server_connections
                   WHERE user_id = $1 AND type IN ('stremio', 'nuvio'))
"""
COUNTRY = "SELECT country FROM user_profiles WHERE user_id = $1"
ENTRIES = """
    SELECT media_id, status, rating_mode, manual_score, season_scores, progress, favorite,
           start_date, finish_date, rewatch_count, notes
    FROM tracked_entries WHERE user_id = $1 AND media_id = ANY($2::integer[])
"""
MEMBERSHIP = """
    SELECT media_id, desired FROM streaming_library_intents
    WHERE user_id = $1 AND media_id = ANY($2::integer[])
    UNION ALL
    SELECT c.media_id, true FROM collections c
    WHERE c.user_id = $1 AND c.media_id = ANY($2::integer[])
        AND EXISTS (SELECT 1 FROM collection_files f WHERE f.collection_id = c.id
                    AND f.source IN ('stremio', 'nuvio') AND f.connection_id IS NOT NULL)
        AND NOT EXISTS (SELECT 1 FROM streaming_library_intents i
                        WHERE i.user_id = $1 AND i.media_id = c.media_id)
"""
COMPACT = """
    SELECT media_id, status, rating_mode, manual_score, season_scores, progress
    FROM tracked_entries WHERE user_id = $1
"""
COMPONENTS = {
    'favorites': FAVORITES,
    'followed': FOLLOWED,
    'availability': AVAILABILITY,
    'country': COUNTRY,
    'entries': ENTRIES,
    'membership': MEMBERSHIP,
}


def json_bytes(value):
    return json.dumps(value, default=str, separators=(',', ':'), sort_keys=True).encode()


def projection_size(value):
    body = json_bytes(value)
    parse = []
    for _ in range(20):
        started = time.perf_counter()
        json.loads(body)
        parse.append(time.perf_counter()-started)
    return {'bytes': len(body), 'gzip_bytes': len(gzip.compress(body, compresslevel=6)),
            'python_json_parse_seconds': percentiles(parse)}


async def project(db, name, statement, params):
    rows = await db.fetch(statement, *params)
    if name in ('availability', 'country'):
        return rows[0][0]
    if name in ('favorites', 'followed'):
        return sorted(row[0] for row in rows)
    return {row['media_id']: dict(row) for row in rows}


def input_for(name, user_id, ids):
    return (user_id, ids) if name in ('entries', 'membership') else (user_id,)


async def compare(db, fixture):
    check_environment()
    report = {}
    for username, size in (('stress-0000', 'typical'), ('stress-0001', 'large')):
        user_id = await db.fetchval('SELECT id FROM users WHERE username=$1', username)
        ids = fixture['media'][:20] + fixture['media'][1000:1036]
        selective = {}
        plans = {}
        for name, statement in COMPONENTS.items():
            params = input_for(name, user_id, ids)
            selective[name] = await project(db, name, statement, params)
            plan = await db.fetchval('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) '+statement, *params)
            plans[name] = json.loads(plan)[0]
        compact = await project(db, 'entries', COMPACT, (user_id,))
        account = {name: projection_size(value) for name, value in selective.items()}
        account['compact_index'] = projection_size(compact)
        account['combined_fixture'] = projection_size(selective)
        account['plans'] = plans
        account['favorites_without_entry'] = await db.fetchval("""
            SELECT count(*) FROM media_favorites f WHERE f.user_id = $1 AND NOT EXISTS (
                SELECT 1 FROM tracked_entries e WHERE e.user_id=f.user_id AND e.media_id=f.media_id
            )
        """, user_id)
        account['tracked_entries'] = len(compact)
        report[size] = account
    return report


def save(state: Path, data):
    (state/'viewer-state-components.json').write_text(json.dumps(data, indent=2))

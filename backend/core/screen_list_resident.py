"""Bound complete browser seeds without changing the normal window contract."""

import json


def _json_default(value):
    isoformat = getattr(value, 'isoformat', None)
    if isoformat is not None:
        return isoformat()
    enum_value = getattr(value, 'value', None)
    if enum_value is not None:
        return enum_value
    return str(value)


RESIDENT_LIMIT = 160
RESIDENT_BYTES = 160 * 1024

MOVIE_SCORE = """
CASE WHEN e.rating_mode = 'manual' THEN nullif(e.manual_score,0)
     ELSE (SELECT avg(CASE WHEN jsonb_typeof(value)='number'
                           THEN nullif(greatest(CAST(value AS numeric),0),0) END)
           FROM jsonb_each(CASE WHEN jsonb_typeof(e.season_scores)='object'
                                THEN e.season_scores ELSE '{}'::jsonb END)
           WHERE key ~ '^[[:space:]]*[+]?0*[1-9][0-9]*[[:space:]]*$') END
"""

MOVIE_WATCHED = """EXISTS (SELECT FROM watch_events v
    WHERE v.user_id=a.id AND v.media_id={media} AND v.completed)"""

# Only inspect candidate card inputs after the list row count passes. Series
# also bounds the episode evidence that would be expanded for extra cards.
_BUDGET = """
, resident_budget AS MATERIALIZED (
    SELECT CASE WHEN (SELECT count(*) FROM members) <= :resident_limit THEN (
        SELECT coalesce(sum(640 + coalesce(octet_length(e.notes),0)
            + coalesce(pg_column_size(m.tmdb_data),0) + coalesce(octet_length(e.season_scores::text),0)),0)
            <= :resident_input_bytes
        FROM (SELECT DISTINCT {media_id} AS media_id FROM members) candidates
        JOIN media m ON m.id=candidates.media_id
        CROSS JOIN allowed a
        JOIN tracked_entries e ON e.user_id=a.id AND e.media_id=m.id
    ) {extra_budget} ELSE false END AS fits
)
"""

_INDEX = """,
    CASE WHEN (SELECT fits FROM resident_budget) THEN (
        SELECT coalesce(jsonb_agg(jsonb_build_array(r.{row_id},r.title,r.status,{score},{progress},
            r.updated_at,r.year,r.genres,r.favorite,NULL,r.rank) ORDER BY r.rank), '[]'::jsonb)
        FROM (SELECT *, row_number() OVER (ORDER BY {title_order}) AS rank FROM members) r
        CROSS JOIN allowed a
        LEFT JOIN tracked_entries e ON {movie} AND NOT :sort_score AND e.user_id=a.id AND e.media_id=r.{row_id}
    ) END AS resident_index
"""


def window_sql(sql, params, *, enabled, indexed=False, extra_budget=''):
    budget = index = ''
    page_limit = ':limit'
    if enabled:
        params.update(resident_limit=RESIDENT_LIMIT, resident_input_bytes=512 * 1024)
        row_id = 'row_id' if indexed else 'id'
        movie = 'r.is_movie' if indexed else 'true'
        score = f'({MOVIE_SCORE})'
        if indexed:
            score = f'nullif(greatest({score},0),0)::double precision'
        score = f'CASE WHEN {movie} AND NOT :sort_score THEN {score} ELSE r.score END'
        watched = MOVIE_WATCHED.format(media=f'r.{row_id}')
        progress = f"""CASE WHEN {movie} AND NOT :sort_progress AND CAST(r.progress AS integer) = 0
                       THEN CAST({watched} AS integer) ELSE CAST(r.progress AS integer) END"""
        budget = _BUDGET.format(media_id='media_id' if indexed else 'id', extra_budget=extra_budget)
        index = _INDEX.format(row_id=row_id, movie=movie, score=score, progress=progress,
                              title_order='base_title, media_id, ordinal' if indexed else 'title, id')
        page_limit = 'CASE WHEN (SELECT fits FROM resident_budget) THEN greatest(:resident_limit,:limit) ELSE :limit END'
    return (sql.replace('{resident_budget}', budget).replace('{resident_index}', index)
            .replace('{page_limit}', page_limit))


def attach(response, results, index, limit):
    """Keep window rows separate and publish only complete, bounded display sets."""
    response['results'] = results[:limit]
    if index is None or len(index) != len(results) or len(results) != response['total']:
        return response
    ids = {row.get('list_id', row['id']) for row in results}
    if len(ids) != len(results) or ids != {row[0] for row in index}:
        return response
    payload = {**response, 'resident_rows': results[limit:],
               'local_filter_index': {'complete': True, 'results': index}}
    if len(json.dumps(payload, ensure_ascii=False, separators=(',', ':'), default=_json_default).encode()) <= RESIDENT_BYTES:
        return payload
    return response

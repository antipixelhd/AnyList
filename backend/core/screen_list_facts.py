"""Compact season evidence for profile membership. Card details load separately."""

from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.types import Integer




_MEMBERSHIP_FACTS = text("""
WITH requested AS MATERIALIZED (
    SELECT * FROM jsonb_to_recordset(:series) AS r(
        media_id int, tmdb_ids int[], tvdb_ids int[], local_ids int[],
        early text[], late text[], placement bool, legacy bool, progress bool)
), reconciled AS MATERIALIZED (
    SELECT s.media_id, s.season_number, s.episode_order, s.metadata_payload,
           jsonb_array_length(s.episode_ids) AS size, t.watched_episodes, t.completed, r.rating
    FROM requested m JOIN series_seasons s ON s.media_id = m.media_id
    JOIN season_tracking t ON t.season_id = s.id AND t.user_id = :owner AND t.current
    LEFT JOIN ratings r ON r.media_id = s.media_id AND r.user_id = t.user_id
         AND r.season_number = s.season_number
         AND r.episode_order IS NOT DISTINCT FROM nullif(s.episode_order, 'tmdb:aired')
    WHERE m.placement
), sources AS (
    SELECT r.* FROM requested r
    WHERE r.progress OR (r.legacy AND NOT EXISTS (
        SELECT FROM reconciled s WHERE s.media_id = r.media_id))
), matched AS (
    SELECT r.media_id, e.id AS episode_id
    FROM sources r CROSS JOIN LATERAL unnest(r.tmdb_ids) ids(value)
    JOIN media e ON e.tmdb_id = ids.value AND e.media_type = 'episode'
    UNION
    SELECT r.media_id, e.id
    FROM sources r CROSS JOIN LATERAL unnest(r.tvdb_ids) ids(value)
    JOIN media e ON e.tvdb_id = ids.value AND e.media_type = 'episode'
    UNION
    SELECT r.media_id, e.id
    FROM sources r CROSS JOIN LATERAL unnest(r.local_ids) ids(value)
    JOIN media e ON e.id = ids.value AND e.media_type = 'episode'
), counts AS (
    SELECT src.media_id, ep.season_number, count(*) AS total,
        count(*) FILTER (WHERE (
            CAST(ep.tmdb_data->>'tracking_import_released' AS boolean) IS TRUE
            OR left(nullif(ep.release_date, ''), 10) <= :today AND NOT coalesce(ep.release_date = ANY(src.late), false)
            OR ep.release_date = ANY(src.early)
        ) AND EXISTS (
            SELECT FROM watch_events v WHERE v.user_id = :owner AND v.media_id = ep.id AND v.completed
        )) AS watched
    FROM matched m JOIN sources src ON src.media_id = m.media_id
    JOIN media ep ON ep.id = m.episode_id AND ep.season_number > 0
    WHERE ep.release_date IS NOT NULL OR CAST(ep.tmdb_data->>'tracking_import_released' AS boolean) IS TRUE
    GROUP BY src.media_id, ep.season_number
)
SELECT (SELECT jsonb_agg(to_jsonb(reconciled)) FROM reconciled) AS reconciled,
       (SELECT jsonb_agg(to_jsonb(counts)) FROM counts) AS counts,
       ARRAY(SELECT DISTINCT media_id FROM watch_events
             WHERE user_id = :owner AND media_id = ANY(:movies) AND completed) AS completed_movies
""").bindparams(bindparam('series', type_=JSONB), bindparam('movies', type_=ARRAY(Integer)))


def series_request(row, data, release, *, placement, legacy, progress):
    tmdb_ids, tvdb_ids = [], []
    provider_ids = data.get('tracking_episode_ids') or []
    if data.get('tracking_catalogue_provider') == 'tvdb':
        tvdb_ids = provider_ids
    else:
        tmdb_ids = provider_ids
    early, late = release.boundary_adjustments()
    return dict(media_id=row.id, tmdb_ids=tmdb_ids, tvdb_ids=tvdb_ids,
                local_ids=data.get('tracking_import_episode_media_ids') or [],
                early=early, late=late, placement=placement, legacy=legacy, progress=progress)


async def load(db, owner, series, movies, today):
    if not series and not movies:
        return {}, {}, set()
    row = (await db.execute(_MEMBERSHIP_FACTS, dict(owner=owner, series=series, movies=movies, today=today))).one()
    reconciled, counts = defaultdict(list), defaultdict(dict)
    for season in row.reconciled or []:
        reconciled[season['media_id']].append(SimpleNamespace(**season))
    for season in row.counts or []:
        counts[season['media_id']][season['season_number']] = (season['total'], season['watched'])
    return reconciled, counts, set(row.completed_movies)

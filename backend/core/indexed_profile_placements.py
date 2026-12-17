"""Fenced publication of compact, indexed profile list placements."""

import asyncio
import logging
from dataclasses import asdict
from datetime import date, datetime, time, timezone

from sqlalchemy import bindparam, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.types import Integer

from core import indexed_profile_cards, list_categories, read_models, screen_list, screen_list_resident, tracking_projection
from core.episode_release import EpisodeRelease
from core.game_source_cache import session_factory
from core.movie_profile_window import MOVIE_MEMBERS
from core.tracking_access import SCREEN_WINDOW_AUTHORITY, authorized_screen_window_header


MAX_BATCH = 32
_WORKERS = 2
_pending = set()
_logger = logging.getLogger(__name__)
_LOCK = text("SELECT pg_try_advisory_xact_lock(:namespace, :number)")
_UPSERT = text("""
INSERT INTO screen_profile_placements
    (user_id, media_id, base_title, anime, valid_until, dependencies, episode_ids, watched_ids, placement, stale, deleted)
VALUES (:owner, :media, :title, :anime, :valid_until, :dependencies, :episode_ids, :watched_ids, :placement, false, false)
ON CONFLICT (user_id, media_id) DO UPDATE SET
    base_title = EXCLUDED.base_title, anime = EXCLUDED.anime,
    valid_until = EXCLUDED.valid_until, dependencies = EXCLUDED.dependencies,
    episode_ids = EXCLUDED.episode_ids, watched_ids = EXCLUDED.watched_ids, placement = EXCLUDED.placement,
    stale = false, deleted = false
""").bindparams(bindparam('dependencies', type_=JSONB), bindparam('placement', type_=JSONB))
_SYNC_PLACEMENT_DEPS = text("""
    WITH desired AS (
        SELECT media_id, scope, source_id
        FROM jsonb_to_recordset(:deps) AS keys(media_id integer, scope text, source_id bigint)
    ), removed AS (
        DELETE FROM screen_profile_placement_dependencies AS dep
        WHERE dep.user_id = :owner AND dep.media_id = ANY(:ids)
          AND NOT EXISTS (
              SELECT 1 FROM desired d
              WHERE d.media_id = dep.media_id AND d.scope = dep.scope AND d.source_id = dep.source_id
          )
    )
    INSERT INTO screen_profile_placement_dependencies (scope, source_id, user_id, media_id)
    SELECT d.scope, d.source_id, :owner, d.media_id
    FROM desired d
    ON CONFLICT (scope, source_id, user_id, media_id) DO NOTHING
""").bindparams(bindparam('deps', type_=JSONB), bindparam('ids', type_=ARRAY(Integer)))
_DELETE_ROWS = text('DELETE FROM screen_profile_placement_rows WHERE user_id = :owner AND media_id = ANY(:ids)').bindparams(
    bindparam('ids', type_=ARRAY(Integer)))
_DELETE_TITLES = text('DELETE FROM screen_profile_placements WHERE user_id = :owner AND media_id = ANY(:ids)').bindparams(
    bindparam('ids', type_=ARRAY(Integer)))
_INSERT = text("""
INSERT INTO screen_profile_placement_rows
    (user_id, media_id, row_id, ordinal, title, status, score, progress, updated_at, year, genres, favorite)
VALUES (:owner, :media, :row_id, :ordinal, :title, :status, :score, :progress, :updated_at, :year, :genres, :favorite)
""")


_STALE_TITLES = text("""
WITH tracked AS (
    SELECT e.media_id FROM tracked_entries e JOIN media m ON m.id = e.media_id
    WHERE e.user_id = :owner AND e.media_id > :after AND m.media_type = 'series'
), candidates AS MATERIALIZED (
    SELECT coalesce(t.media_id, p.media_id) AS media_id, p.valid_until, p.stale, p.deleted,
           p.episode_ids, p.watched_ids, t.media_id IS NULL OR p.media_id IS NULL AS missing
    FROM tracked t FULL JOIN (
        SELECT p.* FROM screen_profile_placements p JOIN media m ON m.id = p.media_id
        WHERE p.user_id = :owner AND p.media_id > :after AND m.media_type = 'series'
    ) p USING (media_id)
), episode_evidence AS MATERIALIZED (
    SELECT c.media_id, e.id, e.id = ANY(c.watched_ids) AS completed
    FROM candidates c CROSS JOIN LATERAL unnest(c.episode_ids) AS e(id)
), watched AS MATERIALIZED (
    SELECT DISTINCT media_id FROM watch_events WHERE user_id = :owner AND completed
)
SELECT media_id FROM candidates WHERE missing OR stale OR deleted OR valid_until <= :now
UNION
SELECT e.media_id FROM episode_evidence e LEFT JOIN watched w ON w.media_id = e.id
WHERE (w.media_id IS NOT NULL) IS DISTINCT FROM e.completed
ORDER BY 1 LIMIT :limit
""")


async def refresh_batch(engine, owner, *, now=None):
    """Refresh at most one batch, with one snapshot for selection and publication."""
    return len(await _refresh_batch(engine, owner, after=0, now=now))


async def _refresh_batch(engine, owner, *, after, now=None):
    now = now or datetime.now(timezone.utc)
    async with session_factory(engine).begin() as db:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        if not await db.scalar(_LOCK, dict(namespace=724171, number=owner)):
            return []
        for slot in range(_WORKERS):
            if await db.scalar(_LOCK, dict(namespace=724172, number=slot)):
                break
        else:
            return []
        if not await db.scalar(text("SELECT enabled FROM screen_profile_placement_activation")):
            return []
        pending = list(await db.scalars(_STALE_TITLES, dict(owner=owner, now=now, after=after, limit=MAX_BATCH)))
        if not pending or not await publish_titles(db, owner, pending, now=now):
            return []
        return pending


async def refresh_requested_owner(engine, owner):
    key = (engine, owner)
    if key in _pending or len(_pending) >= _WORKERS:
        return
    _pending.add(key)
    try:
        # Keep each transaction small while allowing a large list to settle
        # without requiring one visit for every batch.
        async with asyncio.timeout(5):
            after = 0
            while len(batch := await _refresh_batch(engine, owner, after=after)) == MAX_BATCH:
                after = batch[-1]
                await asyncio.sleep(0)
    except (TimeoutError, SQLAlchemyError) as error:
        _logger.warning('Indexed profile placement deferred for owner %s (%s)', owner, type(error).__name__)
    finally:
        _pending.discard(key)


_INDEXED_PAGE = SCREEN_WINDOW_AUTHORITY + """
covered AS MATERIALIZED (
    SELECT t.media_id, p.user_id, p.base_title, p.anime, p.valid_until, p.stale, p.deleted, p.episode_ids, p.watched_ids
    FROM allowed a JOIN tracked_entries t ON t.user_id = a.id
    JOIN media m ON m.id = t.media_id AND m.media_type = 'series'
    LEFT JOIN screen_profile_placements p ON p.user_id = a.id AND p.media_id = t.media_id
), episode_evidence AS MATERIALIZED (
    SELECT e.id, e.id = ANY(p.watched_ids) AS completed
    FROM covered p CROSS JOIN LATERAL unnest(p.episode_ids) AS e(id)
), readiness AS MATERIALIZED (
    SELECT EXISTS (SELECT FROM screen_profile_placement_activation)
        AND NOT EXISTS (SELECT FROM covered WHERE user_id IS NULL OR stale OR deleted OR valid_until <= statement_timestamp())
        AND NOT EXISTS (
            SELECT FROM episode_evidence e WHERE EXISTS (
                SELECT FROM watch_events w WHERE w.user_id = (SELECT id FROM allowed)
                    AND w.media_id = e.id AND w.completed
            ) IS DISTINCT FROM e.completed
        ) AS ready
), movies AS (
    {movie_members}
), members AS MATERIALIZED (
    SELECT r.media_id, r.row_id, r.ordinal, r.title, r.status, r.score, r.progress, r.updated_at,
           r.year, r.genres, r.favorite, p.base_title, false AS is_movie
    FROM readiness gate JOIN covered p ON gate.ready
    JOIN screen_profile_placement_rows r ON r.user_id = p.user_id AND r.media_id = p.media_id
    WHERE (SELECT show_anime FROM allowed) OR NOT p.anime
    UNION ALL
    SELECT m.id, m.id, 0, m.title, m.status, CASE WHEN m.score > 0 THEN m.score::double precision END,
           m.progress::integer, m.updated_at, m.year, m.genres, m.favorite, m.title, true
    FROM readiness gate JOIN movies m ON gate.ready AND :combined
), filtered AS MATERIALIZED (
    SELECT * FROM members WHERE (CAST(:status AS text) IS NULL OR status = :status)
        AND strpos(title, :needle) > 0 AND (:genre = '' OR :genre = ANY(genres))
        AND (CAST(:year AS text) IS NULL OR year = :year) AND (NOT :favorites OR favorite)
){resident_budget}, page AS (
    SELECT row_id, media_id, row_number() OVER (ORDER BY {order}) AS position FROM filtered
    ORDER BY {order} LIMIT {page_limit} OFFSET :offset
)
""" + indexed_profile_cards.CARD_FACTS + """
SELECT t.*, ready, EXISTS (SELECT FROM screen_profile_placement_activation) AS active,
    (SELECT categories FROM prefs) AS categories,
    EXISTS (SELECT FROM follows WHERE follower_id = :viewer AND following_id = t.id) AS following,
    EXISTS (SELECT FROM follows WHERE follower_id = t.id AND following_id = :viewer) AS follows_you,
    (SELECT combine_lists FROM tracking_preferences WHERE user_id = t.id) AS combine_lists,
    ARRAY(SELECT row_id FROM page ORDER BY position) AS ids,
    (SELECT jsonb_agg(to_jsonb(cards)) FROM cards) AS cards,
    (SELECT jsonb_agg(to_jsonb(detailed_episodes) ORDER BY episode_number) FROM detailed_episodes) AS detailed,
    (SELECT count(*) FROM filtered) AS total,
    (SELECT jsonb_object_agg(status, n) FROM (SELECT status, count(*) n FROM members GROUP BY status) s) AS status_counts,
    (SELECT jsonb_object_agg(status, n) FROM (SELECT status, count(*) n FROM filtered GROUP BY status) s) AS group_counts,
    ARRAY(SELECT DISTINCT unnest(genres) FROM members) AS genres,
    ARRAY(SELECT DISTINCT year FROM members WHERE year IS NOT NULL) AS years{resident_index}
FROM target t CROSS JOIN readiness
"""

# Independent episode lookups may exceed the prepared history estimate. Only
# the live window can contain those lookups when it would grow into a full seed.
_RESIDENT_EPISODE_BUDGET = """
    AND (SELECT coalesce(sum(cardinality(episode_ids)),0) FROM covered) <= 1500
    AND NOT EXISTS (
        SELECT FROM (
            SELECT row_id, media_id, row_number() OVER (ORDER BY {order}) AS position FROM filtered
        ) tail
        JOIN screen_profile_placements p ON p.media_id=tail.media_id AND p.user_id=(SELECT id FROM allowed)
        JOIN LATERAL (
            SELECT m.id AS media_id, m.tmdb_id, m.tvdb_air_schedule,
                   coalesce(nullif(m.tmdb_data->>'status',''),m.status) AS release_status
            FROM media m WHERE m.id=tail.media_id
        ) s ON true
        CROSS JOIN LATERAL jsonb_array_elements(p.placement->'active') item
        CROSS JOIN LATERAL (SELECT item->0 AS season) facts
        WHERE tail.position > :limit
          AND tail.row_id=-(s.media_id::bigint * 2097152 + CAST(season->>'number' AS integer))
          AND """ + indexed_profile_cards.NEEDS_DETAILED_SEASON + """
    )
"""


async def select_page(db, username, viewer, scope, *, status, sort, q, genre, year, favorites, offset, limit,
                      include_resident_list=False):
    primary = {'title': 'base_title, media_id, ordinal', 'progress': 'progress DESC, row_id',
               'score': 'score DESC NULLS LAST, row_id', 'updated': 'updated_at DESC NULLS LAST, row_id'}[sort]
    ordering = """coalesce((SELECT min(ord) FROM prefs,jsonb_array_elements_text(
        categories->'order') WITH ORDINALITY AS item(key,ord) WHERE item.key=filtered.status),
        1000000+array_position(CAST(:defaults AS text[]),status)), """ + primary
    sql = _INDEXED_PAGE.replace('{order}', ordering).replace('{movie_members}', MOVIE_MEMBERS)
    needle = q.strip().lower()
    resident = include_resident_list and offset == 0 and not (status or needle or genre or year or favorites)
    params = dict(username=username, viewer=viewer.id if viewer else -1,
        sort_progress=sort == 'progress', sort_score=sort == 'score',
        combined=scope == 'all', defaults=list(screen_list.SCREEN_STATUSES), status=status, needle=needle,
        genre=genre, year=year, favorites=favorites, offset=offset, limit=limit)
    budget = _RESIDENT_EPISODE_BUDGET.replace('{order}', ordering) if resident else ''
    sql = screen_list_resident.window_sql(sql, params, enabled=resident, indexed=True, extra_budget=budget)
    row = (await db.execute(text(sql), params)).one_or_none()
    header = authorized_screen_window_header(row, viewer)
    presentation = list_categories.resolve('screen', preferences={'list_categories': {'screen': row.categories}})
    if not row.ready:
        return header, presentation, row.show_anime, row.active, None
    summary = dict(offset=offset, total=row.total, status_counts=row.status_counts or {}, group_counts=row.group_counts or {},
                   genres=sorted(row.genres), years=sorted(row.years, reverse=True))
    results = indexed_profile_cards.present(row.cards, row.detailed, row.ids, row.owner)
    if resident:
        page = {**summary, 'profile': header, 'category_presentation': presentation}
        return header, presentation, row.show_anime, row.active, screen_list_resident.attach(
            page, results, row.resident_index, limit)
    return header, presentation, row.show_anime, row.active, {**summary, 'results': results}


def _pair(owner, identifier):
    return (owner << 32) | (identifier & 0xFFFFFFFF)


def _sources(owner, row, data):
    sources = {
        read_models.Source('screen_placement_entry', _pair(owner, row.id)),
        read_models.Source('media', row.id),
    }
    sources.add(read_models.Source('screen_placement_seasons', row.id))
    provider = 'tvdb' if data.get('tracking_catalogue_provider') == 'tvdb' else 'tmdb'
    sources.update(read_models.Source(f'screen_placement_{provider}_episode', episode)
                   for episode in data.get('tracking_episode_ids') or ())
    sources.update(read_models.Source('screen_placement_local_episode', episode)
                   for episode in data.get('tracking_import_episode_media_ids') or ())
    return sources


def _release_deadline(schedule, episodes, now):
    release = EpisodeRelease(schedule, today=now.astimezone().date(), now=now)
    deadlines = []
    for episode in episodes:
        if not episode.watched or not episode.release_date or release.is_released(episode.release_date, episode.imported):
            continue
        try:
            day = date.fromisoformat(episode.release_date[:10])
        except ValueError:
            continue
        timed = release.air_at(episode.release_date)
        boundary = timed or datetime.combine(day, time.min).astimezone(timezone.utc)
        if boundary > now:
            deadlines.append(boundary)
    return min(deadlines, default=None)


async def publish_titles(db, owner, media_ids, *, now=None):
    """Replace only the selected parents. Caller holds a repeatable-read transaction."""
    ids = sorted(set(media_ids))
    if not ids or len(ids) > MAX_BATCH:
        raise ValueError(f'Publish between 1 and {MAX_BATCH} titles at a time')
    now = now or datetime.now(timezone.utc)
    inputs = await screen_list.member_inputs(db, owner, 'series', progress=True, cap=None, include_anime=True, media_ids=ids)
    history = await screen_list.episode_history(db, owner, [data for _, data in inputs])
    # Fence deleted memberships too, so a concurrent re-add cannot win over an
    # older deletion in a later publisher transaction.
    all_sources = {read_models.Source('screen_placement_entry', _pair(owner, identifier)) for identifier in ids}
    facts = {}
    for row, data in inputs:
        episodes = history(data)
        sources = _sources(owner, row, data)
        facts[row.id] = (sources, tracking_projection.is_anime_data(data),
                         _release_deadline(row.tvdb_air_schedule, episodes, now), episodes)
        all_sources.update(sources)
    expected = await read_models.observe_sources(db, all_sources)
    placements = {}
    members = await screen_list.project_members(db, owner, inputs, show_anime=True, progress=True, cap=None,
                                                placements=placements, now=now)
    await db.execute(text("SET LOCAL lock_timeout = '50ms'"))
    if not await read_models.lock_sources(db, expected):
        return False

    title_rows = []
    member_rows = []
    for row, _ in inputs:
        sources, anime, deadline, episodes = facts[row.id]
        episode_ids = sorted(episode.id for episode in episodes)
        watched_ids = sorted(episode.id for episode in episodes if episode.watched)
        placement = placements.get(row.id)
        title_rows.append(dict(owner=owner, media=row.id, title=row.title, anime=anime, valid_until=deadline,
            dependencies=read_models.encode_dependencies({source: expected[source] for source in sources}),
            episode_ids=episode_ids, watched_ids=watched_ids,
            placement=asdict(placement) if placement else None))
    ordinals = {}
    for member in members:
        media_id = screen_list.media_id_for_row(member.id)
        member_rows.append(dict(owner=owner, media=media_id, row_id=member.id, ordinal=ordinals.get(media_id, 0),
            title=member.title, status=member.status, score=member.score, progress=member.progress,
            updated_at=member.updated, year=member.year or None, genres=member.genres, favorite=member.favorite))
        ordinals[media_id] = ordinals.get(media_id, 0) + 1
    await db.execute(_DELETE_TITLES, dict(owner=owner, ids=sorted(set(ids) - facts.keys())))
    await db.execute(_DELETE_ROWS, dict(owner=owner, ids=ids))
    if title_rows:
        await db.execute(_UPSERT, title_rows)
        dep_rows = [
            {'media_id': row.id, 'scope': source.scope, 'source_id': source.source_id}
            for row, _ in inputs
            for source in sorted(facts[row.id][0])
        ]
        await db.execute(_SYNC_PLACEMENT_DEPS, dict(owner=owner, ids=[row.id for row, _ in inputs], deps=dep_rows))
    if member_rows:
        await db.execute(_INSERT, member_rows)
    return True

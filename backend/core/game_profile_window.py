"""Authorized Games list window composed in one PostgreSQL snapshot."""
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import text

from core import game_tracking, list_categories
from core.profile_images import configured_background_url
from models.catalogue import CatalogueEntity
from models.games import GameChildState, GameEntry
from schemas_games import GameListIndexOut, GameListOut

_RESIDENT_LIMIT = 160
_RESIDENT_BYTES = 160 * 1024
_RESIDENT_CATALOGUE_BYTES = 512 * 1024

# Only compact membership and sort fields cross the whole list. Join display
# and editor payloads after applying the requested ordering and limit.
_MEMBERS = """
    SELECT m.*, c.title, c.year, c.genres, f.work_id IS NOT NULL AS favorite
    FROM allowed a
    CROSS JOIN LATERAL (
        SELECT work_id, status, score, total_seconds, updated_at, NULL::integer AS base_work_id
        FROM game_entries WHERE user_id = a.id
        UNION ALL
        SELECT work_id, status, score, NULL, updated_at, base_work_id FROM game_child_states
        WHERE user_id = a.id AND base_entry_id IS NOT NULL
    ) m
    JOIN game_list_facts c ON c.id = m.work_id
    LEFT JOIN game_favorites f ON f.user_id = a.id AND f.work_id = m.work_id
"""

_WINDOW = """
WITH target AS (
    SELECT u.id, u.username, u.id = :viewer AS owner, p.privacy_level = 'public' AS public,
           p.profile_color, p.avatar_path IS NOT NULL AS has_avatar, p.background_url, p.background_crop
    FROM users u LEFT JOIN user_profiles p ON p.user_id = u.id WHERE u.username = :username
), allowed AS (
    SELECT * FROM target WHERE owner OR public
), preferences AS (
    SELECT s.preferences->'list_categories'->'game' AS categories
    FROM allowed a LEFT JOIN user_settings s ON s.user_id = a.id
), members AS ({members}), filtered AS (
    SELECT * FROM members
    WHERE (CAST(:status AS text) IS NULL OR status = :status)
      AND strpos(title, lower(:search)) > 0
      AND (:genre = '' OR :genre = ANY(genres))
      AND (CAST(:year AS text) IS NULL OR year = :year)
      AND (NOT :favorites OR favorite)
){resident_budget}, page AS (
    SELECT work_id, row_number() OVER (ORDER BY {ordering}, work_id) AS position
    FROM filtered ORDER BY {ordering}, work_id LIMIT {page_limit} OFFSET :offset
), unlock_counts AS (
    SELECT x.work_id, count(*) AS exact_count
    FROM allowed a JOIN game_achievement_unlocks x ON x.user_id = a.id
    JOIN game_achievements d ON d.id = x.achievement_id AND d.active
    WHERE x.work_id IN (SELECT work_id FROM page)
    GROUP BY x.work_id
), cards AS (
    SELECT w.position, c.id, c.name, {attributes} AS attributes, c.image_url, c.protected_fields,
           CASE WHEN e.id IS NOT NULL THEN
               jsonb_build_object('status', e.status, 'score', e.score, 'start_date', e.start_date,
                   'finish_date', e.finish_date, 'total_seconds', e.total_seconds,
                   'completion_seconds', e.completion_seconds, 'completion_observed_at', e.completion_observed_at,
                   'completion_source', e.completion_source, 'replay_count', e.replay_count,
                   'achievement_mode', e.achievement_mode, 'achievement_count', e.achievement_count,
                   'achievement_percentage', e.achievement_percentage, 'updated_at', e.updated_at)
               || CASE WHEN a.owner THEN jsonb_build_object('notes', e.notes, 'revision', e.revision)
                       ELSE '{}' END
           END AS entry,
           CASE WHEN a.owner THEN to_jsonb(ch) ELSE to_jsonb(ch) - 'revision' END AS child,
           CASE WHEN a.owner THEN p.game_banners->>CAST(c.id AS text) END AS pin,
           f.work_id IS NOT NULL AS favorite,
           coalesce(x.exact_count, 0) AS exact_count
    FROM page w JOIN catalogue_entities c ON c.id = w.work_id AND c.kind = 'game'
    CROSS JOIN allowed a
    LEFT JOIN unlock_counts x ON x.work_id = c.id
    LEFT JOIN user_profiles p ON a.owner AND p.user_id = a.id
    LEFT JOIN game_entries e ON e.user_id = a.id AND e.work_id = c.id
    LEFT JOIN game_child_states ch ON ch.user_id = a.id AND ch.work_id = c.id
    LEFT JOIN game_favorites f ON f.user_id = a.id AND f.work_id = c.id
)
SELECT t.id, t.username, t.owner, t.public, t.profile_color, t.has_avatar, t.background_url, t.background_crop,
       (SELECT image_cache_enabled FROM global_settings WHERE id = 1) AS image_cache_enabled,
       EXISTS(SELECT FROM follows WHERE follower_id = :viewer AND following_id = t.id) AS following,
       EXISTS(SELECT FROM follows WHERE follower_id = t.id AND following_id = :viewer) AS follows_you,
       (SELECT combine_lists FROM tracking_preferences WHERE user_id = t.id) AS combine_lists,
       (SELECT categories FROM preferences) AS categories, (SELECT count(*) FROM filtered) AS total,
       (SELECT jsonb_object_agg(status, n) FROM (SELECT status, count(*) n FROM members GROUP BY status) s) AS counts,
       (SELECT jsonb_object_agg(status, n) FROM (SELECT status, count(*) n FROM filtered WHERE :grouped GROUP BY status) s) AS groups,
       ARRAY(SELECT DISTINCT unnest(genres) FROM members) AS genres,
       ARRAY(SELECT DISTINCT year FROM members WHERE year ~ '^[0-9]{4}$') AS years,
       (SELECT jsonb_agg(to_jsonb(cards) ORDER BY position) FROM cards) AS cards{resident_index}
FROM target t
"""


_RESIDENT_INDEX = """,
    CASE WHEN (SELECT fits FROM resident_budget) THEN (
        SELECT coalesce(jsonb_agg(jsonb_build_array(work_id,title,status,score,total_seconds,
            updated_at,CASE WHEN year ~ '^[0-9]{4}$' THEN year END,genres,favorite,base_work_id,rank)
            ORDER BY rank), '[]'::jsonb)
        FROM (SELECT *, row_number() OVER (ORDER BY title,work_id) AS rank FROM members) ranked
    ) END AS resident_index
"""

# Reject large notes and catalogue records before assembling their editor/card JSON.
# The exact response budget also accounts for escaping and the projected card fields.
_RESIDENT_BUDGET = """, resident_candidates AS MATERIALIZED (
    SELECT c.id, {list_attributes} AS attributes
    FROM catalogue_entities c WHERE c.id IN (SELECT work_id FROM members)
      AND (SELECT count(*) FROM members) <= :resident_limit
), resident_budget AS MATERIALIZED (
    SELECT CASE WHEN (SELECT count(*) FROM members) <= :resident_limit THEN (
        SELECT coalesce(sum(420 + octet_length(c.name) + coalesce(octet_length(c.image_url),0)
                            + coalesce(octet_length(e.notes),0)),0) <= :resident_bytes
            AND coalesce(sum(octet_length(r.attributes::text)),0) <= :resident_catalogue_bytes
        FROM resident_candidates r JOIN catalogue_entities c ON c.id=r.id CROSS JOIN allowed a
        LEFT JOIN game_entries e ON e.user_id=a.id AND e.work_id=r.id AND a.owner
    ) ELSE false END AS fits
)"""

# Only candidate rows use this allowlist. The presenter needs these fields for
# title capabilities, cover/editor artwork and achievement display.
_LIST_ATTRIBUTES = """coalesce((SELECT jsonb_object_agg(key,value) FROM jsonb_each(c.attributes)
    WHERE key IN ('release_date','release_quarter','release_date_precision','genres','game_class',
        'mobile_only','platforms','ports','game_type','category','backdrop_path','artwork',
        'artwork_policy_version','scene_artwork','steamgriddb_hero','achievement_catalogue',
        'steam_progress_apps','steam_progress_totals')), '{}'::jsonb)"""


async def window(db, username, viewer, *, status, sort, q, genre, year, favorites, grouped, offset, limit,
                 include_resident_list=False):
    ordering = {'title': 'title', 'progress': 'total_seconds DESC NULLS LAST',
                'score': 'score DESC NULLS LAST', 'updated': 'updated_at DESC'}[sort]
    if grouped:
        # Stored categories precede the remaining defaults, as in list_categories.resolve.
        ordering = """coalesce((SELECT min(ord) FROM preferences, jsonb_array_elements_text(
            categories->'order') WITH ORDINALITY AS item(key, ord) WHERE item.key = filtered.status),
            1000000 + array_position(CAST(:defaults AS text[]), status)), """ + ordering
    params = dict(username=username, viewer=viewer.id, status=status, search=q.strip(), genre=genre,
                  year=year, favorites=favorites, grouped=grouped, limit=limit, offset=offset,
                  defaults=[key for key, _, _ in list_categories.DEFINITIONS['game']])
    resident = include_resident_list and grouped and not (offset or status or q.strip() or genre or year or favorites)
    page_limit = ':limit'
    if resident:
        params['resident_limit'] = _RESIDENT_LIMIT
        params['resident_bytes'] = _RESIDENT_BYTES
        params['resident_catalogue_bytes'] = _RESIDENT_CATALOGUE_BYTES
        page_limit = 'CASE WHEN (SELECT fits FROM resident_budget) THEN greatest(:resident_limit,:limit) ELSE :limit END'
    sql = (_WINDOW.replace('{members}', _MEMBERS).replace('{ordering}', ordering)
           .replace('{attributes}', 'CASE WHEN (SELECT fits FROM resident_budget) THEN '
                    '(SELECT attributes FROM resident_candidates WHERE id=c.id) '
                    f'ELSE {_LIST_ATTRIBUTES} END' if resident else _LIST_ATTRIBUTES)
           .replace('{resident_budget}', _RESIDENT_BUDGET.replace('{list_attributes}', _LIST_ATTRIBUTES) if resident else '')
           .replace('{page_limit}', page_limit).replace('{resident_index}', _RESIDENT_INDEX if resident else ''))
    row = (await db.execute(text(sql), params)).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, 'Profile not found')
    if not row.owner and not row.public:
        raise HTTPException(403, 'This profile is private')
    results = []
    for card in row.cards or []:
        entity = CatalogueEntity(**{key: card[key] for key in ('id', 'name', 'attributes', 'image_url', 'protected_fields')})
        entry = GameEntry(**card['entry']) if card['entry'] else GameChildState(**card['child'])
        results.append(game_tracking.present(entity, entry, owner=row.owner, pinned_banner=card['pin'],
                                             favorite=card['favorite'], exact_count=card['exact_count']))
    profile = SimpleNamespace(user_id=row.id, background_url=row.background_url)
    header = dict(id=row.id, username=row.username, display_name=row.username, owner=row.owner,
                  following=row.following, follows_you=row.follows_you, combine_lists=row.combine_lists is not False,
                  has_avatar=row.has_avatar, background_crop=row.background_crop, profile_color=row.profile_color or '#3db4f2',
                  background_url=configured_background_url(profile, SimpleNamespace(image_cache_enabled=row.image_cache_enabled)))
    counts = row.counts or {}
    presentation = list_categories.resolve(preferences={'list_categories': {'game': row.categories}}, counts=counts)
    response = GameListOut(results=results[:limit], profile=header, category_presentation=presentation, total=row.total,
                       offset=offset, limit=limit, status_counts=counts, group_counts=row.groups or {},
                       genres=sorted(row.genres), years=sorted(row.years, reverse=True))
    if resident and row.resident_index is not None and len({card.subject.catalogue_id for card in results}) == row.total:
        response.local_filter_index = GameListIndexOut(complete=True, results=row.resident_index)
        response.resident_rows = [card.model_dump(mode='json', exclude_none=True) for card in results[limit:]]
        if len(response.model_dump_json().encode()) <= _RESIDENT_BYTES:
            return response
        response.local_filter_index = None
        response.resident_rows = None
    return response


_COMPARE_SQL = """
WITH target AS (
    SELECT u.id, u.username, u.id = :viewer AS owner, p.privacy_level = 'public' AS public,
           p.profile_color, p.avatar_path IS NOT NULL AS has_avatar, p.background_url, p.background_crop
    FROM users u LEFT JOIN user_profiles p ON p.user_id = u.id WHERE u.username = :username
), allowed AS (
    SELECT * FROM target WHERE NOT owner AND public
), target_members AS (
    SELECT m.work_id, m.status, m.score, m.total_seconds, m.base_work_id,
           f.work_id IS NOT NULL AS favorite
    FROM allowed a
    CROSS JOIN LATERAL (
        SELECT work_id, status, score, total_seconds, NULL::integer AS base_work_id
        FROM game_entries WHERE user_id = a.id
        UNION ALL
        SELECT work_id, status, score, NULL, base_work_id FROM game_child_states
        WHERE user_id = a.id AND base_entry_id IS NOT NULL
    ) m
    LEFT JOIN game_favorites f ON f.user_id = a.id AND f.work_id = m.work_id
), viewer_members AS (
    SELECT m.work_id, m.status, m.score, m.total_seconds, m.base_work_id,
           f.work_id IS NOT NULL AS favorite
    FROM (
        SELECT work_id, status, score, total_seconds, NULL::integer AS base_work_id
        FROM game_entries WHERE user_id = :viewer
        UNION ALL
        SELECT work_id, status, score, NULL, base_work_id FROM game_child_states
        WHERE user_id = :viewer AND base_entry_id IS NOT NULL
    ) m
    LEFT JOIN game_favorites f ON f.user_id = :viewer AND f.work_id = m.work_id
), target_filtered AS (
    SELECT t.*, c.title, c.year, c.genres
    FROM target_members t
    JOIN game_list_facts c ON c.id = t.work_id
    WHERE (CAST(:status AS text) IS NULL OR t.status = :status)
      AND (:search = '' OR strpos(c.title, lower(:search)) > 0)
      AND (:genre = '' OR :genre = ANY(c.genres))
      AND (CAST(:year AS text) IS NULL OR c.year = :year)
      AND (NOT :favorites OR t.favorite)
), viewer_filtered AS (
    SELECT v.*, c.title, c.year, c.genres
    FROM viewer_members v
    JOIN game_list_facts c ON c.id = v.work_id
    WHERE (CAST(:status AS text) IS NULL OR v.status = :status)
      AND (:search = '' OR strpos(c.title, lower(:search)) > 0)
      AND (:genre = '' OR :genre = ANY(c.genres))
      AND (CAST(:year AS text) IS NULL OR c.year = :year)
      AND (NOT :favorites OR v.favorite)
), joined AS (
    SELECT
        coalesce(t.work_id, v.work_id) AS id,
        coalesce(t.status, v.status) AS status,
        t.score AS score,
        v.score AS compare_score,
        coalesce(t.year, v.year) AS year,
        coalesce(t.total_seconds, v.total_seconds) AS total_seconds,
        coalesce(t.genres, v.genres) AS genres,
        coalesce(t.favorite, v.favorite, false) AS favorite,
        coalesce(t.base_work_id, v.base_work_id) AS base_work_id,
        e.name AS title,
        e.image_url AS image_url
    FROM target_filtered t
    FULL OUTER JOIN viewer_filtered v ON v.work_id = t.work_id
    JOIN catalogue_entities e ON e.id = coalesce(t.work_id, v.work_id) AND e.kind = 'game'
    WHERE (:show_all OR (t.score IS NOT NULL AND v.score IS NOT NULL))
)
SELECT t.id, t.username, t.owner, t.public, t.profile_color, t.has_avatar, t.background_url, t.background_crop,
       (SELECT image_cache_enabled FROM global_settings WHERE id = 1) AS image_cache_enabled,
       EXISTS(SELECT FROM follows WHERE follower_id = :viewer AND following_id = t.id) AS following,
       EXISTS(SELECT FROM follows WHERE follower_id = t.id AND following_id = :viewer) AS follows_you,
       (SELECT combine_lists FROM tracking_preferences WHERE user_id = t.id) AS combine_lists,
       (SELECT coalesce(profile_color, '#3db4f2') FROM user_profiles WHERE user_id = :viewer) AS viewer_profile_color,
       (SELECT coalesce(jsonb_agg(jsonb_build_object(
            'id', j.id, 'title', coalesce(j.title, ''), 'type', 'game',
            'status', j.status, 'score', j.score, 'compare_score', j.compare_score,
            'year', CASE WHEN j.year ~ '^[0-9]{4}$' THEN j.year END,
            'image_url', j.image_url, 'total_seconds', j.total_seconds,
            'genres', to_jsonb(coalesce(j.genres, ARRAY[]::text[])),
            'favorite', j.favorite, 'base_work_id', j.base_work_id
        ) ORDER BY
            (CASE WHEN :sort = 'viewer' THEN j.compare_score ELSE j.score END) IS NULL,
            (CASE WHEN :sort = 'viewer' THEN j.compare_score ELSE j.score END) DESC NULLS LAST,
            lower(coalesce(j.title, '')),
            j.id
        ), '[]'::jsonb) FROM joined j) AS rows
FROM target t
"""


async def compare_games_fast(db, username, viewer, *, show_all, sort, status, q, genre, year, favorites):
    """Compare two users' Games lists in one compact SQL join without hydrating full entities."""
    params = dict(
        username=username, viewer=viewer.id, show_all=bool(show_all), sort=sort,
        status=status, search=q.strip(), genre=genre, year=year, favorites=bool(favorites),
    )
    row = (await db.execute(text(_COMPARE_SQL), params)).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, 'Profile not found')
    if row.owner:
        raise HTTPException(400, 'A profile cannot be compared with itself')
    if not row.public:
        raise HTTPException(403, 'This profile is private')
    profile = SimpleNamespace(user_id=row.id, background_url=row.background_url)
    header = dict(
        id=row.id, username=row.username, display_name=row.username, owner=False,
        following=row.following, follows_you=row.follows_you,
        combine_lists=row.combine_lists is not False, has_avatar=row.has_avatar,
        background_crop=row.background_crop, profile_color=row.profile_color or '#3db4f2',
        background_url=configured_background_url(profile, SimpleNamespace(image_cache_enabled=row.image_cache_enabled)),
    )
    rows = list(row.rows or [])
    return {
        'results': rows,
        'total': len(rows),
        'profile': header,
        'viewer_profile_color': row.viewer_profile_color or '#3db4f2',
        'group_counts': {},
        'status_counts': {},
    }

"""Authorized Games list window composed in one PostgreSQL snapshot."""
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import text

from core import game_tracking, list_categories
from core.profile_images import configured_background_url
from models.catalogue import CatalogueEntity
from models.games import GameChildState, GameEntry
from schemas_games import GameListOut

# Only compact membership and sort fields cross the whole list. Join display
# and editor payloads after applying the requested ordering and limit.
_MEMBERS = """
    SELECT m.*, c.name, left(c.attributes->>'release_date', 4) AS year,
           c.attributes->'genres' AS genres, f.work_id IS NOT NULL AS favorite
    FROM allowed a
    CROSS JOIN LATERAL (
        SELECT work_id, status, score, total_seconds, updated_at FROM game_entries WHERE user_id = a.id
        UNION ALL
        SELECT work_id, status, score, NULL, updated_at FROM game_child_states
        WHERE user_id = a.id AND base_entry_id IS NOT NULL
    ) m
    JOIN catalogue_entities c ON c.id = m.work_id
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
      AND (:search = '' OR strpos(lower(name), lower(:search)) > 0)
      AND (:genre = '' OR genres @> jsonb_build_array(CAST(:genre AS text)))
      AND (CAST(:year AS text) IS NULL OR year = :year)
      AND (NOT :favorites OR favorite)
), page AS (
    SELECT work_id, row_number() OVER (ORDER BY {ordering}, work_id) AS position
    FROM filtered ORDER BY {ordering}, work_id LIMIT :limit OFFSET :offset
), unlock_counts AS (
    SELECT x.work_id, count(*) AS exact_count
    FROM allowed a JOIN game_achievement_unlocks x ON x.user_id = a.id
    JOIN game_achievements d ON d.id = x.achievement_id AND d.active
    WHERE x.work_id IN (SELECT work_id FROM page)
    GROUP BY x.work_id
), cards AS (
    SELECT w.position, c.id, c.name, c.attributes, c.image_url, c.protected_fields,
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
       ARRAY(SELECT DISTINCT value #>> '{}' FROM members CROSS JOIN LATERAL jsonb_array_elements(
           CASE WHEN jsonb_typeof(genres) = 'array' THEN genres ELSE '[]' END) value
           WHERE jsonb_typeof(value) = 'string') AS genres,
       ARRAY(SELECT DISTINCT year FROM members WHERE year ~ '^[0-9]{4}$') AS years,
       (SELECT jsonb_agg(to_jsonb(cards) ORDER BY position) FROM cards) AS cards
FROM target t
"""


async def window(db, username, viewer, *, status, sort, q, genre, year, favorites, grouped, offset, limit):
    ordering = {'title': 'lower(name)', 'progress': 'total_seconds DESC NULLS LAST',
                'score': 'score DESC NULLS LAST', 'updated': 'updated_at DESC'}[sort]
    if grouped:
        # Stored categories precede the remaining defaults, as in list_categories.resolve.
        ordering = """coalesce((SELECT min(ord) FROM preferences, jsonb_array_elements_text(
            categories->'order') WITH ORDINALITY AS item(key, ord) WHERE item.key = filtered.status),
            1000000 + array_position(CAST(:defaults AS text[]), status)), """ + ordering
    params = dict(username=username, viewer=viewer.id, status=status, search=q.strip(), genre=genre,
                  year=year, favorites=favorites, grouped=grouped, limit=limit, offset=offset,
                  defaults=[key for key, _, _ in list_categories.DEFINITIONS['game']])
    sql = _WINDOW.replace('{members}', _MEMBERS).replace('{ordering}', ordering)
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
                  image_cache_enabled=bool(row.image_cache_enabled),
                  background_url=configured_background_url(profile, SimpleNamespace(image_cache_enabled=row.image_cache_enabled)))
    counts = row.counts or {}
    presentation = list_categories.resolve(preferences={'list_categories': {'game': row.categories}}, counts=counts)
    return GameListOut(results=results, profile=header, category_presentation=presentation, total=row.total,
                       offset=offset, limit=limit, status_counts=counts, group_counts=row.groups or {},
                       genres=sorted(row.genres), years=sorted(row.years, reverse=True))

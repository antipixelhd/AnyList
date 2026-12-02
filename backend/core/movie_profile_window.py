"""Read one authorized movie-list window and its live viewer overlay."""
from datetime import datetime
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import text

from core import list_categories, screen_list, tracking_projection
from core.profile_images import configured_background_url
from core.tracking_editor import apply_editor_context
from models import Media, MediaType, TrackedEntry


_MEMBERS = """
    SELECT m.id, lower(m.title) AS title, e.status, e.updated_at,
           CASE WHEN left(m.release_date,4) ~ '^[0-9]{4}$' THEN left(m.release_date,4) END AS year,
           genres.names AS genres, e.favorite OR f.media_id IS NOT NULL AS favorite,
           CASE WHEN e.rating_mode = 'manual' THEN nullif(e.manual_score,0)
                ELSE (SELECT avg(CAST(value AS numeric)) FROM jsonb_each_text(e.season_scores)
                      WHERE CAST(key AS int)>0 AND CAST(value AS numeric)>0) END AS score,
           (e.progress <> 0 OR e.status='completed' OR
               (:sort_progress AND EXISTS (SELECT FROM watch_events v
                WHERE v.user_id=a.id AND v.media_id=m.id AND v.completed))) AS progress
    FROM allowed a JOIN tracked_entries e ON e.user_id=a.id JOIN media m ON m.id=e.media_id
    LEFT JOIN media_favorites f ON f.user_id=a.id AND f.media_id=m.id
    CROSS JOIN LATERAL (SELECT ARRAY(SELECT CASE WHEN jsonb_typeof(g)='string' THEN g #>> '{}'
        ELSE g->>'name' END FROM jsonb_array_elements(coalesce(nullif(m.tmdb_data->'genres','null'),'[]')) g
        WHERE jsonb_typeof(g)='string' OR (jsonb_typeof(g->'name')='string' AND g->>'name'<>'')) AS names) genres
    WHERE m.media_type='movie' AND (a.show_anime OR NOT (
        EXISTS (SELECT FROM unnest(genres.names) g WHERE lower(g)='animation') AND (
        coalesce(m.tmdb_data->>'original_language'='ja',false) OR
        EXISTS (SELECT FROM jsonb_array_elements_text(coalesce(nullif(m.tmdb_data->'origin_country','null'),'[]')) c WHERE upper(c)='JP') OR
        EXISTS (SELECT FROM jsonb_array_elements(coalesce(nullif(m.tmdb_data->'production_countries','null'),'[]')) c WHERE upper(c->>'iso_3166_1')='JP'))))
"""

_QUERY = """
WITH target AS (
    SELECT u.id, u.username, u.id=:viewer AS owner, p.privacy_level='public' AS public, p.bio,
        p.profile_color, p.avatar_path IS NOT NULL AS has_avatar,p.background_url,p.background_crop,
        coalesce(g.enable_logged_out_navigation,false) AS guest_access,coalesce(g.show_anime,false) AS show_anime,
        g.image_cache_enabled
    FROM users u LEFT JOIN user_profiles p ON p.user_id=u.id LEFT JOIN global_settings g ON g.id=1
    WHERE u.username=:username
), allowed AS (
    SELECT * FROM target WHERE (owner OR public) AND (:viewer<>-1 OR guest_access)
), prefs AS (
    SELECT s.preferences->'list_categories'->'screen' AS categories FROM allowed a
    LEFT JOIN user_settings s ON s.user_id=a.id
), members AS ({members}), filtered AS (
    SELECT * FROM members WHERE (CAST(:status AS text) IS NULL OR status=:status)
    AND strpos(title,:search)>0 AND (:genre='' OR :genre=ANY(genres))
    AND (CAST(:year AS text) IS NULL OR year=:year) AND (NOT :favorites OR favorite)
), page AS (
    SELECT *, row_number() OVER (ORDER BY {order},id) AS position FROM filtered
    ORDER BY {order},id LIMIT :limit OFFSET :offset
), library AS (
    SELECT EXISTS (SELECT FROM allowed a JOIN media_server_connections c ON c.user_id=a.id
        WHERE a.owner AND c.type IN ('stremio','nuvio')) AS available
), cards AS (
    SELECT w.position, w.favorite,
        jsonb_build_object('status',e.status,'progress',e.progress,'rating_mode',e.rating_mode,
            'manual_score',e.manual_score,'season_scores',e.season_scores,'updated_at',e.updated_at,
            'rewatch_count',e.rewatch_count,'notes',e.notes) ||
            CASE WHEN a.owner THEN jsonb_build_object('start_date',e.start_date,'finish_date',e.finish_date)
                 ELSE '{}' END AS entry,
        jsonb_build_object('id',m.id,'title',m.title,'original_title',m.original_title,'tagline',m.tagline,
            'poster_path',m.poster_path,'backdrop_path',m.backdrop_path,'imdb_id',m.imdb_id,'release_date',m.release_date,
            'tmdb_data',jsonb_build_object('genres',w.genres,'tagline',m.tmdb_data->'tagline',
                '_anylist_images',jsonb_build_object('version',m.tmdb_data#>'{_anylist_images,version}',
                    'primary_poster',m.tmdb_data#>'{_anylist_images,primary_poster}', 'artwork',m.tmdb_data#>'{_anylist_images,artwork}'),
                '_anylist_artwork_preview',m.tmdb_data->'_anylist_artwork_preview','_anylist_backdrop',m.tmdb_data->'_anylist_backdrop',
                'external_ids',m.tmdb_data->'external_ids','imdb_id',m.tmdb_data->'imdb_id',
                'release_date',m.tmdb_data->'release_date','first_air_date',m.tmdb_data->'first_air_date',
                'last_air_date',m.tmdb_data->'last_air_date')) AS media,
        e.progress<>0 OR e.status='completed' OR EXISTS (SELECT FROM watch_events v WHERE
            v.user_id=a.id AND v.media_id=w.id AND v.completed) AS watched,
        CASE WHEN l.available THEN coalesce((SELECT i.desired FROM streaming_library_intents i
            WHERE i.user_id=a.id AND i.media_id=w.id),EXISTS (SELECT FROM collections c
            JOIN collection_files f ON f.collection_id=c.id WHERE c.user_id=a.id AND c.media_id=w.id
            AND f.source IN ('stremio','nuvio') AND f.connection_id IS NOT NULL)) ELSE false END AS desired
    FROM page w CROSS JOIN allowed a CROSS JOIN library l JOIN media m ON m.id=w.id
    JOIN tracked_entries e ON e.user_id=a.id AND e.media_id=w.id
)
SELECT t.*, (SELECT available FROM library) AS available,(SELECT categories FROM prefs) AS categories,
    EXISTS(SELECT FROM follows WHERE follower_id=:viewer AND following_id=t.id) AS following,
    EXISTS(SELECT FROM follows WHERE follower_id=t.id AND following_id=:viewer) AS follows_you,
    (SELECT combine_lists FROM tracking_preferences WHERE user_id=t.id) AS combine_lists,
    (SELECT count(*) FROM filtered) AS total,
    (SELECT jsonb_object_agg(status,n) FROM (SELECT status,count(*) n FROM members GROUP BY status) s) AS counts,
    (SELECT jsonb_object_agg(status,n) FROM (SELECT status,count(*) n FROM filtered GROUP BY status) s) AS groups,
    ARRAY(SELECT DISTINCT unnest(genres) FROM members) AS genres,
    ARRAY(SELECT DISTINCT year FROM members WHERE year IS NOT NULL) AS years,
    (SELECT jsonb_agg(to_jsonb(cards) ORDER BY position) FROM cards) AS cards
FROM target t
"""


async def window(db, username, viewer, *, status, sort, q, genre, year, favorites, offset, limit):
    primary = {'title':'title','progress':'progress DESC','score':'score DESC NULLS LAST','updated':'updated_at DESC'}[sort]
    ordering = """coalesce((SELECT min(ord) FROM prefs,jsonb_array_elements_text(
        categories->'order') WITH ORDINALITY AS item(key,ord) WHERE item.key=filtered.status),
        1000000+array_position(CAST(:defaults AS text[]),status)), """ + primary
    sql = _QUERY.replace('{members}', _MEMBERS).replace('{order}', ordering)
    row = (await db.execute(text(sql), dict(username=username, viewer=viewer.id if viewer else -1, status=status,
        search=q.strip().lower(), genre=genre, year=year, favorites=favorites, offset=offset, limit=limit,
        defaults=list(screen_list.SCREEN_STATUSES), sort_progress=sort=='progress'))).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, 'Profile not found')
    if not row.owner and not row.public:
        raise HTTPException(403, 'This profile is private')
    if not viewer and not row.guest_access:
        raise HTTPException(401, 'Sign in to browse')
    results = []
    for card in row.cards or []:
        media = Media(media_type=MediaType.movie, **card['media'])
        entry = TrackedEntry(**card['entry'])
        if entry.updated_at:
            entry.updated_at = datetime.fromisoformat(entry.updated_at)
        if entry.manual_score is not None:
            entry.manual_score = float(entry.manual_score)
        item = tracking_projection.entry_data(entry, media, row.owner, favorite=card['favorite'])
        item.update(progress=int(card['watched']), availability_dot=False, availability_reason=None)
        if row.owner:
            apply_editor_context(item, media, entry, card['favorite'], available=row.available,
                                 desired=card['desired'], include_background=True)
        results.append({k:v for k,v in item.items() if k in screen_list.ROW_FIELDS})
    profile = SimpleNamespace(user_id=row.id, background_url=row.background_url)
    header = dict(id=row.id, username=row.username, display_name=row.username, bio=row.bio, owner=row.owner,
        following=row.following, follows_you=row.follows_you, combine_lists=row.combine_lists is not False,
        background_crop=row.background_crop, profile_color=row.profile_color or '#3db4f2', has_avatar=row.has_avatar,
        background_url=configured_background_url(profile,row))
    presentation = list_categories.resolve('screen',preferences={'list_categories':{'screen':row.categories}})
    return dict(results=results, profile=header, category_presentation=presentation, total=row.total, offset=offset,
                status_counts=row.counts or {}, group_counts=row.groups or {}, genres=sorted(row.genres),
                years=sorted(row.years,reverse=True))

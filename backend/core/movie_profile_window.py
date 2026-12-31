"""Read one authorized movie-list window and its live viewer overlay."""
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import text

from core import list_categories, screen_list, screen_list_resident, tracking_projection
from core.tracking_access import SCREEN_WINDOW_AUTHORITY, authorized_screen_window_header
from core.tracking_editor import apply_editor_context
from models import MediaType


MOVIE_MEMBERS = """
    SELECT m.id, m.title, e.status, e.updated_at, m.year, m.genres,
           e.favorite OR f.media_id IS NOT NULL AS favorite,
           CASE WHEN :sort_score THEN {movie_score} END AS score,
           (e.progress <> 0 OR e.status='completed' OR
               (:sort_progress AND {movie_watched})) AS progress
    FROM allowed a JOIN tracked_entries e ON e.user_id=a.id JOIN movie_list_facts m ON m.id=e.media_id
    LEFT JOIN media_favorites f ON f.user_id=a.id AND f.media_id=m.id
    WHERE a.show_anime OR NOT m.anime
""".format(movie_score=screen_list_resident.MOVIE_SCORE,
           movie_watched=screen_list_resident.MOVIE_WATCHED.format(media='m.id'))

_QUERY = SCREEN_WINDOW_AUTHORITY + """
members AS ({members}), filtered AS (
    SELECT * FROM members WHERE (CAST(:status AS text) IS NULL OR status=:status)
    AND strpos(title,:search)>0 AND (:genre='' OR :genre=ANY(genres))
    AND (CAST(:year AS text) IS NULL OR year=:year) AND (NOT :favorites OR favorite)
){resident_budget}, page AS (
    SELECT *, row_number() OVER (ORDER BY {order},id) AS position FROM filtered
    ORDER BY {order},id LIMIT {page_limit} OFFSET :offset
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
            'tmdb_data',jsonb_build_object('genres',w.genres,'tagline',to_jsonb(md.tagline),
                '_anylist_images',jsonb_build_object('version',md."_anylist_images"->'version',
                    'primary_poster',md."_anylist_images"->'primary_poster', 'artwork',md."_anylist_images"->'artwork'),
                '_anylist_artwork_preview',md."_anylist_artwork_preview",'_anylist_backdrop',md."_anylist_backdrop",
                'external_ids',md.external_ids,'imdb_id',to_jsonb(md.imdb_id),
                'release_date',to_jsonb(md.release_date),'first_air_date',to_jsonb(md.first_air_date),
                'last_air_date',to_jsonb(md.last_air_date))) AS media,
        e.progress<>0 OR e.status='completed' OR EXISTS (SELECT FROM watch_events v WHERE
            v.user_id=a.id AND v.media_id=w.id AND v.completed) AS watched,
        CASE WHEN l.available THEN coalesce((SELECT i.desired FROM streaming_library_intents i
            WHERE i.user_id=a.id AND i.media_id=w.id),EXISTS (SELECT FROM collections c
            JOIN collection_files f ON f.collection_id=c.id WHERE c.user_id=a.id AND c.media_id=w.id
            AND f.source IN ('stremio','nuvio') AND f.connection_id IS NOT NULL)) ELSE false END AS desired
    FROM page w CROSS JOIN allowed a CROSS JOIN library l JOIN media m ON m.id=w.id
    LEFT JOIN LATERAL jsonb_to_record(m.tmdb_data) AS md(
        tagline text, "_anylist_images" jsonb, "_anylist_artwork_preview" jsonb,
        "_anylist_backdrop" jsonb, external_ids jsonb, imdb_id text,
        release_date text, first_air_date text, last_air_date text
    ) ON TRUE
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
    (SELECT jsonb_agg(to_jsonb(cards) ORDER BY position) FROM cards) AS cards{local_index}{resident_index}
FROM target t
"""

# Reuse the initial statement's authorized rows. Start no new scan of catalogue data.
_LOCAL_INDEX = """,
    CASE WHEN NOT EXISTS (SELECT FROM filtered OFFSET :limit) THEN (
        SELECT coalesce(jsonb_agg(jsonb_build_array(id,title,status,NULL,NULL,NULL,year,genres,favorite,NULL,rank)
                                  ORDER BY rank), '[]'::jsonb)
        FROM (SELECT *, row_number() OVER (ORDER BY title,id) AS rank FROM page) ranked
    ) END AS local_filter_rows
"""


async def window(db, username, viewer, *, status, sort, q, genre, year, favorites, offset, limit,
                 include_local_filters=False, include_resident_list=False):
    primary = {'title':'title','progress':'progress DESC','score':'score DESC NULLS LAST','updated':'updated_at DESC'}[sort]
    ordering = """coalesce((SELECT min(ord) FROM prefs,jsonb_array_elements_text(
        categories->'order') WITH ORDINALITY AS item(key,ord) WHERE item.key=filtered.status),
        1000000+array_position(CAST(:defaults AS text[]),status)), """ + primary
    search = q.strip().lower()
    include_local_filters = (include_local_filters and offset == 0 and sort == 'title'
                             and not (status or search or genre or year or favorites))
    resident = include_resident_list and offset == 0 and not (status or search or genre or year or favorites)
    params = dict(username=username, viewer=viewer.id if viewer else -1, status=status,
        search=search, genre=genre, year=year, favorites=favorites, offset=offset, limit=limit,
        defaults=list(screen_list.SCREEN_STATUSES), sort_progress=sort=='progress', sort_score=sort=='score')
    sql = (_QUERY.replace('{members}', MOVIE_MEMBERS).replace('{order}', ordering)
           .replace('{local_index}', _LOCAL_INDEX if include_local_filters else ''))
    sql = screen_list_resident.window_sql(sql, params, enabled=resident)
    row = (await db.execute(text(sql), params)).mappings().one_or_none()
    header = authorized_screen_window_header(row, viewer)
    results = []
    for card in row.cards or []:
        # These cards are already fully projected by the SQL statement. ORM
        # construction here only added instrumentation overhead to every row.
        media_values = {
            'overview': None, 'runtime': None, 'tmdb_rating': None, 'imdb_rating': None,
            'rt_critic_score': None, 'rt_audience_score': None,
            'external_scores_updated_at': None, 'adult': False,
            'status': None, 'tmdb_id': None, 'tvdb_id': None, 'is_anime': False,
            **card['media'],
        }
        media = SimpleNamespace(media_type=MediaType.movie, **media_values)
        entry_values = {'favorite': False, 'start_date': None, 'finish_date': None, **card['entry']}
        entry = SimpleNamespace(**entry_values)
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
    presentation = list_categories.resolve('screen',preferences={'list_categories':{'screen':row.categories}})
    response = dict(results=results, profile=header, category_presentation=presentation, total=row.total, offset=offset,
                    status_counts=row.counts or {}, group_counts=row.groups or {}, genres=sorted(row.genres),
                    years=sorted(row.years,reverse=True))
    if resident:
        response = screen_list_resident.attach(response, results, row.resident_index, limit)
    if include_local_filters and len(results) <= limit and row.local_filter_rows is not None and 'local_filter_index' not in response:
        response['local_filter_index'] = {'complete': True, 'title_filters_only': True, 'results': row.local_filter_rows}
    return response

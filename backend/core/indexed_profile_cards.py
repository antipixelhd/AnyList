"""Load selected canonical card facts inside the indexed profile statement."""

from collections import defaultdict
from datetime import date, datetime
from types import SimpleNamespace

from core import screen_list
from core.episode_release import EpisodeRelease
from core.tracking_editor import apply_editor_context
from models import Media, MediaType, TrackedEntry


NEEDS_DETAILED_SEASON = """(season->>'order' <> 'tmdb:aired'
        OR s.tvdb_air_schedule IS NOT NULL AND s.tvdb_air_schedule <> '{}'::jsonb
        OR s.tmdb_id IS NOT NULL AND s.release_status = 'Returning Series')"""


CARD_FACTS = """
, selected AS MATERIALIZED (
    SELECT m.id AS media_id, p.placement, p.episode_ids, p.watched_ids, m.media_type,
        m.tmdb_id, m.tvdb_id, m.tvdb_air_schedule,
        coalesce(nullif(m.tmdb_data->>'status',''),m.status) AS release_status
    FROM media m LEFT JOIN screen_profile_placements p ON p.media_id = m.id
        AND m.media_type = 'series' AND p.user_id = (SELECT id FROM allowed)
    WHERE m.id IN (SELECT media_id FROM page)
), library AS (
    SELECT EXISTS (SELECT FROM allowed a JOIN media_server_connections c ON c.user_id = a.id
        WHERE a.owner AND c.type IN ('stremio','nuvio')) AS available
), selected_episodes AS MATERIALIZED (
    SELECT s.media_id, ids.media_id AS episode_id, ids.media_id = ANY(s.watched_ids) AS watched
    FROM selected s CROSS JOIN LATERAL unnest(s.episode_ids) ids(media_id)
    WHERE s.media_type = 'series'
), history AS MATERIALIZED (
    SELECT s.media_id, jsonb_agg(jsonb_build_object('id', e.id, 'season_number', e.season_number,
        'episode_number', e.episode_number, 'release_date', e.release_date,
        'imported', CAST(e.tmdb_data->>'tracking_import_released' AS boolean),
        'watched', s.watched) ORDER BY e.id) AS episodes
    FROM selected_episodes s JOIN media e ON e.id = s.episode_id
    GROUP BY s.media_id
), detailed AS MATERIALIZED (
    SELECT s.media_id, CAST(season->>'number' AS integer) AS number, season->>'order' AS episode_order,
        s.tmdb_id, s.tvdb_id
    FROM selected s CROSS JOIN LATERAL jsonb_array_elements(s.placement->'active') item
    CROSS JOIN LATERAL (SELECT item->0 AS season) facts
    WHERE -(s.media_id::bigint * 2097152 + CAST(season->>'number' AS integer)) IN (SELECT row_id FROM page)
       AND """ + NEEDS_DETAILED_SEASON + """
), detailed_episodes AS (
    SELECT d.media_id, d.number, e.id, e.tmdb_id, e.tvdb_id, e.season_number, e.episode_number, e.release_date,
        CAST(e.tmdb_data->>'tracking_import_released' AS boolean) IS TRUE AS imported_release,
        (lower(btrim(e.title)) = concat('episode ', e.episode_number)
            AND coalesce(btrim(e.overview),'') = '' AND coalesce(e.runtime,0) <= 0
            AND e.tmdb_data->>'episode_type' IS DISTINCT FROM 'finale') AS placeholder
    FROM detailed d CROSS JOIN LATERAL (
        SELECT id FROM shows WHERE tmdb_id = d.tmdb_id
        UNION SELECT id FROM shows WHERE tvdb_id = d.tvdb_id
    ) sh
    CROSS JOIN LATERAL (
        SELECT e.* FROM media e WHERE e.show_id = sh.id AND e.media_type = 'episode'
          AND e.season_number = d.number AND d.episode_order = 'tmdb:aired'
        UNION ALL
        SELECT e.* FROM show_episode_positions pos JOIN media e ON e.tmdb_id = pos.tmdb_episode_id
        WHERE d.episode_order <> 'tmdb:aired' AND pos.series_tmdb_id = d.tmdb_id
          AND pos.order_key = d.episode_order AND pos.display_season = d.number
          AND e.show_id = sh.id AND e.media_type = 'episode' AND e.season_number > 0
    ) e
), cards AS (
    SELECT s.media_id, s.placement, h.episodes,
        jsonb_build_object('status',e.status,'progress',e.progress,'rating_mode',e.rating_mode,
            'manual_score',e.manual_score,'season_scores',e.season_scores,'updated_at',e.updated_at,
            'rewatch_count',e.rewatch_count,'notes',e.notes) ||
            CASE WHEN a.owner THEN jsonb_build_object('start_date',e.start_date,'finish_date',e.finish_date,
                'latest_episode_activity',e.latest_episode_activity) ELSE '{}' END AS entry,
        jsonb_build_object('id',m.id,'title',m.title,'original_title',m.original_title,'tagline',m.tagline,
            'media_type',m.media_type,'poster_path',m.poster_path,'backdrop_path',m.backdrop_path,
            'tmdb_id',m.tmdb_id,'tvdb_id',m.tvdb_id,'imdb_id',m.imdb_id,'release_date',m.release_date,
            'status',m.status,'tvdb_air_schedule',m.tvdb_air_schedule,
            'tmdb_data',coalesce((SELECT jsonb_object_agg(k,m.tmdb_data->k) FROM unnest(ARRAY[
                'genres','tagline','seasons','status','next_episode_to_air','last_episode_to_air',
                'tracking_catalogue_provider','tracking_episode_ids','tracking_import_episode_media_ids',
                'tracking_catalogue_refreshed_at','_anylist_artwork_preview','_anylist_backdrop',
                'external_ids','imdb_id','release_date','first_air_date','last_air_date']) k
                WHERE m.tmdb_data ? k),'{}'::jsonb)
                || jsonb_build_object('_anylist_images',jsonb_build_object(
                    'version',m.tmdb_data#>'{_anylist_images,version}',
                    'primary_poster',m.tmdb_data#>'{_anylist_images,primary_poster}',
                    'artwork',m.tmdb_data#>'{_anylist_images,artwork}'))) AS media,
        l.available AS library_available,
        s.media_type = 'movie' AND EXISTS (SELECT FROM watch_events w
            WHERE w.user_id = a.id AND w.media_id = s.media_id AND w.completed) AS movie_completed,
        e.favorite OR f.media_id IS NOT NULL AS favorite,
        NOT a.owner AND EXISTS (SELECT FROM ratings r WHERE r.user_id=a.id AND r.media_id=s.media_id
            AND r.season_number>0 AND r.rating>0) AS has_season_ratings,
        CASE WHEN l.available THEN coalesce((SELECT i.desired FROM streaming_library_intents i
            WHERE i.user_id=a.id AND i.media_id=s.media_id), EXISTS (SELECT FROM collections c
            JOIN collection_files f ON f.collection_id=c.id WHERE c.user_id=a.id AND c.media_id=s.media_id
            AND f.source IN ('stremio','nuvio') AND f.connection_id IS NOT NULL)) ELSE false END AS library_desired
    FROM selected s CROSS JOIN allowed a CROSS JOIN library l
    JOIN media m ON m.id=s.media_id JOIN tracked_entries e ON e.user_id=a.id AND e.media_id=s.media_id
    LEFT JOIN media_favorites f ON f.user_id=a.id AND f.media_id=s.media_id
    LEFT JOIN history h ON h.media_id=s.media_id
)
"""


def present(cards, detailed, ids, owner):
    entries, placements, candidates, last_unwatched, history = [], {}, [], {}, {}
    today = date.today()
    for card in cards or ():
        media_data = card['media']
        media_data['media_type'] = MediaType(media_data['media_type'])
        media = Media(**media_data)
        tracked = TrackedEntry(**card['entry'])
        if tracked.updated_at:
            tracked.updated_at = datetime.fromisoformat(tracked.updated_at)
        if tracked.manual_score is not None:
            tracked.manual_score = float(tracked.manual_score)
        evidence = [SimpleNamespace(**episode) for episode in card['episodes'] or ()]
        history[id(media.tmdb_data)] = evidence
        entry = screen_list.profile_entry(tracked, media, card['favorite'], owner, evidence,
            card['movie_completed'], card['has_season_ratings'], today)
        if owner:
            apply_editor_context(entry, media, tracked, card['favorite'], available=card['library_available'],
                desired=card['library_desired'], include_background=True)
            if media.media_type == MediaType.series:
                entry['entry'].update(progress=entry['progress'], season_position=entry.get('season_position'))
        entries.append(entry)
        if placement := card['placement']:
            active = [(screen_list.ListSeason(**season), status) for season, status in placement['active']]
            placements[media.id] = screen_list.SeriesPlacement(
                placement['parent_status'], [screen_list.ListSeason(**season) for season in placement['completed']], active)
            candidates.extend((media, season) for season, _ in active
                              if screen_list.season_row_id(media.id, season.number) in ids)
            last_unwatched[media.id] = max((episode.season_number for episode in screen_list.released_episodes(
                evidence, EpisodeRelease(media.tvdb_air_schedule)) if not episode.watched), default=0)

    by_season = defaultdict(dict)
    for episode in detailed or ():
        by_season[episode['media_id'], episode['number']][episode['id']] = SimpleNamespace(**episode)
    available_seasons = screen_list.season_display_from_evidence(
        candidates, lambda data: history.get(id(data), ()), by_season)
    return screen_list.present_window_rows(entries, ids, placements, available_seasons, last_unwatched)
